from __future__ import annotations

import asyncio
import time
from collections import deque
from contextlib import asynccontextmanager
from .model import CalibrationStore, SpeedStore, LabError
from .units import finite
from .reference import ReferenceState
from .alarms import blocked, describe, home_blocked
from .driver import ParameterChanged, StopNotSettled
from .standstill import position_stable, position_span
from .bus_scheduler import bus_priority
from .diagnostics import Diagnostics


class MotionCancelled(LabError):
    pass


DIRECT_ACTIONS = {'reset_fault', 'servo_p03_enable', 'servo_p03_disable'}


class Controller:
    def __init__(self, config, driver, trace):
        self.config, self.driver, self.trace = config, driver, trace
        self.diagnostics = Diagnostics(self)
        self.store = CalibrationStore(config.state_file)
        self.speed_store = SpeedStore(config)
        self.storage_error = ''
        try:
            self.speeds = self.speed_store.load(config)
        except Exception as exc:
            self.speeds = {'pp':0., 'pv':0.}
            self.storage_error = '速度设置无法恢复，请检查配置文件：'+str(exc)
        self.zero = config.home_reference_pulse
        self.reference = ReferenceState()
        self.armed = False
        self.epoch = 0
        driver.transport.write_guard = self._write_guard
        self.transport_epoch = driver.transport.epoch
        self.state, self.fault = 'DISARMED', ''
        self.startup_preparing = False
        self.applied_speed = 0
        self.mode = self.direction = self.target_cm = self.intent = None
        self.closed = deque(maxlen=10000)
        self.last_heartbeat = self.started = self.last_motion = 0.
        self.pending_stop = self.emergency = False
        self._stop_emergency = False
        self._stop_physical = False
        self._stop_sent_epoch = None
        self._global_stop = False
        self._home_exit_required = False
        self._di6_ignore_before = 0.0
        self.sample = {}
        self.sample_at = self.last_raw_at = self.stop_at = 0.
        self.last_raw = None
        self.progress_raw = None
        self.home_status = 'not_homed'
        self.home_phase = 'idle'
        self.home_notice = ''
        self.home_triggered = self.home_seen_incomplete = False
        self.home_seen_lower = self.home_seen_release = False
        self.home_stable = 0
        self.home_last_raw = None
        self.home_connection = None
        self.alarms = deque(maxlen=100)
        self._last_alarm = None
        self._sequence = asyncio.Lock()
        self._sample_lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._stop_feedback_previous = None
        self._stop_trace_epoch = None
        self._completed_stop_epoch = None
        self._completed_stop_connection = None
        self._tasks = []
        self._closed = False
        self._observed_motion = False
        self.stop_reason = ''
        self.stop_notice = ''
        self.stop_confirmation = None
        self.jog_no_motion = False
        self.operator_result = None
        self.position_status = 'idle'
        self.position_target_cm = None
        self.position_detail = ''
        self.position_stable = 0
        self.position_last_raw = None
        self.position_connection = None
        self.pp_no_motion = False
        # 硬件急停（DI6 = FunIN.34）
        self.estop_active = False
        self.estop_active_last = False
        self.estop_latched = False
        self._estop_clear_pending = False
        self._estop_lock = asyncio.Lock()
        self._estop_generation = 0
        self._estop_sample_at = 0.0
        self._stop_commands_epoch = None
        self._estop_cleared_token = None
        self._estop_cleanup_error = ''
        self._estop_reset_generation = None
        self.estop_recovery = dict(state='idle', error='', alarm_before=None,
                                   alarm_after=None, reset_attempted=False)

    @property
    def fault(self):
        return getattr(self,'_fault_message','')

    @fault.setter
    def fault(self,message):
        message=str(message)
        previous=getattr(self,'_fault_message','')
        if message and message!=previous:
            self.trace.add('controller_issue',message=message)
        self._fault_message=message
        self._fault_kind='operation'
        self._fault_observation=getattr(self,'_full_observation_serial',0)

    def _set_fault(self,message,kind):
        self.fault=message
        self._fault_kind=kind

    def _reconcile_fault(self,event='observation',stop_completed=False):
        """Resolve presentation state from evidence; never send or resume commands."""
        if (self.pending_stop and not stop_completed) or self.emergency or self.estop_active or getattr(self,'manual_active',False):
            return
        if self._home_exit_required or self._estop_clear_pending or self.driver.home_exit_in_progress:
            return
        fresh=self.sample_at and time.monotonic()-self.sample_at<max(1.,self.config.poll_s*3)
        if not fresh:
            return
        kind=self._fault_kind
        resolved=False
        if kind=='observation':
            resolved=stop_completed or getattr(self,'_full_observation_serial',0)>self._fault_observation
        elif kind=='reference':
            resolved=self.trusted
        elif kind=='configuration':
            resolved=event=='motion' or (event=='configuration' and not self.configuration_report.get('failures'))
        elif kind=='alarm601':
            resolved=self.sample.get('alarm_code')!=0x601
        elif kind=='eeprom':
            resolved=self.sample.get('eeprom_write')==0
        elif kind=='limits':
            resolved=event=='motion' or (not blocked(self.sample) and not self.sample.get('upper_limit') and not self.sample.get('lower_limit'))
        elif kind=='bounds':
            raw=self.sample.get('position_feedback')
            resolved=raw is not None and self.config.soft_lower_cm<=self.config.cm(raw-self.zero)<=self.config.soft_upper_cm
        elif kind=='force':
            resolved=self.driver.force_status().get('selection')==0 and self.sample.get('di3_function')==1
        elif kind=='stop':
            resolved=stop_completed
        else:
            resolved=stop_completed or event=='motion' or (event=='configuration' and not self.configuration_report.get('failures'))
        if self.fault and resolved:
            self.trace.add('controller_issue_resolved',message=self.fault,issue_kind=kind,evidence=event)
            self.fault=''
        if not self.fault and not self.mode and not self.pending_stop and self.state in ('FAULT','MOTION_UNKNOWN'):
            self.state='IDLE' if self.armed else 'DISARMED'

    @property
    def trusted(self):
        return self.reference.trusted

    @trusted.setter
    def trusted(self, value):
        # Compatibility for tests and baseline adapters. Production transitions
        # use explicit reference methods so reasons and pending evidence survive.
        if value:
            self.reference.establish()
        else:
            self.reference.invalidate('位置参考尚未建立或已失效')

    def _clear_position_result(self):
        self.position_status='idle'
        self.position_target_cm=None
        self.position_detail=''
        self.position_stable=0
        self.position_last_raw=None
        self.pp_no_motion=False

    async def start(self):
        if self.config.release_enable_s:
            self.trace.add('configuration_notice',message='release_enable_s仅保留兼容，候选实现不延时自动去使能，以免干预外部运动')
        self._tasks = [asyncio.create_task(self._poll_loop()),asyncio.create_task(self._watchdog()),
                       asyncio.create_task(self._fast_estop_loop())]

    def _write_guard(self):
        issued = self.epoch
        def check():
            if issued != self.epoch:
                raise MotionCancelled('排队写入已被新手动指令或控制意图取消')
        return check

    def _require_estop_released(self):
        if self.emergency:
            raise MotionCancelled('软件急停已锁定，请点击软件急停按钮解锁')
        if self.estop_active:
            raise MotionCancelled('物理急停仍按下，请旋转解除现场急停按钮')

    def _checkpoint(self, epoch):
        self._require_estop_released()
        if self.pending_stop or self._estop_clear_pending:
            raise MotionCancelled('停止命令尚未确认应答，请稍后重新按住')
        if epoch != self.epoch:
            raise MotionCancelled('启动已被停止或新控制意图取消')

    def _jog_checkpoint(self, epoch):
        self._require_estop_released()
        # Manual JOG does not require a preflight or a trusted coordinate.
        if self.pending_stop or self._estop_clear_pending:
            raise MotionCancelled('停止收尾尚未结束，请稍后重新按住')
        if epoch != self.epoch:
            raise MotionCancelled('启动已被停止或新控制意图取消')

    async def _watch_estop(self, active, observed_at=None):
        """Apply each physical DI6 edge once; older parallel samples cannot undo it."""
        if active is None:
            return
        # Forced DI reports the software given, not the physical button.
        if getattr(self.driver,'home_exit_in_progress',False) or self.driver.force_status().get('selection') in (1,3):
            return
        observed_at = time.monotonic() if observed_at is None else observed_at
        if observed_at < max(self._estop_sample_at,self._di6_ignore_before):
            return
        self._estop_sample_at = observed_at
        active = bool(active)
        self.estop_active = active
        self.estop_latched = active  # Compatibility field: current DI6, no historical latch.
        if active == self.estop_active_last:
            return
        self.estop_active_last = active
        self._estop_generation += 1
        generation = self._estop_generation
        if active:
            self.estop_recovery = dict(state='idle', error='', alarm_before=None,
                                       alarm_after=None, reset_attempted=False)
            self._estop_trip()
            await self._send_estop_clear()
        else:
            if self.fault.startswith('物理急停仍按下'):
                self.fault = ''
            self.estop_recovery['state'] = 'pending'
            if await self._send_estop_clear():
                await self._post_estop_recover(generation)

    def _estop_checkpoint(self, issued, generation):
        if (issued != self.epoch or generation != self._estop_generation
                or (self.mode is not None and not self.pending_stop)):
            raise MotionCancelled('急停处理已被新的输入或人工操作替代')

    async def _clear_estop_alarm(self, checkpoint=lambda: None):
        """One reset request per release, independent of the alarm dictionary."""
        result = self.estop_recovery
        try:
            checkpoint()
            before = (await self.driver._read_words(0x0B22, 1))[0]
            checkpoint()
            result['alarm_before'] = before
            self.trace.add('estop_alarm_before_reset', **describe(before))
            # Mark before sending: a lost ACK must not cause repeated reset writes.
            result['reset_attempted'] = True
            self._estop_reset_generation = self._estop_generation
            await self.driver.wire.write_register(0x0D01, 1)
            checkpoint()
            after = (await self.driver._read_words(0x0B22, 1))[0]
            checkpoint()
            result['alarm_after'] = after
            alarm = describe(after)
            self.sample.update(alarm=alarm, alarm_raw=after, alarm_code=alarm['code'],
                               alarm_text=alarm['text'])
            self.trace.add('estop_alarm_reset', before=before, alarm=after,
                           cleared=after == 0, attempt=1)
            return True
        except MotionCancelled:
            raise
        except Exception as exc:
            result.update(state='failed', error=str(exc) or type(exc).__name__)
            self.trace.add('estop_alarm_reset_failed', error=result['error'])
            return False

    async def _send_estop_clear(self):
        """Run the field-tested 512/target/256/0 sequence, retaining failures."""
        issued, generation = self.epoch, self._estop_generation
        async with self._estop_lock:
            checkpoint = lambda: self._estop_checkpoint(issued, generation)
            try:
                checkpoint()
                if self._estop_cleared_token == (issued,generation):
                    return True
                self._estop_clear_pending = True
                await self.driver.stop(True, checkpoint, global_stop=True)
                checkpoint()
                if self.pending_stop:
                    self._stop_sent_epoch = issued
                await self.driver.cancel_pp_target(checkpoint)
                checkpoint()
                await self.driver.clear_motion_commands(checkpoint)
                checkpoint()
            except MotionCancelled:
                return False
            except Exception as exc:
                self._estop_cleanup_error = str(exc) or type(exc).__name__
                self.stop_notice = '急停指令清理待确认：' + self._estop_cleanup_error
                self.trace.add('estop_clear_failed', error=self._estop_cleanup_error)
                return False
            self._estop_cleared_token = (issued,generation)
            self._stop_commands_epoch = issued
            self._estop_cleanup_error = ''
            self._estop_clear_pending = False
            self.trace.add('estop_commands_cleared')
            return True

    def _estop_trip(self):
        self.estop_latched = True
        self._estop_clear_pending = True
        message = '物理急停仍按下，请旋转解除现场急停按钮'
        if self.mode or self.pending_stop:
            self._stop_intent(emergency=True, reason='硬件急停（DI6）')
            self._stop_physical = True
        else:
            self.epoch += 1
            self._retire_intent()
            self.state = 'DISARMED'
        self.fault = message
        self.trace.add('estop_tripped', source='DI6')

    def _retire_intent(self):
        if self.intent:
            self.closed.append(self.intent)
        self.intent = None

    def _stop_intent(self, emergency=False, reason='', global_stop=False, completed=False):
        if emergency and self.mode=='home':
            self._home_exit_required=True
        self.jog_no_motion=False
        self.pp_no_motion=False
        if self.mode=='pp':
            self.position_status='settling' if reason=='目标到位' else 'stopping'
            self.position_detail='目标到位，正在停止并撤销使能给定' if reason=='目标到位' else ('等待停止并撤销使能给定'+('：'+reason if reason else ''))
        if reason:
            self.stop_reason=reason
        if self.pending_stop and (not emergency or self._stop_emergency) and (not global_stop or self._global_stop):
            return
        self._global_stop = global_stop or emergency or (self.pending_stop and self._global_stop)
        self.stop_confirmation=None
        self.epoch += 1
        self._completed_stop_epoch=self.epoch if completed and not emergency else None
        self._completed_stop_connection=self.driver.transport.epoch if completed and not emergency else None
        self._retire_intent()
        self._stop_emergency = emergency or (self.pending_stop and self._stop_emergency)
        self._stop_physical = self.estop_active or (self.pending_stop and self._stop_physical)
        self.pending_stop = True
        self.state = 'STOPPING'
        self.stop_notice = '正在发送停止指令并确认静止'
        if self.mode == 'home' and self.home_status != 'complete':
            if self.home_triggered:
                self.reference.invalidate('回零已启动但未完整完成')
            self.home_status = 'cancelled'
            self.home_phase = 'cancelled'
        if self.emergency:
            self.fault = '软件急停已锁定，请点击软件急停按钮解锁'
        self.trace.add('stop_intent',emergency=emergency,epoch=self.epoch,reason=reason)

    def take_manual_control(self):
        """Retire automatic intent without adding any device command."""
        if self.mode == 'home' and self.home_triggered:
            self.reference.invalidate('人工操作中断了已启动的回零')
        if self.mode=='pp':
            self.position_status='cancelled'
            self.position_detail='定位任务已取消，设备状态见反馈'
        self.epoch += 1
        self._retire_intent()
        self._home_exit_required = False
        self.driver.cancel_home_exit()
        self._di6_ignore_before = time.monotonic()
        self._estop_clear_pending = False
        if self.estop_latched:
            self.estop_recovery.update(state='cancelled', error='自动恢复已由人工操作接管')
        self.pending_stop = False
        self.stop_confirmation = None
        self.stop_reason = ''
        self.stop_notice = ''
        self.mode = self.direction = self.target_cm = None
        self.applied_speed = 0
        self.armed = False
        if not self.reference.established:
            self.home_status = 'not_homed'
        self.home_triggered = False
        self.jog_no_motion = False
        self.manual_active = True
        self.manual_failed = False
        self.state = 'MANUAL'
        self.fault = ''
        # Keep the normal-control emergency latch; raw writes do not re-arm it.
        self.trace.add('manual_takeover',epoch=self.epoch,automatic_stop=False)

    def _fault(self, message, reference_lost=False, kind='operation'):
        if reference_lost:
            self.reference.invalidate(message)
        if getattr(self, 'manual_active', False):
            self.armed = False
            self._set_fault(str(message),kind)
            self.trace.add('manual_observation_warning',message=str(message))
            return
        was_home = self.mode == 'home'
        if was_home and self.home_triggered:
            self.reference.invalidate('回零已启动但未完整完成：'+str(message))
        if not self.mode and not getattr(self,'manual_active',False) and not self.pending_stop:
            self.armed=False
            self._set_fault(str(message),kind)
            self.state='FAULT'
            self.trace.add('observation_warning',message=str(message),reference_lost=reference_lost)
            return
        if not self.pending_stop:
            self._stop_intent()
        self.armed = False
        self._set_fault(str(message),kind)
        self.state = 'MOTION_UNKNOWN'
        if was_home:
            self.home_status = 'failed'
            self.home_phase = 'failed'

    async def observe(self):
        async with self._sample_lock:
            sample_started = time.monotonic()
            data = await self.driver.sample()
            return await self._accept_observation(data, sample_started)

    async def _observe_stop_di(self):
        if not (self._stop_physical or self.estop_active or self._estop_clear_pending):
            return
        started=time.monotonic()
        di=(await self.driver._read_words(0x0B03,1))[0]
        logic=self.sample.get('di6_logic')
        if self.sample.get('di6_function')==34 and logic in (0,1):
            active=bool(di&32) if logic==1 else not bool(di&32)
            self.sample.update(di_monitor=di,estop_active=active)
            await self._watch_estop(active,min(started,self.driver.shared_reads.di_started or started))

    async def _observe_stop_feedback(self):
        async with self._sample_lock:
            started=time.monotonic()
            token=bus_priority.set(12)
            try:
                feedback=await self.driver.read_stop_feedback()
            finally:
                bus_priority.reset(token)
            data=dict(self.sample)
            data.update(feedback)
            data['alarm_raw']=feedback.get('alarm_raw',feedback['alarm_code'])
            data['alarm']=describe(data['alarm_raw'])
            data['alarm_text']=data['alarm']['text']
            # Preserve the established reboot evidence check without reading a
            # whole status group for every stop sample.
            if (self.reference.established and self.mode!='home' and self.last_raw not in (None,0)
                    and data['position_feedback']==0 and self.sample.get('home_attained')):
                data['status_word']=(await self.driver._read_words(0x0B04,1))[0]
                data['home_attained']=bool(data['status_word']&8)
            result=await self._accept_observation(data,started,full=False)
            self.trace.add('stop_feedback_sample',speed_rpm=result['speed_rpm'],
                           position_feedback=result['position_feedback'],alarm_code=result['alarm_code'])
            return result

    async def _accept_observation(self, data, sample_started, full=True):
        now = time.monotonic()
        if full:
            await self._watch_estop(data.get('estop_active'), min(sample_started, self.driver.shared_reads.di_started or sample_started))
        connection = self.driver.transport.epoch
        # Coordinate-reset evidence is independent of TCP reconnection:
        # serial servers may retain their socket while the drive restarts.
        if self._reference_reset_observed(data):
            self.reference.invalidate('位置计数归零且原回零完成状态消失，需重新回零')
            self._fault('位置参考重置；请重新回零',kind='reference')
        if connection != self.transport_epoch:
            self.transport_epoch = connection
            if self.sample_at:
                self.reference.require_verification('通信恢复，待核对位置及坐标参数')
                self._fault('通信连接已恢复，后台将核对当前状态',kind='observation')
        raw = data['position_feedback']
        self._observed_motion=abs(data['speed_rpm'])>1 or (self.last_raw is not None and abs(raw-self.last_raw)>2)
        if self.trusted and self.mode not in (None, 'pv') and self.last_raw is not None:
            elapsed = max(0,now-self.last_raw_at)
            allowed = self.config.pulse(2)+max(self.config.max_pp_speed,self.config.max_pv_speed)*elapsed*1.5
            if abs(raw-self.last_raw) > allowed:
                self.reference.require_verification('位置反馈跳变，待复读核对')
                self._fault('位置反馈跳变，等待反馈及参数核验',kind='reference')
        alarm = data['alarm']
        if alarm['reference_lost']:
            self.reference.invalidate(alarm['text']+'：位置计数或反馈异常')
        elif alarm.get('reference_suspect'):
            self.reference.require_verification(alarm['text']+'：编码器反馈待核验')
        if alarm['raw_code'] != self._last_alarm:
            self._last_alarm = alarm['raw_code']
            event=dict(alarm,observed_at=time.time())
            self.alarms.append(event)
            self.trace.add('alarm_changed',**event)
        if full and self.mode=='home' and self.home_triggered and not data['home_attained']:
            self.home_seen_incomplete=True
        if full and self.mode=='home' and self.home_triggered and data['lower_limit'] and not data['upper_limit']:
            self.home_seen_lower=True
            self.home_phase='leaving_lower'
        if full and self.mode=='home' and self.home_triggered and self.home_seen_lower and not data['lower_limit']:
            self.home_seen_release=True
            self.home_phase='settling'
        self.last_raw,self.last_raw_at=raw,now
        self.sample,self.sample_at=data,now
        if full:
            self._full_observation_serial=getattr(self,'_full_observation_serial',0)+1
            self._reconcile_fault()
        return data

    async def reset_estop(self):
        """Unlock the software button only; never replay motion or cancel cleanup."""
        self.emergency = False
        if self.fault.startswith('软件急停'):
            self.fault = ''
        if not self.pending_stop and not self.mode and not self.estop_active:
            self.state = 'FAULT' if self.fault else ('IDLE' if self.armed else 'DISARMED')
        self.trace.add('software_estop_unlocked', physical_active=self.estop_active,
                       cleanup_pending=self.pending_stop)
        return self.snapshot()

    async def _post_estop_recover(self, generation=None):
        # Do not clear a physical-release alarm while HOME can still resume.
        if (self._home_exit_required or getattr(self.driver,'home_exit_in_progress',False)
                or (self.pending_stop and self.mode=='home')):
            return
        generation = self._estop_generation if generation is None else generation
        issued = self.epoch
        async with self._estop_lock:
            checkpoint = lambda: self._estop_checkpoint(issued, generation)
            try:
                checkpoint()
                if self.estop_active or self._estop_clear_pending:
                    return
                await self.driver._write_register(0x0D11, 0)
                checkpoint()
                await self.driver.read_force_inputs()
                checkpoint()
                self.trace.add('estop_force_di_cleared')
                await self._restore_di3_polarity(checkpoint)
                if self._estop_reset_generation != generation:
                    if not await self._clear_estop_alarm(checkpoint):
                        return
                elif self.estop_recovery.get('alarm_after') is None:
                    # Do not repeat D01 after lost ACK/readback. A later explicit
                    # acknowledgement may observe the result without another reset.
                    after=(await self.driver._read_words(0x0B22,1))[0]
                    checkpoint()
                    self.estop_recovery['alarm_after']=after
                self.estop_recovery.update(state='complete', error='')
            except MotionCancelled:
                return
            except Exception as exc:
                self.estop_recovery.update(state='failed', error=str(exc) or type(exc).__name__)
                self.trace.add('estop_recover_failed', error=self.estop_recovery['error'])

    async def _restore_di3_polarity(self, checkpoint=lambda: None):
        """Restore the field DI3 polarity after the interrupted bus operation."""
        current = (await self.driver._read_words(0x0307, 1))[0]
        checkpoint()
        if current != 0:
            await self.driver._write_register(0x0307, 0)
            checkpoint()
            self.trace.add('di3_polarity_restored', was=current)

    def _reference_reset_observed(self, data):
        return (self.reference.established and self.mode != 'home'
                and self.last_raw not in (None, 0)
                and data.get('position_feedback') == 0
                and self.sample.get('home_attained')
                and not data.get('home_attained'))

    async def _read_configuration(self):
        """Read evidence, never grant motion permission or clear a stop/fault."""
        issued, revision = self.epoch, self.reference.revision
        report = await self.driver.preflight()
        self.configuration_report = report
        # Legacy status field only; no command or heartbeat uses it as permission.
        self.armed = not bool(report['failures'])
        if self._reference_reset_observed(report):
            self.reference.invalidate('位置计数归零且原回零完成状态消失，需重新回零')
            self.home_status = 'not_homed'
        elif report.get('reference_changed'):
            self.reference.invalidate('坐标相关驱动参数已改变')
            self.home_status = 'not_homed'
        elif (issued == self.epoch and not self.pending_stop
              and report['unit_verification']['consistent'] is True
              and report['word_order'] == self.config.low_word_setting
              and not any(report.get('alarm', {}).get(k, False)
                          for k in ('reference_lost', 'reference_suspect'))):
            if self.reference.pending:
                self.reference.verify(revision)
        self._reconcile_fault('configuration')
        self.trace.add('configuration_read', failures=report['failures'],
                       position_trusted=self.trusted)
        return report

    async def reread(self):
        # Display reads must not interrupt motion or compete with stop cleanup.
        if self.mode is not None or self.pending_stop or self._sequence.locked():
            return dict(getattr(self, 'configuration_report', {}),
                        cached=True, notice='运动或收尾期间显示缓存')
        async with self._sequence:
            return await self._read_configuration()

    async def arm(self, hardware_confirmed=False):
        """Compatibility entry: read only; hardware_confirmed is obsolete."""
        return await self.reread()

    async def _stop_feedback_window(self, checkpoint):
        key=(self.epoch,self.driver.shared_reads.barrier())
        previous=self._stop_feedback_previous
        self._stop_feedback_previous=None
        samples=[]
        at=None
        if (previous is not None and previous[2]==key
                and 0<=time.monotonic()-previous[1]<=max(self.config.control_latency_s,self.config.poll_s*3)):
            samples=list(previous[0][-self.config.stop_sample_count+1:])
            at=previous[1]
        while len(samples)<self.config.stop_sample_count:
            if at is not None:
                await asyncio.sleep(max(0,self.config.stop_sample_interval_s-(time.monotonic()-at)))
                checkpoint()
            samples.append(await self._observe_stop_feedback())
            checkpoint()
            at=time.monotonic()
            current=(self.epoch,self.driver.shared_reads.barrier())
            if current!=key:
                if current[1][0]!=key[1][0]:
                    self._stop_sent_epoch=self._stop_commands_epoch=None
                return None
        self._stop_feedback_previous=(tuple(samples),at,key)
        return tuple(samples),at

    async def _confirm_stop(self):
        async with self._stop_lock:
            if not self.pending_stop:
                return True
            issued=self.epoch
            def checkpoint():
                if issued != self.epoch or not self.pending_stop:
                    raise MotionCancelled('旧停止请求已被新手动指令或控制意图取消')
            ack_only=self.driver.jog_context and not self._global_stop and not self._stop_emergency and self.sample.get('alarm_code')!=0x601
            estop_stop=self._stop_emergency
            try:
                if self._stop_physical:
                    # Preserve DI6's tested 512/target/256/0 order before feedback.
                    if self._estop_clear_pending or self._stop_commands_epoch!=issued:
                        if not await self._send_estop_clear():
                            return False
                else:
                    if self._stop_sent_epoch!=issued:
                        if self._global_stop:
                            await self.driver.stop(self._stop_emergency, checkpoint, global_stop=True)
                        else:
                            await self.driver.stop(self._stop_emergency, checkpoint)
                        checkpoint()
                        self._stop_sent_epoch=issued
                    if self._stop_commands_epoch!=issued:
                        if not ack_only:
                            # Ordinary stop already sent 256; emergency sent 512.
                            await self.driver.clear_motion_commands(checkpoint,stop_sent=not self._stop_emergency)
                            checkpoint()
                        self._stop_commands_epoch=issued
                # An interrupted force-DI transition is withdrawn before waiting
                # for standstill. This continuation never writes 507.
                await self.driver.resume_bus_disable_abort(checkpoint)
                checkpoint()
                self.stop_notice='停止及取消指令已应答，正在确认静止及收尾'
                if self._stop_trace_epoch!=issued:
                    self._stop_trace_epoch=issued
                    self.trace.add('stop_commands_confirmed',epoch=issued)
            except MotionCancelled:
                return not self.pending_stop
            if self._home_exit_required:
                self.stop_notice='正在撤销HOME并切换到PV，随后确认静止'
                try:
                    await self.driver.terminate_home(checkpoint, emergency=True)
                    checkpoint()
                    self._home_exit_required=False
                finally:
                    # Discard DI reads begun before a force-input transition ended.
                    self._di6_ignore_before=time.monotonic()
            completed=(self._completed_stop_epoch==issued and self._completed_stop_connection==self.driver.transport.epoch
                       and not estop_stop and not self._stop_physical)
            samples=()
            stationary_at=0.
            if completed:
                self.trace.add('stop_completion_reused',epoch=issued,mode=self.mode)
            if not ack_only and not completed:
                # Release-triggered stop/clear writes must precede the sample
                # generation, just like the initial stop/cancel prefix.
                await self._observe_stop_di()
                checkpoint()
                window=await self._stop_feedback_window(checkpoint)
                if window is None:
                    return False
                samples,stationary_at=window
                if not position_stable(samples,self.config):
                    return False
                self.trace.add('stop_stationary_confirmed',epoch=issued,
                               criterion='position_window',sample_count=len(samples),
                               position_span=position_span(samples),
                               speed_first=samples[0]['speed_rpm'],speed_second=samples[-1]['speed_rpm'],
                               speed_samples=[sample['speed_rpm'] for sample in samples],
                               position_delta=samples[-1]['position_feedback']-samples[0]['position_feedback'])
            if issued!=self.epoch:
                return False
            defer_home_fault=(not ack_only and any(sample['alarm_code']==0x601 for sample in samples))
            if not estop_stop and not ack_only and not defer_home_fault:
                try:
                    if completed:
                        cleaned=await self.driver.release_bus_enable(checkpoint,completion_confirmed=True)
                    else:
                        cleaned=await self.driver.release_bus_enable(checkpoint,stationary_samples=(samples,stationary_at))
                    checkpoint()
                    defer_home_fault=cleaned is False
                except StopNotSettled:
                    # Fresh feedback says not settled; the STOP ACK remains valid.
                    raise
                except Exception:
                    # Lost cleanup ACK is a stop uncertainty, not just a DI problem.
                    # The next attempt must send STOP again before feedback/cleanup.
                    self._stop_sent_epoch=None
                    self._stop_commands_epoch=None
                    raise
            if defer_home_fault:
                self.armed=False
                if self.mode=='home' and self.home_triggered:
                    self.reference.invalidate('本次回零失败')
                self.fault='Er.601 回原点失败；已确认静止。先失能，再点击故障复位'+('；软件急停仍锁存' if self.emergency else '')
                self._fault_kind='alarm601'
                self.trace.add('home_fault_cleanup_deferred',code=0x601,automatic_reset=False)
            if self.mode=='pp' and defer_home_fault:
                self.position_status='stopped'
                self.position_detail='已静止；601报警保留，失能收尾未执行'
            if not defer_home_fault:
                self._reconcile_fault('stop',stop_completed=True)
            if self.mode=='pp' and not defer_home_fault and not self.fault and self.position_status=='settling' and self.stop_reason=='目标到位':
                self.position_status='complete'
                self.position_detail='定位完成，收尾已结束'
            elif self.mode=='pp' and not defer_home_fault:
                self.position_status='stopped'
                self.position_detail='停止已确认，收尾已结束'
            self.stop_confirmation='ack' if ack_only else ('drive_complete' if completed else 'feedback')
            self.pending_stop=False
            self._stop_emergency=self._stop_physical=False
            self.stop_notice=''
            self.mode=self.direction=self.target_cm=None
            self.applied_speed=0
            self.stop_at=time.monotonic()
            self.state='FAULT' if self.fault else ('IDLE' if self.armed else 'DISARMED')
            self.trace.add('stop_acknowledged' if ack_only else 'stop_confirmed')
            return True

    async def stop(self, emergency=False, global_stop=False):
        if emergency:
            self.emergency=True
        self._stop_intent(emergency, global_stop=global_stop)
        return await self._wait_for_stop()

    def _stop_wait_error(self, exc):
        if isinstance(exc, StopNotSettled):
            self.stop_notice=str(exc)
            self.state='STOPPING'
            if self.mode=='pp':
                self.position_detail=str(exc)
            return
        self._set_fault('停止待确认：'+(str(exc) or type(exc).__name__),'stop')
        self.armed=False
        if isinstance(exc, ParameterChanged) and exc.reference_lost:
            self.reference.invalidate(str(exc))
        elif not isinstance(exc, ParameterChanged):
            self.reference.require_verification('停止反馈暂不可用，待通信恢复核验')
        self.state='MOTION_UNKNOWN'
        self.stop_notice=self.fault

    async def _wait_for_stop(self):
        # HTTP wait budget, not a physical deceleration or reference-loss limit.
        deadline=time.monotonic()+self.config.stop_timeout_s
        while time.monotonic()<deadline:
            issued=self.epoch
            try:
                if await self._confirm_stop():
                    return self.snapshot()
            except Exception as exc:
                if issued!=self.epoch or not self.pending_stop:
                    return self.snapshot()
                self._stop_wait_error(exc)
            await asyncio.sleep(self.config.stop_retry_interval_s)
        if (self.pending_stop and self.state=='STOPPING' and self._stop_sent_epoch==self.epoch
                and self.sample_at and time.monotonic()-self.sample_at<=self.config.control_latency_s):
            self.trace.add('stop_pending',notice=self.stop_notice)
            return self.snapshot()
        raise LabError('停止尚未确认，后台仍重试；请核对现场运动及通信状态',503)

    async def operator_write(self, action, address, value, read_address):
        # A button is an explicit command, not an automatic recovery program.
        # Retire queued starts/heartbeats before waiting for their sequence lock.
        was_armed=self.armed
        was_home=self.mode=='home'
        was_active=bool(self.mode or self.pending_stop or getattr(self,'manual_active',False))
        previous_home=self.home_status
        previous_fault=self.fault
        self.take_manual_control()
        self.driver.bus_enable_owned=False
        issued=self.epoch
        connection=self.driver.transport.epoch
        result=dict(action=action,address=address,value=value,write_ack=False,
                    read_address=read_address,read_value=None,read_error='',at=time.time())
        self.operator_result=result
        def checkpoint():
            if issued!=self.epoch or connection!=self.driver.transport.epoch:
                raise MotionCancelled('人工命令已被后续操作或连接变化取消')
        try:
            async with self._sequence:
                checkpoint()
                await self.driver.wire.write_register(address,value)
                checkpoint()
                result['write_ack']=True
                try:
                    words=await self.driver._read_words(read_address,1)
                    checkpoint()
                    result['read_value']=words[0]
                    if action=='reset_fault':
                        alarm=describe(words[0])
                        result['alarm']=alarm
                        result['cleared']=words[0]==0
                        self.sample.update(alarm=alarm,alarm_raw=words[0],alarm_code=alarm['code'],alarm_text=alarm['text'])
                        if alarm['reference_lost']:
                            self.reference.invalidate(alarm['text']+'：位置计数或反馈异常')
                    else:
                        result['matched']=words[0]==value
                        self.sample['di3_logic']=words[0]
                except MotionCancelled:
                    raise
                except Exception as exc:
                    result['read_error']=str(exc) or type(exc).__name__
                self.trace.add('operator_write_result',result=dict(result))
        except MotionCancelled:
            raise
        except Exception as exc:
            result['write_error']=str(exc) or type(exc).__name__
            self.trace.add('operator_write_result',result=dict(result))
            raise LabError('写应答未确认：'+result['write_error'],503)
        finally:
            if issued==self.epoch:
                self.manual_active=False
                self.manual_failed=False
                self.armed=was_armed and not was_active and not self.emergency
                # Never restore a saved boolean over newer reference evidence.
                self.home_status=previous_home if not was_home else 'cancelled'
                if was_home:
                    self.home_phase='idle'
                self.fault=previous_fault if self.emergency else ''
                self.state='IDLE' if self.armed else 'DISARMED'
        return self.snapshot()

    async def reset_fault(self, command):
        return await self.operator_write('reset_fault',0x0D01,1,0x0B22)

    def _speed_cap(self, mode):
        if mode == 'pv':
            return self.config.max_pv_speed
        return min(getattr(self.config,'max_'+mode+'_speed'),self.driver.parameters.get('max_velocity',0))

    async def _set_speed(self, command, issued):
        mode=command.get('mode')
        if mode not in ('pp','pv') or 'speed_cm_s' not in command:
            raise LabError('请明确指定 mode=pp/pv 和 speed_cm_s；旧共用比例接口不再接受',400)
        try:
            value=finite(command['speed_cm_s'])
            pr=self.config.speed_pr(value,mode)
        except (ValueError,TypeError) as exc:
            raise LabError(str(exc),400)
        if self.storage_error:
            raise LabError(self.storage_error)
        if mode=='pv' and pr:
            self.config.units.jog_rpm(value)
        if pr>self._speed_cap(mode):
            raise LabError('速度超过驱动器读回的最大速度限制')
        if value==0 and self.mode==mode:
            # A disk error must never defeat the user's zero-speed stop intent.
            await self.stop()
            issued=self.epoch
        desired=dict(self.speeds,**{mode:value})
        await asyncio.get_running_loop().run_in_executor(None,self.speed_store.save,desired)
        self.speeds=desired
        self._checkpoint(issued)
        if self.mode==mode:
            if not pr:
                return await self.stop()
            try:
                data=self.sample if self.mode=='pv' else await self.observe()
                self._checkpoint(issued)
                reason=None if self.mode=='pv' else blocked(data,self.direction)
                if reason:
                    raise LabError(reason)
                applied=pr
                if not applied:
                    return await self.stop()
                await self.driver.speed(mode,applied)
                self._checkpoint(issued)
                self.applied_speed=applied
            except MotionCancelled:
                raise
            except Exception as exc:
                self._fault('速度下发未确认：'+str(exc))
                raise LabError(self.fault,503)
        self.trace.add('speed_saved',mode=mode,cm_s=value)
        return self.snapshot()

    async def _home(self, command, issued):
        if command.get('confirm_homing') is not True:
            raise LabError('请确认回零路径与限位有效，HOME将搜索负限位',400)
        if self.mode is not None:
            raise LabError('请先停止当前动作再回原点')
        data=await self.observe()
        self._checkpoint(issued)
        reason=home_blocked(data)
        if reason:
            raise LabError(reason)
        self._clear_position_result()
        self.mode,self.direction,self.target_cm='home','down',None
        self.home_status='starting'
        self.home_phase='preparing'
        self.home_notice=''
        self.home_triggered=self.home_seen_incomplete=False
        self.home_seen_lower=self.home_seen_release=False
        self.home_stable=0
        self.home_last_raw=None
        self.home_connection=self.driver.transport.epoch
        self.started=time.monotonic()
        self.last_motion=self.started
        self.progress_raw=data['position_feedback']
        self.state='STARTING'
        def triggered():
            self.reference.invalidate('本次回零已启动，等待完整建立参考')
            self.home_triggered=True
            self.home_seen_lower=self.driver.home_start_sample['lower_limit']
            self.home_phase='leaving_lower' if self.home_seen_lower else 'seeking_lower'
            self.started=self.last_motion=time.monotonic()
        try:
            params=await self.driver.home(lambda:self._checkpoint(issued),triggered)
            self._checkpoint(issued)
            self._reconcile_fault('motion')
            self.state='HOMING'
            self.home_status='homing'
            self.trace.add('home_started',method=17,parameters=params)
        except MotionCancelled:
            raise
        except Exception as exc:
            self._fault('回零启动未确认：'+str(exc),self.home_triggered)
            raise LabError(self.fault,503)
        return self.snapshot()

    async def set_servo_given(self, enabled):
        # Explicit register controls supersede the automatic cleanup intent.
        # Relinquishing ownership does not assert that the drive is disabled.
        was_home=self.mode=='home'
        previous_home=self.home_status
        self.take_manual_control()
        self.driver.bus_enable_owned=False
        issued=self.epoch
        connection=self.driver.transport.epoch
        success=False
        def checkpoint():
            if issued!=self.epoch or connection!=self.driver.transport.epoch:
                raise MotionCancelled('使能给定操作已被停止或连接变化取消')
        try:
            async with self._sequence:
                checkpoint()
                # Send only STOP, never the previous PP/HOME disable program.
                await self.driver.stop(False,checkpoint,global_stop=True)
                checkpoint()
                deadline=time.monotonic()+self.config.servo_stop_timeout_s
                samples=[await self._observe_stop_feedback()]
                checkpoint()
                while True:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:
                        raise LabError('未确认静止，尚未切换使能给定')
                    await asyncio.sleep(self.config.stop_sample_interval_s)
                    checkpoint()
                    samples.append(await self._observe_stop_feedback())
                    checkpoint()
                    samples=samples[-self.config.stop_sample_count:]
                    if position_stable(samples,self.config):
                        break
                self.stop_confirmation='feedback'
                self.trace.add('servo_stationary_confirmed',enabled=enabled)
                if not enabled:
                    # Manual disable never issues the automatic 507 enable pulse.
                    self.sample.pop('di3_logic', None)
                    try:
                        await self.driver._write_register(0x0307, 0)
                    except Exception as exc:
                        checkpoint()
                        raise LabError('P03-07=0 写入或读回未确认，未执行强制DI切换：'
                                       + (str(exc) or type(exc).__name__), 503) from exc
                    checkpoint()
                    self.sample['di3_logic'] = 0
                await self.driver.set_force_servo_given(enabled,checkpoint)
                checkpoint()
                self.driver.jog_context=False
                self.driver.jog_running=False
                # Never restore a saved boolean over newer reference evidence. and not self.sample.get('alarm',{}).get('reference_lost',False)
                self.home_status=previous_home if not was_home else 'cancelled'
                if was_home:
                    self.home_phase='idle'
                success=True
                self.trace.add('servo_given',enabled=enabled,completion_confirmed=False)
        except MotionCancelled:
            raise
        except Exception as exc:
            if issued==self.epoch:
                self.fault='使能给定操作未确认：'+(str(exc) or type(exc).__name__)
                self.trace.add('servo_given_failed',enabled=enabled,error=self.fault)
            raise LabError(str(exc) or '使能给定操作未确认',503)
        finally:
            if issued==self.epoch:
                self.armed=False
                self.pending_stop=False
                self.manual_active=not success
                self.manual_failed=not success
                self.state='DISARMED' if success else 'MANUAL_LOCKED'
                if success:
                    self.fault='软件急停已锁定；点击软件急停按钮解锁' if self.emergency else ''
        return self.snapshot()

    @asynccontextmanager
    async def _startup_reads(self, action):
        self.startup_preparing = action in ('home', 'goto', 'min', 'max')
        self.driver.startup_observer = self._accept_observation if self.startup_preparing else None
        try:
            yield
        finally:
            self.driver.startup_observer = None
            self.startup_preparing = False

    async def command(self, command):
        action=command.get('action')
        if action != 'heartbeat':
            self.diagnostics.interrupt()
        if action=='reset_estop':
            return await self.reset_estop()
        if action in ('servo_p03_enable','servo_p03_disable'):
            return await self.operator_write(action,0x0307,1 if action=='servo_p03_enable' else 0,0x0307)
        if action in ('servo_enable','servo_disable'):
            return await self.set_servo_given(action=='servo_enable')
        if action in ('stop','estop'):
            cancelled=command.get('intent_id')
            if isinstance(cancelled,str) and cancelled and action=='stop':
                if cancelled in self.closed or (self.intent and cancelled!=self.intent):
                    if cancelled not in self.closed:
                        self.closed.append(cancelled)
                    self.trace.add('obsolete_stop_ignored',intent=cancelled)
                    return self.snapshot()
                self.closed.append(cancelled)
            return await self.stop(action=='estop',global_stop=action=='estop' or not cancelled)
        if action=='reset_fault':
            return await self.reset_fault(command)
        if action=='heartbeat':
            if (self.mode=='pv' and self.state=='MOVING' and self.intent == command.get('intent_id')
                    and time.monotonic()-self.last_heartbeat>=self.config.deadman_s):
                self._stop_intent(reason='点动保活超时，迟到保活不能恢复运动')
            if self.emergency or self.estop_active or self.pending_stop or not self.intent or command.get('intent_id')!=self.intent or self.mode!='pv':
                raise LabError(self.fault or self.stop_reason or '当前点动已结束，保活不会重新启动运动')
            self.last_heartbeat=time.monotonic()
            return self.snapshot()
        issued=self.epoch
        checkpoint=self._jog_checkpoint if action in ('up','down') else self._checkpoint
        async with self._sequence, self._startup_reads(action):
            checkpoint(issued)
            if action=='set_speed':
                return await self._set_speed(command,issued)
            if action=='set_retracted_zero':
                raise LabError('普通人工设零已停用；请使用模式17回原点建立参考',400)
            if action in ('home','goto','min','max') and self.mode is None:
                if self.reference.pending or not self.driver.expected_words:
                    await self._read_configuration()
                    checkpoint(issued)
            if action=='home':
                return await self._home(command,issued)
            if action not in ('up','down','goto','max','min'):
                raise LabError('未知升降动作',400)
            if self.mode=='home':
                raise LabError('回零进行中，普通运动被禁止；可执行停止')
            if not self.trusted and action not in ('up','down'):
                raise LabError('位置参考待核验；待反馈及参数核验完成后重新启动' if self.reference.established else '位置参考未可信，请先完成模式17回原点')
            intent=command.get('intent_id')
            if action in ('up','down'):
                if not isinstance(intent,str) or not 1<=len(intent)<=128:
                    raise LabError('新点动必须带唯一 intent_id',400)
                if intent in self.closed:
                    raise LabError('已结束的运动意图，拒绝重启')
                if self.mode=='pv' and self.intent==intent and self.direction==action:
                    self.last_heartbeat=time.monotonic()
                    return self.snapshot()
            if self.mode:
                self._stop_intent()
                issued=self.epoch
                if not await self._confirm_stop():
                    self._fault('切换动作前未确认停止')
                    raise LabError('切换动作前未确认停止')
                checkpoint(issued)
            data=self.sample if action in ('up','down') else await self.observe()
            checkpoint(issued)
            if not self.trusted and action not in ('up','down'):
                raise LabError('位置参考待核验；待反馈及参数核验完成后重新启动' if self.reference.established else '新反馈使位置参考失效，请重新回原点')
            current=self.config.cm(data.get('position_feedback',0)-self.zero)
            mode='pv' if action in ('up','down') else 'pp'
            cm=target=None
            if mode=='pp':
                if action=='min':
                    cm=self.config.soft_lower_cm
                elif action=='max':
                    cm=self.config.soft_upper_cm
                elif 'target_cm' in command:
                    cm=finite(command['target_cm'])
                else:
                    cm=self.config.units.percent_to_cm(command.get('height',-1),self.config.travel_cm)
                if not self.config.soft_lower_cm<=cm<=self.config.soft_upper_cm:
                    raise LabError('目标超出软件上下限',400)
                target=self.config.units.target(cm,self.zero)
                delta=target-data['position_feedback']
                if abs(delta)<=self.config.pulse(self.config.pp_tolerance_cm) and abs(data['speed_rpm'])<=1:
                    second=await self.observe()
                    checkpoint(issued)
                    if not self.trusted:
                        raise LabError('位置参考待核验；待反馈及参数核验完成后重新启动' if self.reference.established else '位置参考已失效，请重新回零')
                    if (abs(second['speed_rpm'])<=1 and
                        abs(second['position_feedback']-data['position_feedback'])<=20 and
                        abs(target-second['position_feedback'])<=self.config.pulse(self.config.pp_tolerance_cm)):
                        self.target_cm=self.position_target_cm=cm
                        self.position_status='already_at_target'
                        self.position_detail='当前位置已在目标范围，未启动运动'
                        return self.snapshot()
                    data=second
                    delta=target-data['position_feedback']
                direction='up' if delta>0 else 'down'
            else:
                direction=action
            reason=None if mode=='pv' else blocked(data,direction)
            if reason:
                raise LabError(reason)
            # A trusted reference permits PP from outside to any in-range target.
            outside=current < self.config.soft_lower_cm-.001 or current > self.config.soft_upper_cm+.001
            if mode=='pp' and not outside and ((current>=self.config.soft_upper_cm and direction=='up') or (current<=self.config.soft_lower_cm and direction=='down')):
                raise LabError('软件行程边界禁止该方向')
            speed=self.config.speed_pr(self.speeds[mode],mode)
            if speed>self._speed_cap(mode):
                raise LabError('期望速度超过驱动器最大速度限制')
            if mode=='pv' and speed:
                self.config.units.jog_rpm(self.speeds['pv'])
            if not speed:
                raise LabError('速度为0或剩余距离不足以安全点动，不启动运动')
            if mode=='pp':
                self.position_status='preparing'
                self.position_target_cm=cm
                self.position_detail='准备目标、速度及使能给定'
                self.position_stable=0
                self.position_last_raw=None
                self.position_connection=self.driver.transport.epoch
                self.pp_no_motion=False
            else:
                self._clear_position_result()
            self.state='STARTING'
            self.stop_confirmation=None
            self.jog_no_motion=False
            self.stop_reason=''
            self.mode,self.direction,self.target_cm,self.intent=mode,direction,cm,intent
            self.last_heartbeat=self.started=self.last_motion=time.monotonic()
            self.progress_raw=data.get('position_feedback',0)
            if mode=='pv':
                self.armed=True
                self.fault=''
            try:
                await self.driver.start(mode,speed,target,direction,lambda:checkpoint(issued))
                checkpoint(issued)
                self.applied_speed=speed
                self._reconcile_fault('motion')
                self.state='MOVING'
                if mode=='pp':
                    self.position_status='moving'
                    self.position_detail='绝对定位启动已应答'
                self.started=self.last_motion=time.monotonic()
                if mode=='pv':
                    # Preparation/readback time is not motion time. A fresh
                    # stop epoch was checked above, so a released hold cannot
                    # be revived by granting the first actual-motion window.
                    self.last_heartbeat=max(self.last_heartbeat,self.started)
                self.trace.add('started',mode=mode,direction=direction,target_cm=cm,intent=intent)
            except MotionCancelled:
                raise
            except Exception as exc:
                self._fault('启动未确认：'+str(exc),getattr(exc,'reference_lost',False))
                raise LabError(self.fault,503)
            return self.snapshot()

    async def _monitor_home(self,data):
        if data['alarm_code']==0x601:
            self._fault('回原点失败；保留601，按需人工复位',True,kind='alarm601')
            return
        reason=home_blocked(data)
        if reason:
            self._fault('回零中断：'+reason,True,kind='limits')
            return
        now=time.monotonic()
        self.home_notice=''
        stalled=self._stalled(data,now)
        reversal_budget=self.driver.parameters.get('home_speed',0)/max(1,self.driver.parameters.get('home_acceleration',1))+self.config.stall_s
        if not data['home_attained'] and stalled and now-self.last_motion>max(self.config.stall_s,reversal_budget):
            self.diagnostics.on_no_motion(data)
            self.home_notice='回零指令已应答，未检测到运动；请观察机构与负限位'
        if now-self.started>self.config.home_timeout_s:
            self.home_notice='回零已超过控制台观察时间，尚未确认完成；请观察驱动器状态'
        if not self.home_seen_incomplete and now-self.started>self.config.home_start_timeout_s:
            self.home_notice='未观察到本次回零完成位变化，尚未确认回零完成'
        if self.driver.force_status()['selection']!=0 or data.get('di3_logic')!=1 or data.get('di3_function')!=1 or not (data['di_monitor']&4):
            self._fault('HOME使能给定或物理DI配置改变',True)
            return
        if not self.home_seen_incomplete or not data['home_attained']:
            self.home_stable=0
            return
        raw=data['position_feedback']
        # This task's incomplete->complete status establishes completion.
        # DI/position remain observations, not another host arrival gate.
        if self.home_connection==self.driver.transport.epoch and self.state=='HOMING':
            issued=self.epoch
            await asyncio.get_running_loop().run_in_executor(None,self.store.save,self.config.home_reference_pulse)
            if issued!=self.epoch or self.pending_stop or self.state!='HOMING':
                return
            self.zero=self.config.home_reference_pulse
            self.reference.establish()
            self.home_status='complete'
            self.home_phase='complete'
            self.home_triggered=False
            self._stop_intent(completed=True)
            self.trace.add('home_confirmed',reference_pulse=self.zero,final_raw=raw)

    async def _monitor_motion(self,data):
        reason=None if self.mode=='pv' else blocked(data,self.direction)
        if reason:
            self._fault(reason,data['alarm']['reference_lost'],kind='limits')
            return
        if self.mode=='pv':
            if self.driver.force_status()['selection'] != 0:
                self._fault('强制DI已改变，物理限位不可依赖',kind='force')
                return
            no_motion=self._stalled(data,time.monotonic())
            if no_motion!=self.jog_no_motion:
                self.trace.add('jog_motion_observation',motion_detected=not no_motion)
            self.jog_no_motion=no_motion
            if no_motion:
                self.diagnostics.on_no_motion(data)
            return
        height=self.config.cm(data['position_feedback']-self.zero)
        lower,upper=self.config.soft_lower_cm,self.config.soft_upper_cm
        if (self.direction=='up' and height>upper+self.config.home_tolerance_cm) or (self.direction=='down' and height<lower-self.config.home_tolerance_cm):
            self._fault('反馈超出软件行程保护范围',kind='bounds')
            return
        if self.mode=='pp':
            if not self.trusted:
                self._fault(self.reference.reason or '定位参考待核验',kind='reference')
                return
            if self.driver.force_status()['selection']!=0 or data.get('di3_function')!=1 or data.get('di3_logic')!=1 or not (data['di_monitor']&4):
                self._fault('PP使能给定或物理DI配置改变')
                return
            raw=data['position_feedback']
            in_target=abs(height-self.target_cm)<=self.config.pp_tolerance_cm
            reached=bool(data['status_word'] & 1)
            self.pp_no_motion=self._stalled(data,time.monotonic()) and not in_target
            if self.pp_no_motion:
                self.diagnostics.on_no_motion(data)
            if in_target:
                self.position_status='settling'
                self.position_detail='驱动到位，准备失能收尾' if reached else '已进入目标范围，等待驱动到位信号'
            else:
                self.position_status='moving'
                self.position_detail='定位指令已应答，未检测到运动' if self.pp_no_motion else '正在定位'
            if in_target and reached and self.position_connection==self.driver.transport.epoch:
                self._stop_intent(reason='目标到位',completed=True)
                self.trace.add('position_reached',target_cm=self.position_target_cm,actual_cm=height,tolerance_cm=self.config.pp_tolerance_cm)
            return

    def _stalled(self,data,now):
        raw=data['position_feedback']
        if abs(data['speed_rpm'])>1 or self.progress_raw is None or abs(raw-self.progress_raw)>=2:
            self.progress_raw=raw
            self.last_motion=now
        return now-self.started>self.config.startup_grace_s and now-self.last_motion>self.config.stall_s

    async def _poll_loop(self):
        while not self._closed:
            # Stop confirmation owns fresh motion feedback. Ordinary status
            # polling resumes during the configured holds and after cleanup.
            if (self.startup_preparing or self.pending_stop) and not self.driver.disable_hold_active:
                await asyncio.sleep(.02)
                continue
            try:
                data=await self.observe()
                if data['eeprom_write']!=0 and self.mode in ('pp','home'):
                    self._fault('P0C-13 已变为非0，停止并禁止继续写运动参数',kind='eeprom')
                if self.state=='HOMING':
                    await self._monitor_home(data)
                elif self.state=='MOVING':
                    await self._monitor_motion(data)
                if self._estop_clear_pending and not self.pending_stop and not getattr(self,'manual_active',False):
                    if await self._send_estop_clear() and not self.estop_active:
                        await self._post_estop_recover(self._estop_generation)
                if (not self.estop_active and not self._estop_clear_pending
                        and self.estop_recovery['state']=='pending' and not getattr(self,'manual_active',False)):
                    await self._post_estop_recover(self._estop_generation)
                if not self.pending_stop and not getattr(self,'manual_active',False) and not self._sequence.locked():
                    async with self._sequence:
                        issued=self.epoch
                        if self.mode in ('pp','home') and self.state in ('MOVING','HOMING'):
                            await self.driver.check_active_parameters(self.mode,lambda:self._checkpoint(issued))
                        if self.mode=='pv' and self.state=='MOVING':
                            if time.monotonic()-self.last_heartbeat >= self.config.deadman_s:
                                self._stop_intent(reason='点动保活超时')
                            else:
                                await self.driver.renew_jog(self.direction,lambda:self._checkpoint(issued))
                        if self.mode is None and self.reference.pending:
                            await self._read_configuration()
                        # Display-only register rotation is suspended.
                        if self.mode=='pp' and self.state in ('MOVING','HOMING'):
                            self.driver.require_monitor_fresh()
            except asyncio.CancelledError:
                raise
            except MotionCancelled:
                pass
            except ParameterChanged as exc:
                self._fault(str(exc),exc.reference_lost,kind='configuration')
            except Exception as exc:
                self.reference.require_verification('状态采集暂不可用，待恢复后核验')
                self._fault('状态采集/保护失败：'+(str(exc) or type(exc).__name__),kind='observation')
            await asyncio.sleep(self.config.poll_s)

    async def _watchdog(self):
        while not self._closed:
            now=time.monotonic()
            if self.mode=='pv' and self.state=='MOVING' and now-self.last_heartbeat>=self.config.deadman_s:
                self._stop_intent(reason='点动保活超时：超过 %.2g 秒未收到心跳，已请求停止'%self.config.deadman_s)
            preparing = self.startup_preparing and self.state == 'STARTING' and self.mode in ('pp','home')
            if self.mode and not preparing and self.state in ('MOVING','HOMING','STARTING') and self.sample_at and now-self.sample_at>self.config.control_latency_s:
                self.reference.require_verification('位置反馈过期，待恢复后核验')
                self._fault('位置反馈超过保护延迟预算，运动状态未知',kind='observation')
            if self.pending_stop:
                issued=self.epoch
                try:
                    await self._confirm_stop()
                except Exception as exc:
                    if issued==self.epoch and self.pending_stop:
                        self._stop_wait_error(exc)
            await asyncio.sleep(self.config.stop_retry_interval_s if self.pending_stop else .05)

    async def _fast_estop_loop(self):
        """Observe DI6 edges; motion cancellation is performed while ESTOP is held."""
        while not self._closed:
            try:
                fn = self.sample.get('di6_function')
                logic = self.sample.get('di6_logic')
                if fn == 34 and logic in (0, 1):
                    sample_started = time.monotonic()
                    monitor = (await self.driver.wire.read_registers(0x0B03, 1))[0]
                    sample_started = min(sample_started, self.driver.shared_reads.di_started or sample_started)
                    level = (int(monitor) >> 5) & 1
                    active = (level == 1) if logic == 1 else (level == 0)
                    await self._watch_estop(active, sample_started)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            # 急停锁存/按下期间最快；运动中次之；空闲时降低总线占用。
            await asyncio.sleep(.03 if (self.estop_latched or self.estop_active)
                                else (.05 if self.mode else .2))

    def snapshot(self):
        data=dict(self.sample)
        data['eeprom_check']=self.driver.eeprom_status()
        data['force_inputs']=self.driver.force_status()
        data['home_exit_stage']=getattr(self.driver,'home_exit_stage',None)
        data['home_exit_pending']=self._home_exit_required
        data['stop_reason']=self.stop_reason
        data['stop_notice']=(self.driver.bus_hold_notice or self.stop_notice) if self.pending_stop else ''
        data['stop_confirmation']=self.stop_confirmation
        data['position_reference']=self.reference.snapshot()
        data['motion_notice']='命令已应答，未检测到运动' if self.mode=='pv' and self.state=='MOVING' and self.jog_no_motion else ''
        if self.mode=='pp' and self.state=='MOVING' and self.pp_no_motion:
            data['motion_notice']='定位指令已应答，未检测到运动'
        if self.mode=='home':
            data['motion_notice']=self.home_notice
        data['motion_advice']=''
        if self.mode=='pv' and data['motion_notice'] and data.get('alarm_code') == 0x950:
            data['motion_notice']+='（Er.950）'
            data['motion_advice']='当前存在Er.950，可能是驱动器内部仍在阻止运动。请先松开点动，待停止命令应答后点击“人工故障复位”，再手动点动。工具不会自动复位。'
        data['unit_verification']=self.driver.unit_status()
        data['parameter_monitor']=self.driver.monitor_status()
        data['observed_motion']=self._observed_motion
        data['untracked_motion']=bool(self._observed_motion and not self.mode and not self.pending_stop and not getattr(self,'manual_active',False))
        raw=data.get('position_feedback')
        height=self.config.cm(raw-self.zero) if raw is not None else None
        data['positioning']=dict(status=self.position_status,target_cm=self.position_target_cm,
            error_cm=None if height is None or self.position_target_cm is None else self.position_target_cm-height,
            tolerance_cm=self.config.pp_tolerance_cm,detail=self.position_detail)
        age=None if not self.sample_at else time.monotonic()-self.sample_at
        fresh=age is not None and age<max(1.,self.config.poll_s*3)
        speeds={}
        for mode in ('pp','pv'):
            cm_s=self.speeds[mode]
            pr=self.config.pulse(cm_s)
            speeds[mode]=dict(requested_cm_s=cm_s,min_cm_s=self.config.cm(getattr(self.config,'min_'+mode+'_speed')),
                max_cm_s=self.config.cm(getattr(self.config,'max_'+mode+'_speed')),pr_s=pr,
                rpm=self.config.units.rpm(pr),ratio=pr/getattr(self.config,'max_'+mode+'_speed'))
        params=dict(self.driver.parameters)
        params['stale']=params.get('connection_epoch')!=self.driver.transport.epoch or not fresh
        data.update(state=self.state,motion=('homing' if self.state=='HOMING' else self.direction if self.state=='MOVING' else 'unknown' if self.pending_stop else 'stop_acknowledged' if self.stop_confirmation=='ack' else 'stopped'),
            height_cm=height,total_height_cm=None if height is None else self.config.base_cm+height,
            height=None if height is None else height/self.config.travel_cm*100,target_cm=self.target_cm,
            target_height=None if self.target_cm is None else self.target_cm/self.config.travel_cm*100,
            speeds=speeds,applied_speed_pr_s=self.applied_speed,command_speed_cm_s=self.config.cm(self.applied_speed),
            position_trusted=self.trusted,zero_pulse=self.zero,armed=self.armed,pending_stop=self.pending_stop,
            estop_latched=self.estop_active,estop_active=self.estop_active,software_estop_locked=self.emergency,
            estop_cleanup=dict(pending=self._estop_clear_pending,error=self._estop_cleanup_error),
            estop_recovery=dict(self.estop_recovery),
            intent_id=self.intent,epoch=self.epoch,faults=[x for x in (self.fault,self.storage_error) if x],
            travel_height_cm=self.config.travel_cm,base_height_cm=self.config.base_cm,
            soft_lower_cm=self.config.soft_lower_cm,soft_upper_cm=self.config.soft_upper_cm,
            home_status=self.home_status,home_phase=self.home_phase,parameters=params,alarm_history=list(self.alarms),operator_result=self.operator_result,
            limit_protection=dict(host='PP目标校验；基础JOG仅按物理限位方向拦截，不依赖软件高度',
                driver='待实机验证：不假定P0A/P10软限位覆盖PV/JOG或HOME；仅只读观察',
                motion_profile_verified=self.config.motion_profile_verified,mechanical='无电机抱闸；传动自锁，机械端点非日常停止方式'),
            limits={'min':bool(self.trusted and height is not None and height<=self.config.soft_lower_cm),
                    'max':bool(self.trusted and height is not None and height>=self.config.soft_upper_cm)},
            observed_age_s=age)
        # Raw bus takeover does not run the ordinary PP/PV state machine.
        # Never report its untracked motion as a confirmed software idle state.
        data['manual_active'] = bool(getattr(self, 'manual_active', False))
        data['manual_failed'] = bool(getattr(self, 'manual_failed', False))
        data['underlying_control_state'] = self.state
        if data['manual_active']:
            data['state'] = 'MANUAL_LOCKED' if data['manual_failed'] else 'MANUAL'
            data['motion'] = 'unknown' if self.pending_stop else 'manual'
        return dict(online=fresh,control_mode=self.config.mode,implementation='candidate',details=data)

    async def close(self, stop=True):
        try:
            if stop and (self.mode or self.pending_stop or getattr(self,'manual_active',False)):
                await self.stop()
        finally:
            self._closed=True
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks,return_exceptions=True)
            await self.driver.transport.shutdown()
            if self.diagnostics.task:
                await asyncio.gather(self.diagnostics.task, return_exceptions=True)
