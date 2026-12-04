import asyncio
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

from lab.model import Config, LabError
from lab.service import Service


class EstopDi6Tests(unittest.IsolatedAsyncioTestCase):
    """DI6(FunIN.34) 硬件急停：锁存、清空运动指令、恢复后不得续走。"""

    async def asyncSetUp(self):
        self.state_file = str(Path(tempfile.gettempdir()) / ('estop_%s.json' % uuid.uuid4().hex))
        self.s = Service(Config(mode='sim', home_enable_hold_s=0, home_disable_hold_s=0,
                                state_file=self.state_file,
                                poll_s=.02, deadman_s=.15, stop_timeout_s=.12))
        self.c = self.s.controller
        self.s.connected = True
        self.s.connection_state = 'connected'
        self.sim = self.s.transport
        self.sim.inject('physical_cm', 5)
        self.sim.regs[0x030C] = 34      # P03-12 = 34 紧急停机
        self.sim.regs[0x030D] = 0       # P03-13 = 0 低电平有效
        self.sim.estop_low = False      # 常开按钮未按下
        await self.c.arm()

    async def asyncTearDown(self):
        await self.s.close()
        try:
            os.remove(self.state_file)
        except OSError:
            pass

    def writes(self):
        frames = [bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind'] == 'tx']
        return [(int.from_bytes(f[2:4], 'big'), int.from_bytes(f[4:6], 'big'))
                for f in frames if f[1] == 6]

    async def test_estop_clears_commands_and_blocks_resume(self):
        self.c.speeds['pv'] = self.c.config.units.rpm_to_cm_s(60)
        await self.c.command(dict(action='up', intent_id='h1'))
        self.assertEqual(self.sim.motion, 'up')

        # 拍下急停
        self.s.trace.clear()
        self.sim.estop_low = True
        await self.c.observe()
        self.assertTrue(self.c.estop_latched)
        self.assertTrue(self.c.estop_active)
        self.assertFalse(self.c.armed)
        await self.c._confirm_stop()
        self.assertIsNone(self.sim.motion)
        self.assertEqual(self.sim.regs[0x0D08], 0)   # 控制字清零
        # P0D-11 不再被写入：实测写 1/65 都会让驱动器挂起 JOG 使能请求，
        # 导致外部按钮被判 Er.121；急停只清总线控制字。
        self.assertNotIn(0x0D0B, [a for a, v in self.writes()])

        # 恢复急停开关：仍锁存、不允许动作
        self.sim.estop_low = False
        await self.c.observe()
        self.assertTrue(self.c.estop_latched)
        self.assertIsNone(self.sim.motion)
        with self.assertRaises(LabError):
            await self.c.command(dict(action='up', intent_id='h2'))
        with self.assertRaises(LabError):
            await self.c.arm()

        # 点击“复位设备”后仍需“检查 / 恢复”才允许动作
        await self.c.reset_estop()
        self.assertFalse(self.c.estop_latched)
        await self.c.arm()
        await self.c.command(dict(action='up', intent_id='h3'))
        self.assertEqual(self.sim.motion, 'up')

    async def test_estop_while_idle_latches(self):
        await self.c.observe()
        self.sim.estop_low = True
        await self.c.observe()
        self.assertTrue(self.c.estop_latched)
        self.assertFalse(self.c.armed)
        with self.assertRaises(LabError):
            await self.c.arm()

    async def test_release_resets_every_alarm_encoding_once(self):
        for code in (0, 0x900, 0xE900, 0x121, 0x6121, 0x620, 0x1234):
            with self.subTest(code=hex(code)):
                await self.c._watch_estop(True)
                self.s.trace.clear()
                original = self.c.driver._read_words
                async def alarm_read(address, count):
                    return [code] if address == 0x0B22 else await original(address, count)
                with patch.object(self.c.driver, '_read_words', side_effect=alarm_read):
                    await self.c._watch_estop(False)
                    await self.c._watch_estop(False)
                    await self.c._post_estop_recover()
                self.assertEqual([v for a,v in self.writes() if a==0x0D01], [1])
                self.assertEqual(self.c.estop_recovery['alarm_before'], code)
                self.assertEqual(self.c.estop_recovery['alarm_after'], code)
                self.assertTrue(self.c.estop_recovery['reset_attempted'])
                self.assertFalse(self.c.armed)
                self.assertIsNone(self.sim.motion)

    async def test_failed_stop_or_target_keeps_cleanup_pending(self):
        for method in ('stop', 'cancel_pp_target', 'clear_motion_commands'):
            with self.subTest(method=method):
                with patch.object(self.c.driver, method, new=AsyncMock(side_effect=TimeoutError('injected'))):
                    self.assertFalse(await self.c._send_estop_clear())
                self.assertTrue(self.c._estop_clear_pending)
                self.assertIn('injected', self.c._estop_cleanup_error)
                self.assertTrue(await self.c._send_estop_clear())
                self.assertFalse(self.c._estop_clear_pending)

    async def test_failed_cleanup_does_not_auto_reset_alarm(self):
        await self.c._watch_estop(True)
        self.s.trace.clear()
        with patch.object(self.c.driver, 'cancel_pp_target', new=AsyncMock(side_effect=TimeoutError('target'))):
            await self.c._watch_estop(False)
        self.assertEqual([v for a,v in self.writes() if a==0x0D01], [])
        self.assertTrue(self.c._estop_clear_pending)
        self.assertTrue(self.c.estop_latched)

    async def test_reset_ack_loss_is_not_retried_on_same_release(self):
        await self.c._watch_estop(True)
        original = self.c.driver.wire.write_register
        count = []
        async def lost_reset(address, value):
            if address == 0x0D01:
                count.append(value)
                raise TimeoutError('reset acknowledgement lost')
            return await original(address, value)
        with patch.object(self.c.driver.wire, 'write_register', side_effect=lost_reset):
            await self.c._watch_estop(False)
            self.assertEqual(self.c.estop_recovery['state'], 'failed')
            await self.c._post_estop_recover()
        self.assertEqual(count, [1])

    async def test_active_reset_keeps_latch_and_release_detection(self):
        await self.c._watch_estop(True)
        with self.assertRaisesRegex(LabError, '急停开关仍有效'):
            await self.c.reset_estop()
        self.assertTrue(self.c.estop_latched)
        self.s.trace.clear()
        await self.c._watch_estop(False)
        self.assertEqual([v for a,v in self.writes() if a==0x0D01], [1])

    async def test_parallel_release_does_not_duplicate_reset(self):
        await self.c._watch_estop(True)
        self.s.trace.clear()
        await asyncio.gather(self.c._watch_estop(False), self.c._watch_estop(False))
        self.assertEqual([v for a,v in self.writes() if a==0x0D01], [1])

    async def test_older_sample_cannot_create_false_release(self):
        stamp = self.c._estop_sample_at + 1
        await self.c._watch_estop(True, observed_at=stamp)
        self.s.trace.clear()
        await self.c._watch_estop(False, observed_at=stamp-.1)
        self.assertTrue(self.c.estop_active)
        self.assertEqual(self.writes(), [])

    async def test_estop_with_moving_feedback_is_not_stop_confirmed(self):
        self.c._stop_intent(emergency=True)
        sample = dict(self.c.sample, speed_rpm=100, position_feedback=1000)
        with patch.object(self.c, 'observe', new=AsyncMock(return_value=sample)):
            self.assertFalse(await self.c._confirm_stop())
        self.assertTrue(self.c.pending_stop)
        self.assertIsNone(self.c.stop_confirmation)
        self.assertNotEqual(self.c.state, 'IDLE')

    async def test_home_estop_keeps_field_sequence_without_claiming_mode_exit(self):
        await self.c.command(dict(action='home', confirm_homing=True))
        self.s.trace.clear()
        self.sim.estop_low=True
        await self.c.observe()
        await self.c._confirm_stop()
        self.assertEqual(self.c.home_status, 'cancelled')
        self.assertFalse(self.c.trusted)
        self.assertEqual(self.sim.regs[0x1003], 6)
        self.assertNotIn(0x1003, [a for a,v in self.writes()])
        self.assertIn((0x0D08,512),self.writes())
        self.assertIn((0x0D08,256),self.writes())
        self.assertIn((0x0D08,0),self.writes())

    async def test_manual_fault_reset_available_after_cleanup_failure(self):
        await self.c._watch_estop(True)
        with patch.object(self.c.driver, 'cancel_pp_target', new=AsyncMock(side_effect=TimeoutError('target'))):
            await self.c._send_estop_clear()
        self.s.trace.clear()
        await self.c.command(dict(action='reset_fault'))
        self.assertIn((0x0D01,1),self.writes())


    async def test_manual_takeover_cancels_old_background_cleanup(self):
        for direct_button in (False, True):
            with self.subTest(direct_button=direct_button):
                self.c._closed=False
                self.c.estop_latched=True
                self.c.estop_active=False
                self.c._estop_clear_pending=True
                self.c.estop_recovery.update(state='pending',error='old failure')
                if direct_button:
                    await self.c.command(dict(action='reset_fault'))
                else:
                    self.c.take_manual_control()
                self.assertFalse(self.c._estop_clear_pending)
                self.assertEqual(self.c.estop_recovery['state'], 'cancelled')
                self.s.trace.clear()
                async def one_poll():
                    self.c._closed=True
                    return self.c.sample
                clear=AsyncMock()
                recover=AsyncMock()
                with patch.object(self.c,'observe',side_effect=one_poll), \
                     patch.object(self.c,'_send_estop_clear',new=clear), \
                     patch.object(self.c,'_post_estop_recover',new=recover):
                    await self.c._poll_loop()
                clear.assert_not_awaited()
                recover.assert_not_awaited()
                self.assertEqual(self.writes(), [])
        self.c._closed=False

    async def test_explicit_latch_ack_reads_failed_reset_result_without_resending(self):
        await self.c._watch_estop(True)
        self.s.trace.clear()
        original=self.c.driver._read_words
        alarm_reads=0
        async def fail_readback(address,count):
            nonlocal alarm_reads
            if address==0x0B22:
                alarm_reads+=1
                if alarm_reads==1:
                    return [0x620]
                raise TimeoutError('reset readback unavailable')
            return await original(address,count)
        with patch.object(self.c.driver,'_read_words',side_effect=fail_readback):
            await self.c._watch_estop(False)
        self.assertEqual(self.c.estop_recovery['state'],'failed')
        self.assertTrue(self.c.estop_recovery['reset_attempted'])
        self.assertIsNone(self.c.estop_recovery['alarm_after'])
        self.assertEqual([v for a,v in self.writes() if a==0x0D01],[1])
        self.s.trace.clear()
        result=await self.c.reset_estop()
        recovery=result['details']['estop_recovery']
        self.assertEqual(recovery['state'],'complete')
        self.assertEqual(recovery['alarm_before'],0x620)
        self.assertEqual(recovery['alarm_after'],0)
        self.assertTrue(recovery['reset_attempted'])
        self.assertEqual([v for a,v in self.writes() if a==0x0D01],[])
        self.assertFalse(self.c.estop_latched)
        self.assertFalse(self.c.armed)
        self.assertIsNone(self.sim.motion)



if __name__ == '__main__':
    unittest.main()
