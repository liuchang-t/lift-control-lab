from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from baseline.lift_modbus import OukeServoLiftClient, normalize_alarm_code, format_alarm_code, di_input_active
from .model import LabError
from .alarms import describe, blocked, jog_blocked, home_blocked
from baseline.lift_modbus import registers_to_int32_le_word, build_write_single_register, parse_write_single_register
from .standstill import position_stable
from .shared_reads import SharedReads, fresh_feedback
from .units import command_units_per_revolution, signed_word
from .registers import PREFLIGHT_GROUPS, MONITOR_ADDRESSES, MONITOR_GROUPS, MONITOR_INTERVAL, MONITOR_MAX_AGE, REFERENCE_ADDRESSES


class ParameterChanged(LabError):
    def __init__(self,message,reference_lost=False):
        super().__init__(message)
        self.reference_lost=reference_lost


class StopNotSettled(LabError):
    reference_lost = False


class HoldElapsed(Exception):
    pass


class HomeFaultDeferred(LabError):
    pass


class Driver:
    def __init__(self, config, transport):
        self.config, self.transport = config, transport
        self.wire = OukeServoLiftClient(config.host, config.port, slave_id=config.slave_id, timeout=config.timeout)
        self.wire.transport = transport
        self._eeprom_value = None
        self._eeprom_at = None
        self._eeprom_epoch = None
        self._eeprom_error = ''
        self.parameters = {}
        self.parameter_words = {}
        self.expected_words = {}
        self.unit_error = ''
        self._limit_config_epoch = None
        self.monitor_index = 0
        self.monitor_last = 0.
        self.monitor_started = 0.
        self.force_requested = {}
        self.force_observed = None
        self.force_error = ''
        self.bus_enable_owned = False
        self.home_cleanup_serial = 0
        self.bus_hold_notice = ''
        self.jog_context = False
        self.jog_running = False
        self.jog_enable_epoch = None  # Last acknowledged command, not power-stage feedback.
        self.jog_last_sent = 0.
        self.home_exit_stage = None
        self._home_exit_edge_attempted = False
        self.shared_reads = SharedReads(self.wire.read_registers, transport,
            lambda: self._bus_cleanup_tail is not None or self.home_exit_in_progress)
        self.wire.read_registers = self.shared_reads
        self._exit_readback = None
        self.disable_hold_active = False

    @property
    def bus_enable_owned(self):
        return self._bus_enable_owned

    @bus_enable_owned.setter
    def bus_enable_owned(self, value):
        self._bus_enable_owned=value
        if not value:
            self._bus_cleanup_tail=None

    @property
    def home_enable_owned(self):
        """Compatibility name for the shared PP/HOME S-ON ownership."""
        return self.bus_enable_owned

    @home_enable_owned.setter
    def home_enable_owned(self, value):
        self.bus_enable_owned = value

    async def read_force_inputs(self, di=None):
        try:
            words=await self.wire.read_registers(0x0D11,2)
            if di is None:
                di=(await self.wire.read_registers(0x0B03,1))[0]
            self.force_observed=dict(selection=words[0],given=words[1],di3=(di>>2)&1,di_monitor=di,
                                     at=time.monotonic(),epoch=self.transport.epoch)
            self.force_error=''
            return words
        except Exception as exc:
            self.force_error=str(exc) or type(exc).__name__
            self.force_observed=None
            raise

    def force_status(self):
        item=self.force_observed
        valid=bool(item and item['epoch']==self.transport.epoch)
        age=time.monotonic()-item['at'] if valid else None
        fresh=valid and age<=max(self.config.control_latency_s,self.config.poll_s*3)
        requested={str(a):v['value'] for a,v in self.force_requested.items() if v['epoch']==self.transport.epoch}
        return dict(selection=item['selection'] if fresh else None,given=item['given'] if fresh else None,
                    di3=item['di3'] if fresh else None,requested=requested,age_s=age,
                    fresh=fresh,error=self.force_error,completion_confirmed=False)

    async def write_force_input(self,address,value):
        if (address,value)==(0x0D12,511):
            async with self.transport.lock.burst():
                return await self._write_force_input(address,value)
        return await self._write_force_input(address,value)

    async def _write_force_input(self,address,value):
        self.force_requested[address]=dict(value=value,epoch=self.transport.epoch)
        self.force_observed=None
        try:
            await self.wire.write_register(address,value)
        except Exception as exc:
            self.force_error=str(exc) or type(exc).__name__
            raise
        words=await self.read_force_inputs()
        actual=words[address-0x0D11]
        self.transport.trace.add('force_input_readback',address=address,requested=value,actual=actual,
                                 di3=self.force_observed['di3'],matched=actual==value)
        if actual!=value:
            raise LabError('P0D-%s 给定读回不一致：下发 %s，读回 %s；未确认使能完成'%
                           (17 if address==0x0D11 else 18,value,actual))

    async def _read_words(self,address,count):
        values=await self.wire.read_registers(address,count)
        now=time.monotonic()
        for offset,value in enumerate(values):
            self.parameter_words[address+offset]=dict(value=value,at=now,epoch=self.transport.epoch)
        return values

    def _word(self,address):
        item=self.parameter_words.get(address)
        if not item or item['epoch']!=self.transport.epoch:
            raise ValueError('单位参数尚未完整读取或连接已变化')
        return item['value']

    def _unsigned32(self,address):
        return self._word(address)+(self._word(address+1)<<16)

    def unit_status(self):
        result=dict(status='unknown',path='unknown',consistent=None,physical_verified=False,
                    mechanical_verified=False,mechanical_cm_per_rev=self.config.cm_per_rev,
                    configured_command_per_rev=self.config.pulses_per_rev,encoder_counts_per_rev=None,
                    pulses_setting=None,pulses_setting_words=None,gear_numerator=None,gear_denominator=None,
                    effective_command_per_rev=None,effective_fraction=None,observed_age_s=None,
                    connection_epoch=self.transport.epoch,issues=[])
        evidence=('P05-02双字按参数范围和地址空档推定，案例单字写入存在证据差异；'
                  '直接值再次上电生效，读回不证明已生效。P05-02=0时N=编码器线数×分母/分子为推导，待固件实机核验。'
                  '机械每转位移来自配置，读回一致不等于有效比例已验证。')
        try:
            if self.unit_error:
                raise ValueError(self.unit_error)
            order=self._word(0x0C1A)
            result['word_order']=order
            result['pulses_setting_words']=[self._word(0x0502),self._word(0x0503)]
            if order!=self.config.low_word_setting or order!=1:
                raise ValueError('P0C-26 不符合已核实的低字优先方式，不能解释双字参数')
            setting=self._unsigned32(0x0502)
            encoder=self._unsigned32(0x001F)
            numerator=self._unsigned32(0x0507)
            denominator=self._unsigned32(0x0509)
            result.update(pulses_setting=setting,encoder_counts_per_rev=encoder,gear_numerator=numerator,
                          gear_denominator=denominator,path='direct' if setting else 'ratio')
            ratio=command_units_per_revolution(setting,encoder,numerator,denominator)
            result['effective_fraction']='%s/%s'%(ratio.numerator,ratio.denominator)
            if ratio.denominator!=1:
                raise ValueError('推导每转指令数不是整数，不能取整后当作有效换算')
            result['effective_command_per_rev']=ratio.numerator
            if ratio.numerator!=self.config.pulses_per_rev:
                raise ValueError('驱动读回每转指令数 %s 与配置 %s 不一致'%(ratio.numerator,self.config.pulses_per_rev))
            result['consistent']=True
            result['status']='simulated_consistent' if self.config.mode=='sim' else 'consistent'
        except ValueError as exc:
            result['issues']=[str(exc)]
            missing='尚未完整读取' in str(exc) or bool(self.unit_error)
            result['status']='unknown' if missing else 'mismatch'
            result['consistent']=None if missing else False
        addresses=[0x0C1A,0x001F,0x0020,0x0502,0x0503,0x0507,0x0508,0x0509,0x050A]
        observations=[self.parameter_words.get(a) for a in addresses]
        if all(observations):
            result['observed_age_s']=max(time.monotonic()-x['at'] for x in observations)
        result['reason']='；'.join(result['issues'])
        result['notice']=((result['reason']+'；') if result['reason'] else '')+evidence
        return result

    async def read_unit_parameters(self):
        self.unit_error=''
        try:
            for address,count in [(0x0C1A,1),(0x001F,2),(0x0502,2),(0x0507,4)]:
                await self._read_words(address,count)
        except Exception as exc:
            self.unit_error='单位参数读取失败：'+str(exc)
        return self.unit_status()

    async def require_units(self):
        result=await self.read_unit_parameters()
        if result['consistent'] is not True:
            raise ParameterChanged(result['reason'] or '单位换算依据未知',True)
        return result

    def invalidate_parameters(self):
        self.parameter_words.clear()
        self.expected_words.clear()
        self.unit_error=''

    def _changed(self,address,values):
        for offset,value in enumerate(values):
            current=address+offset
            if current in self.expected_words and self.expected_words[current]!=value:
                raise ParameterChanged('驱动参数 0x%04X 已改变（期望 %s，读回 %s），请检查后重新允许控制'%
                                       (current,self.expected_words[current],value),current in REFERENCE_ADDRESSES)

    async def _check_block(self,address,count):
        values=await self._read_words(address,count)
        self._changed(address,values)
        return values

    async def establish_parameter_baseline(self):
        values={}
        for address,count in PREFLIGHT_GROUPS:
            words=await self._read_words(address,count)
            values.update({address+i:word for i,word in enumerate(words)})
        changed=any(address in self.expected_words and self.expected_words[address]!=value
                    for address,value in values.items() if address in REFERENCE_ADDRESSES)
        self.expected_words=values
        self.monitor_started=time.monotonic()
        return changed

    async def verify_before_motion(self):
        await self.require_units()
        for address,count in PREFLIGHT_GROUPS:
            # JOG speed is prepared separately and is not a PP/HOME invariant.
            if address == 0x4604:
                continue
            await self._check_block(address,count)

    async def _write_checked(self,address,values):
        if address==0x0D12 and values==[511]:
            async with self.transport.lock.burst():
                return await self._write_checked_inner(address,values)
        return await self._write_checked_inner(address,values)

    async def _write_checked_inner(self,address,values):
        if len(values)==1:
            await self.wire.write_register(address,values[0])
        else:
            await self.wire.write_registers(address,values)
        combined = (address == 0x0D11 and values == [0] and
                    (self._bus_cleanup_tail is not None or self.home_exit_stage == 'exit'))
        actual=await self._read_words(address,2 if combined else len(values))
        if combined:
            if actual != [0,511]:
                raise LabError('总线运动失能收尾读回不一致，停止状态待确认')
            self._exit_readback = self.shared_reads.barrier()
            di=(await self._read_words(0x0B03,1))[0]
            self.force_observed=dict(selection=actual[0],given=actual[1],di3=(di>>2)&1,
                                     di_monitor=di,at=time.monotonic(),epoch=self.transport.epoch)
            self.force_error=''
            actual = actual[:1]
        if actual!=values:
            raise ParameterChanged('自写参数 0x%04X 读回不一致'%address,address in REFERENCE_ADDRESSES)
        # Only a successful explicit write+readback updates the expectation.
        self.expected_words.update({address+i:value for i,value in enumerate(actual)})

    async def _write_register(self,address,value):
        await self._write_checked(address,[value])

    async def _write_int32(self,address,value):
        from baseline.lift_modbus import int32_to_registers_le_word
        await self._write_checked(address,int32_to_registers_le_word(value))

    async def _ensure_bus_mode(self):
        # Some drives reject rewriting P02-00=9 even when already in bus mode.
        current=await self._read_words(0x0200,1)
        if current != [9]:
            await self._write_register(0x0200,9)

    async def check_active_parameters(self,mode,checkpoint):
        blocks=[(0x4604,1)] if mode=='pv' else [(0x1003,1)]
        if mode=='pp':
            blocks.extend([(0x100E,2),(0x1017,10),(0x0306,2)])
            if self.force_status()['selection'] != 0:
                raise ParameterChanged('PP运动期间强制DI已改变',False)

        elif mode=='home':
            blocks.extend([(0x1023,7),(0x0306,2)])
        for address,count in blocks:
            checkpoint()
            await self._check_block(address,count)
            checkpoint()

    async def monitor_parameter_turn(self,compare=False,mode=None):
        now=time.monotonic()
        if now-self.monitor_last<MONITOR_INTERVAL or self.transport.lock.locked():
            return
        address,count=MONITOR_GROUPS[self.monitor_index]
        self.monitor_index=(self.monitor_index+1)%len(MONITOR_GROUPS)
        self.monitor_last=now
        values=await self._read_words(address,count)
        # Idle 0x4604 may revert (observed 600 -> 100). Keep its actual
        # readback visible without revoking readiness or replacing user speed.
        # Active JOG checks it strictly in check_active_parameters instead.
        if compare and address != 0x4604 and (mode!='pp' or address in (0x1003,0x100E,0x1017)):
            self._changed(address,values)

    def monitor_status(self):
        now=time.monotonic()
        ages=[now-self.parameter_words[address]['at'] for address in self.expected_words
              if address in MONITOR_ADDRESSES and address in self.parameter_words]
        return dict(interval_s=MONITOR_INTERVAL,nominal_cycle_s=MONITOR_INTERVAL*len(MONITOR_GROUPS),
                    max_age_s=max(ages) if ages else None,allowed_age_s=MONITOR_MAX_AGE,
                    notice='展示轮转已暂停；PP/HOME保留控制参数核对，JOG给定按操作读取。')

    def require_monitor_fresh(self):
        # Only PP invokes this guard. HOME/JOG parameters are not dependencies
        # of a PP task, even if they remain visible in the monitoring table.
        addresses={0x1003,0x100E,0x100F,*range(0x1017,0x1021)}
        if not self.expected_words:
            return
        now=time.monotonic()
        if any(address not in self.parameter_words or
               self.parameter_words[address]['epoch']!=self.transport.epoch or
               now-self.parameter_words[address]['at']>MONITOR_MAX_AGE
               for address in addresses):
            raise ParameterChanged('PP运行参数监视超过12秒未更新，已停止等待重新检查',True)

    async def read_eeprom_setting(self):
        # Read only: never write P0C-13, including when its value is 1.
        try:
            value = (await self.wire.read_registers(0x0C0D, 1))[0]
        except Exception as exc:
            self._eeprom_value = None
            self._eeprom_error = str(exc) or type(exc).__name__
            raise
        self._eeprom_value = value
        self._eeprom_at = time.monotonic()
        self._eeprom_epoch = self.transport.epoch
        self._eeprom_error = ''
        return value

    def eeprom_status(self):
        age = None if self._eeprom_at is None else time.monotonic()-self._eeprom_at
        fresh = (age is not None and age < max(1.0, self.config.poll_s*3)
                 and self._eeprom_epoch == self.transport.epoch and not self._eeprom_error)
        value = self._eeprom_value if fresh else None
        if value == 1:
            status = 'warning'
            message = 'P0C-13 = 1：EEPROM 更新已开启（P0B/P0D 组除外）。频繁写 P10 参数存在 EEPROM 损耗风险；请先人工核实。工具不会自动修改，当前不允许通过运动预检。'
        elif value == 0:
            status = 'ok'
            message = 'P0C-13 = 0：通信写参不更新 EEPROM。此项检查通过，不代表其他运动条件已满足。'
        elif value is not None:
            status = 'warning'
            message = 'P0C-13 = %s：非预期值（手册定义 0/1），请核实；工具不会自动修改。' % value
        else:
            status = 'unknown'
            message = 'P0C-13 未知：' + ('读取失败：'+self._eeprom_error if self._eeprom_error else '等待读取或观测已过期，请等待重新读取。')
        return dict(value=value, status=status, message=message, observed_age_s=age)

    async def read_input_config(self, refresh=False):
        # Static input mapping follows actual reads from connection/preflight or
        # explicit refresh. A newer write ACK invalidates the affected read;
        # never substitute an ACK for an observed configuration value.
        monitor = self.transport.registers
        addresses = range(0x0306, 0x030E)
        def valid(address):
            read = monitor.read_words.get(address)
            write = monitor.write_words.get(address)
            return (read is not None and read['epoch'] == self.transport.epoch
                    and not (write and write['epoch'] == self.transport.epoch
                             and write['serial'] > read['serial']))
        if refresh or not all(valid(a) for a in addresses):
            await self._read_words(0x0306, 8)
        values = [monitor.read_words[a]['value'] for a in addresses]
        self.wire._limit_switch_config = tuple(values[2:6])
        self._limit_config_epoch = self.transport.epoch
        return values

    async def sample(self):
        eeprom = await self.read_eeprom_setting()
        input_config = await self.read_input_config()
        value = asdict(await self.wire.read_status())
        # The frozen baseline exposes an unsigned word as percent. Preserve
        # the wire evidence; P0B-02 percent scaling is not established.
        value['load_raw'] = value['load_percent']
        value['load_signed'] = signed_word(value['load_raw'])
        value['load_percent'] = None
        value['load_scale_verified'] = False
        self._limit_config_epoch = self.transport.epoch
        value['eeprom_write'] = eeprom
        value['alarm_raw'] = value['alarm_code']
        value['alarm'] = describe(value['alarm_raw'])
        value['alarm_code'] = value['alarm']['code']
        value['alarm_text'] = value['alarm']['text']
        value['di3_function'],value['di3_logic']=input_config[:2]
        value['di6_function'],value['di6_logic']=input_config[6:8]
        # DI6 = FunIN.34 紧急停机（硬件急停按钮）
        value['estop_active'] = bool(
            value['di6_function'] == 34
            and value['di6_logic'] in (0, 1)
            and di_input_active(value['di_monitor'], 5, value['di6_logic']))
        value['home_attained'] = bool(value['status_word'] & 8)
        value['upper_limit'] = value['di4_function'] == 14 and di_input_active(value['di_monitor'], 3, value['di4_logic'])
        value['lower_limit'] = value['di5_function'] == 15 and di_input_active(value['di_monitor'], 4, value['di5_logic'])
        await self.read_force_inputs(value['di_monitor'])
        return value

    async def read_parameters(self):
        result={}
        for key,address in [('soft_limit_enable',0x0A28),('home_method',0x1023)]:
            result[key]=(await self.wire.read_registers(address,1))[0]
        for key,address in [('a_soft_upper',0x0A29),('a_soft_lower',0x0A2B),
                            ('p10_soft_lower',0x1012),('p10_soft_upper',0x1014),
                            ('home_offset',0x1010),('max_velocity',0x1017),
                            ('pp_speed',0x1019),('acceleration',0x101B),('deceleration',0x101D),
                            ('emergency_deceleration',0x101F),('home_speed',0x1024),
                            ('home_creep_speed',0x1026),('home_acceleration',0x1028),('pv_speed',0x102A)]:
            result[key]=registers_to_int32_le_word(await self.wire.read_registers(address,2))
        result.update(observed_at=time.time(),connection_epoch=self.transport.epoch,
                      soft_limit_verification='待实机验证：P0A/P10关联、PV/JOG适用性、HOME例外及停止行为未确认；工具只读，不自动写入。')
        self.parameters=result
        await self.read_unit_parameters()
        return result

    async def read_home_parameters(self):
        """Read this HOME's inputs once; preserve unrelated cached fields."""
        result={}
        for key,address in (('home_offset',0x1010),('max_velocity',0x1017)):
            result[key]=registers_to_int32_le_word(await self._read_words(address,2))
        words=await self._read_words(0x1023,7)
        result['home_method']=words[0]
        for index,key in enumerate(('home_speed','home_creep_speed','home_acceleration')):
            result[key]=registers_to_int32_le_word(words[1+index*2:3+index*2])
        self.parameters.update(result)
        return result

    async def preflight(self):
        await self.read_input_config(refresh=True)
        result = {}
        for key, address in [('bus_mode',0x0200), ('word_order',0x0C1A), ('enable_function',0x0306), ('enable_logic',0x0307)]:
            result[key] = (await self.wire.read_registers(address,1))[0]
        result.update(await self.sample())
        result['parameters']=await self.read_parameters()
        result['unit_verification']=self.unit_status()
        result['reference_changed']=await self.establish_parameter_baseline()
        failures = []
        if result['eeprom_write'] != 0:
            failures.append('P0C-13 必须为 0；工具不会自动修改 EEPROM 设置')
        if result['word_order'] != self.config.low_word_setting:
            failures.append('P0C-26 与已核实的低字优先设置不一致')
        if result['unit_verification']['consistent'] is not True:
            failures.append(result['unit_verification']['reason'] or '单位换算依据未知')
        # Basic JOG does not derive S-ON from DI3 polarity.
        if result['di4_function'] != 14 or result['di5_function'] != 15 or result['di4_logic'] not in (0,1) or result['di5_logic'] not in (0,1):
            failures.append('DI4/DI5 限位配置不符合当前驱动适配条件')
        direction='down' if result['upper_limit'] else 'up'
        reason=jog_blocked(result,direction)
        if reason:
            failures.append(reason)
        if result['parameters']['max_velocity'] <= 0:
            failures.append('驱动器最大速度限制非正值，请人工核实')
        result['failures'] = failures
        return result

    async def jog_command(self, value, checkpoint):
        request=build_write_single_register(self.config.slave_id,0x0D0B,value)
        try:
            response=await self.transport.transaction(request,8,before_send=checkpoint)
            parse_write_single_register(response,self.config.slave_id,0x0D0B,value)
        except Exception:
            self.jog_enable_epoch=None
            raise
        self.jog_enable_epoch=self.transport.epoch if value in (1,17,33) else None

    def trace_jog_command_read(self, value):
        self.transport.trace.add('jog_command_read',value=value,send_enable=value!=1,
                                 completion_confirmed=False)

    async def prepare_jog(self, checkpoint):
        # Only retire an S-ON request actually owned by this HOME flow.
        # P03-07=1 alone is not evidence that ordinary JOG owns that setting.
        if self.home_enable_owned:
            await self.release_home_enable(checkpoint, cancel=True)
        self.jog_context = True
        self.jog_running = False
        checkpoint()
        # JOG uses the physical DI path. Read only the selection register,
        # not a complete status snapshot, and retire a previous manual force.
        selection = (await self._read_words(0x0D11, 1))[0]
        checkpoint()
        if selection != 0:
            await self._write_register(0x0D11, 0)
            checkpoint()

    async def jog_speed(self, speed):
        rpm = self.config.units.jog_rpm(self.config.cm(speed))
        await self.wire.write_register(0x4604, rpm)
        self.expected_words[0x4604]=rpm
        return rpm

    async def start_jog(self, speed, direction, checkpoint):
        # Long, field-verified cleanup remains outside the short reservation.
        if self.home_enable_owned:
            await self.release_home_enable(checkpoint, cancel=True)
        async with self.transport.lock.burst():
            await self._start_jog_burst(speed, direction, checkpoint)

    async def _start_jog_burst(self, speed, direction, checkpoint):
        # Manual JOG delegates physical limits and alarms to the drive. Only
        # the owned command transition is prepared; no preflight/status sweep.
        checkpoint()
        await self.prepare_jog(checkpoint)
        await self.jog_speed(speed)
        checkpoint()
        # Read the current command register on every new JOG intent. This
        # chooses whether to send 1; it does not confirm power-stage readiness.
        current=(await self._read_words(0x0D0B,1))[0]
        checkpoint()
        self.trace_jog_command_read(current)
        if current != 1:
            await self.jog_command(1, checkpoint)
        else:
            self.jog_enable_epoch=self.transport.epoch
        checkpoint()
        # Mark before transmission: an ACK loss still requires JOG stop.
        self.jog_running = True
        await self.jog_command(17 if direction == 'up' else 33, checkpoint)
        checkpoint()
        self.jog_last_sent = time.monotonic()

    async def renew_jog(self, direction, checkpoint):
        if time.monotonic()-self.jog_last_sent < 1.0:
            return
        checkpoint()
        await self.jog_command(17 if direction == 'up' else 33, checkpoint)
        checkpoint()
        self.jog_last_sent = time.monotonic()

    async def sample_startup(self):
        # Publish real startup reads before START; no fabricated freshness or
        # duplicate bus acquisition when ordinary polling is intentionally paused.
        started=time.monotonic()
        sample=await self.sample()
        observer=getattr(self,'startup_observer',None)
        if observer is not None:
            await observer(sample,started)
        return sample

    async def start(self, mode, speed, target, direction, checkpoint):
        if mode == 'pv':
            return await self.start_jog(speed, direction, checkpoint)
        if mode != 'pp':
            raise LabError('不支持的运动模式')
        return await self.start_pp(speed, target, direction, checkpoint)

    async def start_pp(self, speed, target, direction, checkpoint):
        async def step(operation, *args):
            checkpoint()
            value = await operation(*args)
            checkpoint()
            return value

        await step(self.require_units)
        await step(self.read_input_config, True)
        first = await step(self.sample_startup)
        second = dict(first, **(await step(self.read_stop_feedback)))
        if abs(first['speed_rpm']) > 1 or abs(second['speed_rpm']) > 1 or abs(first['position_feedback']-second['position_feedback']) > 20:
            raise LabError('当前尚未静止，请先停止再定位')
        cleaned = False
        if self.bus_enable_owned or second['di3_logic']==1:
            cleaned = await step(self.release_bus_enable, checkpoint, True)
            if cleaned is False:
                raise LabError('上一总线运动使能尚未收尾；先处理使能状态再定位')
        # Retire only this driver's known JOG channel after stationary feedback.
        # It is not the PP enable mechanism and is not sent for an idle bus path.
        if self.jog_context:
            await step(self.jog_command, 65, checkpoint)
            self.jog_running = False
        self.jog_context = False
        sample = await step(self.sample_startup) if cleaned else second
        self.require_pp_inputs(sample, direction)
        if speed <= 0:
            raise LabError('PP速度必须大于0')
        maximum = await step(self.prepare_pp_parameters, checkpoint)
        if maximum <= 0 or speed > maximum:
            raise LabError('PP速度超过驱动器最大速度限制')
        # Cancel stale starts before changing the physical S-ON polarity.
        await step(self.wire.write_register, 0x0D08, 256)
        await step(self.wire.write_register, 0x0D08, 0)
        await step(self._write_register, 0x0307, 0)
        await step(self._ensure_bus_mode)
        await step(self._write_register, 0x1003, 1)
        await step(self.speed, 'pp', speed)
        for address,key,setting in ((0x101B,'acceleration','pp_acceleration_cm_s2'),
                                    (0x101D,'deceleration','pp_deceleration_cm_s2'),
                                    (0x101F,'emergency_deceleration','pp_emergency_deceleration_cm_s2')):
            desired=getattr(self.config,setting)
            if desired is not None:
                value=self.config.acceleration_pr(desired)
                await step(self._write_int32,address,value)
                self.parameters[key]=value
        await step(self._write_int32, 0x100E, target)
        # A lost enable ACK still leaves a bus S-ON request to clean up.
        self.bus_enable_owned = True
        await step(self._write_register, 0x0307, 1)
        sample = await step(self.sample_startup)
        self.require_pp_inputs(sample, direction)
        if sample['di3_logic'] != 1:
            raise LabError('PP使能给定已改变')
        await step(self.check_active_parameters, 'pp', checkpoint)
        # No polling, confirmation delay or automatic retransmission of START.
        await step(self.wire.write_register, 0x0D08, 3)

    async def prepare_pp_parameters(self, checkpoint):
        # These parameters define the established position reference. Changes
        # are detected before a new target is issued, not silently adopted.
        for address,count in ((0x0202,1),(0x1016,1),(0x1010,2)):
            checkpoint()
            await self._check_block(address,count)
            checkpoint()
        # Establish this request's runtime baseline from current device values.
        # Historical speed/ramps may have reset while disconnected. Configured
        # values are written and actually read back below before START; unset
        # ramps and the maximum velocity retain their freshly observed values.
        values=await self._read_words(0x1017,10)
        checkpoint()
        self.expected_words.update({0x1017+i:value for i,value in enumerate(values)})
        for index,key in enumerate(('max_velocity','pp_speed','acceleration','deceleration','emergency_deceleration')):
            self.parameters[key]=registers_to_int32_le_word(values[index*2:index*2+2])
        return self.parameters['max_velocity']

    def require_pp_inputs(self, sample, direction):
        reason = blocked(sample, direction)
        if reason:
            raise LabError(reason)
        if self.force_status()['selection'] != 0:
            raise LabError('P0D-17 必须为0，PP保留物理限位')
        if sample['di3_function'] != 1 or not (sample['di_monitor'] & 4):
            raise LabError('PP要求DI3功能1且当前物理电平为高')
        if sample['eeprom_write'] != 0:
            raise LabError('P0C-13 非0，拒绝写入运动参数')

    async def home(self, checkpoint, triggered):
        self.cancel_home_exit()
        self.jog_context = False
        async def step(operation,*args):
            checkpoint()
            result=await operation(*args)
            checkpoint()
            return result
        await step(self.require_units)
        await step(self.read_input_config, True)
        sample=await step(self.sample_startup)
        reason=home_blocked(sample)
        if reason:
            raise LabError(reason)
        if self.force_status()['selection'] != 0:
            raise LabError('P0D-17 必须为0，HOME保留物理限位')
        if sample['di3_function']!=1 or not (sample['di_monitor'] & 4):
            raise LabError('HOME要求DI3功能1且当前物理电平为高；不自动替换接线或功能')
        if sample['eeprom_write']!=0:
            raise LabError('P0C-13 非0，拒绝写入回零参数')
        again=await step(self.read_stop_feedback)
        if abs(sample['speed_rpm'])>1 or abs(again['speed_rpm'])>1 or abs(sample['position_feedback']-again['position_feedback'])>20:
            raise LabError('当前尚未静止，请先停止再回零')
        params=self.config.home_parameters(await step(self.read_home_parameters))
        if params['home_offset']!=self.config.home_reference_pulse or any(params[k]<=0 for k in ('home_speed','home_creep_speed','home_acceleration')):
            raise LabError('HOME原点偏移、速度或加速度配置无效')
        if max(params['home_speed'],params['home_creep_speed'])>params['max_velocity']:
            raise LabError('HOME速度超过驱动最大速度限制')
        # Retire any old start before changing the physical S-ON polarity.
        await step(self.wire.write_register,0x0D08,256)
        await step(self.wire.write_register,0x0D08,0)
        await step(self._write_register,0x0307,0)
        await step(self._ensure_bus_mode)
        await step(self._write_register,0x1003,6)
        await step(self._write_register,0x1023,17)
        for key,address in (('home_speed',0x1024),('home_creep_speed',0x1026),('home_acceleration',0x1028)):
            # Preserve unset parameters; search speed retains its existing rewrite.
            if key=='home_speed' or getattr(self.config,key) is not None:
                await step(self._write_int32,address,params[key])
                self.parameters[key]=params[key]
        # Snapshot only this HOME's active parameters, not stale historical values.
        words=await step(self._read_words,0x1023,7)
        self.expected_words.update({0x1023+i:v for i,v in enumerate(words)})
        self.home_enable_owned=True  # ACK loss also requires S-ON cleanup.
        await step(self._write_register,0x0307,1)
        sample=await step(self.sample_startup)
        reason=home_blocked(sample)
        if reason or self.force_status()['selection']!=0 or sample['di3_function']!=1 or sample['di3_logic']!=1 or not (sample['di_monitor']&4):
            raise LabError(reason or 'HOME使能给定或物理DI配置改变')
        self.home_start_sample=sample
        triggered()
        await step(self.wire.write_register,0x0D08,128)
        return params

    async def wait_home_di3(self, expected, checkpoint):
        deadline=time.monotonic()+self.config.di_wait_timeout_s
        observed=None
        self.transport.trace.add('home_di3_wait',expected=expected,completion_confirmed=False)
        while True:
            checkpoint()
            remaining=deadline-time.monotonic()
            if remaining<=0:
                self.transport.trace.add('home_di3_timeout',expected=expected,observed=observed,
                                         completion_confirmed=False)
                raise LabError('总线运动收尾等待DI3=%s超时（最近%s），停止状态待确认；输入变化不代表实际失能完成'%(expected,observed))
            try:
                words=await asyncio.wait_for(self._read_words(0x0B03,1),remaining)
            except asyncio.TimeoutError as exc:
                self.transport.trace.add('home_di3_timeout',expected=expected,observed=observed,
                                         completion_confirmed=False)
                raise LabError('总线运动收尾读取DI3超时，停止状态待确认') from exc
            checkpoint()
            observed=(words[0]>>2)&1
            if observed==expected:
                self.transport.trace.add('home_di3_observed',expected=expected,observed=observed,
                                         completion_confirmed=False)
                return
            # Polling cadence only: no unconditional settling delay or inferred
            # power-stage completion. Every successful transition needs a fresh read.
            await asyncio.sleep(min(self.config.di_poll_interval_s,max(0,deadline-time.monotonic())))

    async def hold_home_di3(self, given, checkpoint, allow_fault_clear=False):
        self.disable_hold_active=True
        try:
            return await self.hold_home_di3_inner(given, checkpoint, allow_fault_clear=allow_fault_clear)
        finally:
            self.disable_hold_active=False

    async def hold_home_di3_inner(self, given, checkpoint, allow_fault_clear=False):
        duration=self.config.home_enable_hold_s if given==507 else self.config.home_disable_hold_s
        if duration<=0:
            return
        deadline=time.monotonic()+duration
        def check_deadline():
            if time.monotonic() >= deadline:
                raise HoldElapsed()
        last_position=None
        reported=False
        self.transport.trace.add('home_di3_hold',given=given,seconds=duration,completion_confirmed=False)
        self.bus_hold_notice = ''
        try:
            while True:
                checkpoint()
                check_deadline()
                if not allow_fault_clear:
                    alarm=(await self._read_words(0x0B22,1))[0]
                    checkpoint()
                    if describe(alarm)['code']==0x601:
                        raise HomeFaultDeferred('601保留，需先人工处理使能状态再故障复位')
                check_deadline()
                words=await self.read_force_inputs()
                checkpoint()
                expected=0 if given==507 else 1
                if words!=[1,given] or self.force_observed['di3']!=expected:
                    raise LabError('总线运动收尾保持期间强制DI或DI3变化，停止状态待确认')
                check_deadline()
                rpm=signed_word((await self._read_words(0x0B00,1))[0])
                checkpoint()
                check_deadline()
                position=registers_to_int32_le_word(await self._read_words(0x0B07,2))
                checkpoint()
                if abs(rpm)>1 or (last_position is not None and abs(position-last_position)>20):
                    self.bus_hold_notice = ('失能切换保持期间观察到运动反馈；继续配置保持时间，'
                                            '退出强制DI后核验静止')
                    if not reported:
                        self.transport.trace.add('bus_hold_motion_observed', given=given,
                            speed_rpm=rpm, position_feedback=position,
                            position_delta=None if last_position is None else position-last_position,
                            intervention=False)
                        reported=True
                last_position=position
                if time.monotonic()>=deadline:
                    self.transport.trace.add('home_di3_hold_elapsed',given=given,completion_confirmed=False)
                    return
                await asyncio.sleep(min(.05,deadline-time.monotonic()))
        except HoldElapsed:
            self.transport.trace.add('home_di3_hold_elapsed',given=given,completion_confirmed=False)
        finally:
            self.bus_hold_notice = ''

    async def read_stop_feedback(self, deadline=None):
        def check_deadline():
            if deadline is not None and time.monotonic() >= deadline:
                raise HoldElapsed()
        check_deadline()
        rpm=signed_word((await self._read_words(0x0B00,1))[0])
        check_deadline()
        position=registers_to_int32_le_word(await self._read_words(0x0B07,2))
        check_deadline()
        alarm=(await self._read_words(0x0B22,1))[0]
        return dict(speed_rpm=rpm,position_feedback=position,alarm_code=describe(alarm)['code'],alarm_raw=alarm)

    async def stop_feedback_window(self, checkpoint, stationary_samples=None):
        if stationary_samples is not None:
            samples,at=stationary_samples
            age=time.monotonic()-at
            if len(samples)>=self.config.stop_sample_count and 0<=age<=max(self.config.control_latency_s,self.config.poll_s*3):
                checkpoint()
                return samples
        self.shared_reads.feedback_users += 1
        token = fresh_feedback.set(True)
        key=self.shared_reads.barrier()
        try:
            samples=[]
            for index in range(self.config.stop_sample_count):
                if index:
                    await asyncio.sleep(self.config.stop_sample_interval_s)
                    checkpoint()
                samples.append(await self.read_stop_feedback())
                checkpoint()
                if self.shared_reads.barrier()!=key:
                    raise StopNotSettled('采样期间连接或写入状态变化，重新确认位置稳定')
            return tuple(samples)
        finally:
            fresh_feedback.reset(token)
            self.shared_reads.feedback_users -= 1

    @property
    def home_exit_in_progress(self):
        return self.home_exit_stage not in (None,'done')

    @property
    def home_exit_complete(self):
        return self.home_exit_stage=='done'

    def cancel_home_exit(self):
        # Explicit manual takeover cancels bookkeeping, never sends an old tail.
        self.home_exit_stage=None
        self._home_exit_edge_attempted=False

    async def _wait_home_exit_di(self,given,checkpoint):
        deadline=time.monotonic()+self.config.di_wait_timeout_s
        while True:
            checkpoint()
            remaining=deadline-time.monotonic()
            if remaining<=0:
                raise LabError('HOME退出等待DI给定变化超时')
            di=(await asyncio.wait_for(self._read_words(0x0B03,1),remaining))[0]
            checkpoint()
            expected_di3=0 if given==475 else 1
            if (di>>2)&1==expected_di3 and (given!=475 or not di&32):
                self.transport.trace.add('home_exit_di_observed',given=given,di=di,
                                         completion_confirmed=False)
                return
            await asyncio.sleep(min(self.config.di_poll_interval_s,max(0,deadline-time.monotonic())))

    async def _hold_home_exit_given(self,given,checkpoint):
        self.disable_hold_active=True
        try:
            return await self._hold_home_exit_given_inner(given, checkpoint)
        finally:
            self.disable_hold_active=False

    async def _hold_home_exit_given_inner(self,given,checkpoint):
        duration=self.config.home_enable_hold_s if given==475 else self.config.home_disable_hold_s
        deadline=time.monotonic()+duration
        self.transport.trace.add('home_exit_hold',given=given,seconds=duration,
                                 completion_confirmed=False)
        while time.monotonic() < deadline:
            checkpoint()
            words=await self.read_force_inputs()
            checkpoint()
            expected=0 if given==475 else 1
            di=self.force_observed['di_monitor']
            if words!=[1,given] or (di>>2)&1!=expected or (given==475 and di&32):
                raise LabError('HOME退出保持期间DI给定或输入变化')
            if time.monotonic() >= deadline:
                return
            try:
                feedback=await self.read_stop_feedback(deadline=deadline)
            except HoldElapsed:
                return
            checkpoint()
            self.transport.trace.add('home_exit_feedback',given=given,**feedback)
            # Movement is evidence, not a reason to strand the enable edge.
            if time.monotonic()>=deadline:
                return
            await asyncio.sleep(min(.05,deadline-time.monotonic()))

    async def _withdraw_home_exit(self,checkpoint):
        errors=[]
        for address,value in ((0x0D12,511),(0x0D11,0)):
            checkpoint()
            try:
                await self._write_register(address,value)
                checkpoint()
            except Exception as exc:
                checkpoint()  # Manual takeover must not execute stale writes.
                errors.append(exc)
        if errors:
            raise errors[0]
        self.home_exit_stage='pv_zero'
        self.transport.trace.add('home_exit_withdrawn',retry_from='pv_zero',
                                 force_selection=0,completion_confirmed=False)

    async def terminate_home(self, checkpoint=lambda:None, emergency=True):
        """Exit HOME after controller stop/cancel; no stationary prerequisite.

        The mode readback is command state, not proof of power-stage disable.
        Retries after an attempted enable edge withdraw it without replaying it.
        """
        checkpoint()
        if self.home_exit_complete:
            return True
        if self.home_exit_stage is None:
            self.home_exit_stage='prepare'
        try:
            if self.home_exit_stage=='withdraw':
                await self._withdraw_home_exit(checkpoint)
            if self.home_exit_stage=='prepare':
                await self._write_register(0x0307,0)
                checkpoint()
                self.home_exit_stage='force'
            if self.home_exit_stage=='force':
                # A lost response can still leave force DI active.
                self._home_exit_edge_attempted=True
                await self._write_register(0x0D11,1)
                checkpoint()
                self.home_exit_stage='enable_edge'
            if self.home_exit_stage=='enable_edge':
                await self._write_register(0x0D12,475)
                checkpoint()
                self.home_exit_stage='enable_hold'
            if self.home_exit_stage=='enable_hold':
                await self._wait_home_exit_di(475,checkpoint)
                await self._hold_home_exit_given(475,checkpoint)
                checkpoint()
                self.home_exit_stage='disable'
            if self.home_exit_stage=='disable':
                await self._write_register(0x0D12,511)
                checkpoint()
                self.home_exit_stage='disable_hold'
            if self.home_exit_stage=='disable_hold':
                await self._wait_home_exit_di(511,checkpoint)
                await self._hold_home_exit_given(511,checkpoint)
                checkpoint()
                self.home_exit_stage='pv_zero'
            if self.home_exit_stage=='pv_zero':
                await self._write_int32(0x102A,0)
                checkpoint()
                self.home_exit_stage='pv_mode'
            if self.home_exit_stage=='pv_mode':
                await self._write_register(0x1003,3)
                checkpoint()
                self.home_exit_stage='exit'
            if self.home_exit_stage=='exit':
                await self._write_register(0x0D11,0)
                checkpoint()
                self.jog_enable_epoch=None
                self.jog_running=False
                self.jog_context=False
                self.home_enable_owned=False
                self.home_exit_stage='done'
                self.transport.trace.add('home_exit_complete',mode_readback=3,emergency=emergency,
                                         completion_confirmed=False)
                return True
        except (Exception, asyncio.CancelledError):
            checkpoint()
            if self._home_exit_edge_attempted:
                self.home_exit_stage='withdraw'
                try:
                    await self._withdraw_home_exit(checkpoint)
                except Exception:
                    checkpoint()
            raise

    async def release_home_enable(self, checkpoint=lambda:None, cancel=False, force=False):
        """Compatibility entry point for existing HOME/JOG callers."""
        return await self.release_bus_enable(checkpoint, cancel, force)

    async def release_bus_enable(self, checkpoint=lambda:None, cancel=False, force=False, stationary_samples=None, completion_confirmed=False):
        checkpoint()
        if self._bus_cleanup_tail is not None:
            if self._bus_cleanup_tail[0]==self.transport.epoch:
                return await self._finish_bus_disable(checkpoint, force)
            self._bus_cleanup_tail=None
        self.transport.trace.add('bus_disable_prepare')
        words=await self._read_words(0x0306,2)
        checkpoint()
        if not force and not self.home_enable_owned and words[1]!=1:
            return
        if words[0]!=1:
            raise LabError('DI3功能已改变，不能自动撤销总线使能给定')
        # A matching P03-07 readback does not release the field-observed S-ON latch.
        # Only run the experimentally verified transition after stationary feedback.
        self.home_enable_owned=True
        if cancel:
            await self.clear_motion_commands(checkpoint)
        if not completion_confirmed:
            samples=await self.stop_feedback_window(checkpoint, stationary_samples)
            if not position_stable(samples,self.config):
                raise StopNotSettled('总线运动失能收尾等待静止，尚未切换强制DI')
            if not force and any(sample['alarm_code']==0x601 for sample in samples):
                return False
        try:
            for address,value in [(0x0D08,0),(0x0307,0),(0x0D11,1),
                                  (0x0D12,507),(0x0D12,511)]:
                checkpoint()
                # Preserve a 601 arriving after the initial stationary samples too.
                if not force:
                    alarm=(await self._read_words(0x0B22,1))[0]
                    checkpoint()
                    if describe(alarm)['code']==0x601:
                        await self.resume_bus_disable_abort(checkpoint)
                        return False
                # Each transition must be read from the drive before the next write.
                # This confirms the register value, not power-stage completion.
                if address==0x0D11:
                    # Record before sending: a lost ACK may still mean force DI is active.
                    self._bus_cleanup_tail=(self.transport.epoch,'abort_disable')
                async with self.transport.lock.burst():
                    await self._write_register(address,value)
                checkpoint()
                if address==0x0D12 and value==511:
                    self._bus_cleanup_tail=(self.transport.epoch,'hold')
                    return await self._finish_bus_disable(checkpoint, force)
                if address==0x0D12:
                    await self.wait_home_di3(0 if value==507 else 1,checkpoint)
                    try:
                        await self.hold_home_di3(value,checkpoint,allow_fault_clear=force)
                    except HomeFaultDeferred:
                        self.transport.trace.add('bus_cleanup_alarm',code=0x601,automatic_reset=False)
                        await self.resume_bus_disable_abort(checkpoint)
                        return False
                    checkpoint()

        except Exception:
            checkpoint()  # A superseding manual intent owns subsequent writes.
            await self.resume_bus_disable_abort(checkpoint)
            raise

    async def resume_bus_disable_abort(self, checkpoint=lambda:None):
        tail=self._bus_cleanup_tail
        if tail is None or tail[0]!=self.transport.epoch:
            return
        if tail[1]=='abort_disable':
            checkpoint()
            await self._write_register(0x0D12,511)
            checkpoint()
            self._bus_cleanup_tail=(self.transport.epoch,'abort_exit')
        if self._bus_cleanup_tail[1]=='abort_exit':
            checkpoint()
            await self._write_register(0x0D11,0)
            checkpoint()
            self._bus_cleanup_tail=(self.transport.epoch,'stationary')
            self.transport.trace.add('bus_disable_withdrawn',completion_confirmed=False)

    async def _finish_bus_disable(self, checkpoint, force=False):
        # Once 511 was acknowledged and read back, retries must never recreate
        # the preceding 507 enable edge merely because the load is settling.
        checkpoint()
        deferred=False
        unsettled=None
        exit_readback=False
        await self.resume_bus_disable_abort(checkpoint)
        if self._bus_cleanup_tail[1]=='hold':
            try:
                await self.wait_home_di3(1,checkpoint)
                await self.hold_home_di3(511,checkpoint,allow_fault_clear=force)
            except StopNotSettled as exc:
                unsettled=exc
            except HomeFaultDeferred:
                deferred=True
            except Exception:
                checkpoint()
                self._bus_cleanup_tail=(self.transport.epoch,'abort_exit')
                await self.resume_bus_disable_abort(checkpoint)
                raise
            checkpoint()
            self._bus_cleanup_tail=(self.transport.epoch,'exit')
        if self._bus_cleanup_tail[1]=='exit':
            await self._write_register(0x0D11,0)
            checkpoint()
            exit_readback=self._exit_readback == self.shared_reads.barrier()
            self._bus_cleanup_tail=(self.transport.epoch,'stationary')
        if unsettled is not None:
            raise unsettled
        if not exit_readback:
            words=await self.read_force_inputs()
            checkpoint()
            if words!=[0,511]:
                raise LabError('总线运动失能收尾读回不一致，停止状态待确认')
        # Record one fresh final observation; micro-displacement and RPM tail
        # do not restart standstill confirmation after the verified transition.
        feedback=await self.read_stop_feedback()
        checkpoint()
        self.transport.trace.add('bus_disable_final_feedback',**feedback)
        if deferred or (not force and feedback['alarm_code']==0x601):
            return False
        self.jog_enable_epoch=None
        self.home_enable_owned=False
        self.home_cleanup_serial+=1
        self.transport.trace.add('bus_disable_complete')
        return True

    async def set_force_servo_given(self, enabled, checkpoint):
        self._bus_cleanup_tail=None
        # Independent buttons: never rely on an existing force-selection value.
        sequence=[(0x0D11,1),(0x0D12,507 if enabled else 511)]
        if not enabled:
            sequence.append((0x0D11,0))
        for address,value in sequence:
            checkpoint()
            await self.write_force_input(address,value)
            checkpoint()
        self.jog_enable_epoch=None
        self.jog_running=False

    async def stop(self, emergency=False, checkpoint=lambda:None, global_stop=False):
        errors=[]
        # Global buttons always send the documented bus stop, even after JOG.
        if emergency or global_stop or not self.jog_context:
            value=512 if emergency else 256
            request=build_write_single_register(self.config.slave_id,0x0D08,value)
            try:
                response=await self.transport.transaction(request,8,before_send=checkpoint)
                parse_write_single_register(response,self.config.slave_id,0x0D08,value)
            except Exception as exc:
                errors.append(exc)
        if self.jog_context:
            checkpoint()
            # Emergency handling retires the local JOG task without creating
            # another JOG enable request that could interfere with external buttons.
            # Dedicated release withdraws JOG enable with 65. Global stop keeps
            # its established sequence; the next JOG re-reads enable normally.
            if not emergency:
                keep_enabled=global_stop and (self.jog_running or self.jog_enable_epoch==self.transport.epoch)
                try:
                    await self.jog_command(1 if keep_enabled else 65, checkpoint)
                except Exception as exc:
                    errors.append(exc)
            self.jog_running=False
        if errors:
            raise errors[0]


    async def disable(self, checkpoint=lambda:None):
        await self.release_home_enable(checkpoint,cancel=True)
        checkpoint()
        await self.jog_command(65, checkpoint)
        self.jog_running=False

    async def cancel_pp_target(self, checkpoint=lambda:None):
        """Retire the absolute PP target using current feedback after bus stop.

        This is the field-tested DI6 sequence, not evidence that HOME mode was exited.
        """
        words = await self._read_words(0x0B07, 2)      # 当前位置反馈（双字）
        checkpoint()
        current = registers_to_int32_le_word(words)
        await self._write_int32(0x100E, current)
        checkpoint()
        self.transport.trace.add('pp_target_cancelled', position=current)

    async def clear_motion_commands(self, checkpoint=lambda:None, *, stop_sent=False):
        """Send the field-tested bus stop/clear sequence without a JOG enable request.

        The caller separately verifies physical standstill. External continuously
        supplied JOG requests remain the responsibility of their source.
        """
        checkpoint()
        if not stop_sent:
            await self.wire.write_register(0x0D08, 256)
            checkpoint()
        await self.wire.write_register(0x0D08, 0)
        checkpoint()
        self.jog_running=False
        self.jog_context=False
        self.jog_enable_epoch=None

    async def speed(self, mode, speed):
        if mode == 'pv':
            return await self.jog_speed(speed)
        if await self.read_eeprom_setting()!=0:
            raise LabError('P0C-13 非0，拒绝写入速度参数')
        address=0x1019 if mode=='pp' else 0x102A
        await self._write_int32(address,speed)
        actual=registers_to_int32_le_word(await self._read_words(address,2))
        if actual!=speed:
            raise LabError('速度寄存器读回不一致')
