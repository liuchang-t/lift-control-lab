import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from lab.model import Config
from lab.service import Service


class StopCommandOrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',state_file=str(Path(self.tmp.name)/'state.json'),
                              home_enable_hold_s=0,home_disable_hold_s=0))
        self.c=self.s.controller
        self.c.mode='home'
        self.c.state='HOMING'
        self.c.armed=True
        self.c.driver.release_bus_enable=AsyncMock()
        self.c.driver.terminate_home=AsyncMock()

    async def asyncTearDown(self):
        self.c.mode=None;self.c.pending_stop=False
        await self.s.close()
        self.tmp.cleanup()

    def writes(self):
        frames=[bytes.fromhex(t['frame']) for t in self.s.trace.items if t['kind']=='tx']
        return [(int.from_bytes(f[2:4],'big'),int.from_bytes(f[4:6],'big'))
                for f in frames if f[1] in (6,16)]

    async def assert_before_feedback(self,kind,mode):
        self.c.mode=mode
        if kind=='physical':
            self.c._estop_trip()
            expected=[(0x0d08,512),(0x100e,2),(0x0d08,256),(0x0d08,0)]
        else:
            self.c._stop_intent(emergency=kind=='software',global_stop=True)
            expected=([(0x0d08,512)] if kind=='software' else [])+[(0x0d08,256),(0x0d08,0)]
        raw=500
        async def moving():
            nonlocal raw
            raw+=100
            self.assertEqual(self.writes(),expected)
            return dict(speed_rpm=100,position_feedback=raw,alarm_code=0)
        self.c._observe_stop_feedback=moving
        self.assertFalse(await self.c._confirm_stop())
        self.assertFalse(await self.c._confirm_stop())
        self.assertEqual(self.writes(),expected)
        self.assertTrue(self.c.pending_stop)
        self.assertIsNone(self.c.stop_confirmation)
        self.c.driver.release_bus_enable.assert_not_awaited()

    async def test_home_normal_stop_cancels_before_moving_feedback(self):
        await self.assert_before_feedback('normal','home')

    async def test_home_software_estop_cancels_before_moving_feedback(self):
        await self.assert_before_feedback('software','home')

    async def test_home_physical_estop_cancels_before_moving_feedback(self):
        await self.assert_before_feedback('physical','home')

    async def test_pp_normal_stop_cancels_before_moving_feedback(self):
        await self.assert_before_feedback('normal','pp')

    async def test_pp_software_estop_cancels_before_moving_feedback(self):
        await self.assert_before_feedback('software','pp')

    async def test_pp_physical_estop_cancels_before_moving_feedback(self):
        await self.assert_before_feedback('physical','pp')

    async def test_feedback_timeout_does_not_prevent_cancellation(self):
        self.c._stop_intent(emergency=True)
        self.c._observe_stop_feedback=AsyncMock(side_effect=TimeoutError('feedback unavailable'))
        with self.assertRaises(TimeoutError):await self.c._confirm_stop()
        self.assertEqual(self.writes(),[(0x0d08,512),(0x0d08,256),(0x0d08,0)])
        self.assertTrue(self.c.pending_stop)
        self.assertIsNone(self.c.stop_confirmation)

    async def test_clear_failure_remains_pending_and_retries_before_feedback(self):
        self.c._stop_intent(emergency=True)
        self.c._observe_stop_feedback=AsyncMock(side_effect=[dict(speed_rpm=100,position_feedback=p,alarm_code=0) for p in (500,600,700)])
        original=self.c.driver.wire.write_register
        async def fail(address,value):
            if (address,value)==(0x0d08,0):raise TimeoutError('clear failed')
            return await original(address,value)
        with patch.object(self.c.driver.wire,'write_register',side_effect=fail):
            with self.assertRaises(TimeoutError):await self.c._confirm_stop()
        self.c._observe_stop_feedback.assert_not_awaited()
        self.assertTrue(self.c.pending_stop)
        self.assertFalse(await self.c._confirm_stop())
        self.assertEqual(self.writes(),[(0x0d08,512),(0x0d08,256),(0x0d08,256),(0x0d08,0)])

    async def test_manual_takeover_cancels_old_clear_sequence(self):
        self.c._stop_intent(emergency=True)
        self.c._observe_stop_feedback=AsyncMock()
        original=self.c.driver.wire.write_register
        async def takeover(address,value):
            result=await original(address,value)
            if (address,value)==(0x0d08,256):self.c.take_manual_control()
            return result
        with patch.object(self.c.driver.wire,'write_register',side_effect=takeover):
            await self.c._confirm_stop()
        self.assertEqual(self.writes(),[(0x0d08,512),(0x0d08,256)])
        self.c._observe_stop_feedback.assert_not_awaited()

    async def test_direct_cancel_cleanup_sends_256_zero_before_feedback(self):
        from lab.driver import StopNotSettled
        # The preparation/disable helper has its own cancellation entry point.
        self.c.driver.release_bus_enable = self.c.driver.__class__.release_bus_enable.__get__(self.c.driver)
        self.c.driver.bus_enable_owned=True
        self.s.transport.regs[0x0307]=1
        raw=500
        async def moving():
            nonlocal raw
            raw+=100
            self.assertEqual(self.writes(),[(0x0d08,256),(0x0d08,0)])
            return dict(speed_rpm=100,position_feedback=raw,alarm_code=0)
        with patch.object(self.c.driver,'read_stop_feedback',side_effect=moving):
            with self.assertRaises(StopNotSettled):
                await self.c.driver.release_bus_enable(cancel=True)
        self.assertNotIn((0x0d12,507),self.writes())
