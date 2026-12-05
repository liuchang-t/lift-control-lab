import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from lab.model import Config, LabError
from lab.service import Service


class ManualJogPathTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim', state_file=str(Path(self.tmp.name)/'state.json'), home_enable_hold_s=0, home_disable_hold_s=0, deadman_s=.15))
        self.c=self.s.controller
        self.s.connected=True
        self.s.connection_state='connected'

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    async def jog(self, token='hold'):
        return await self.c.command(dict(action='up',intent_id=token))

    async def test_no_preflight_no_full_sample_even_with_alarm_and_limit(self):
        self.s.transport.regs[0x0b22]=0xe620
        self.c.sample.update(upper_limit=True,lower_limit=True,alarm_code=0x620)
        with patch.object(self.c,'observe',side_effect=AssertionError('full controller sample')), patch.object(self.c.driver,'sample',side_effect=AssertionError('full driver sample')):
            await self.jog()
        self.assertEqual(self.c.state,'MOVING')
        writes=[bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind']=='tx']
        self.assertTrue(any(x[1:6]==bytes.fromhex('06 0d 0b 00 11') for x in writes))

    async def test_limit_and_alarm_observation_does_not_stop_jog(self):
        await self.jog()
        data=await self.c.observe()
        data.update(upper_limit=True,lower_limit=True,alarm_code=0x620)
        await self.c._monitor_motion(data)
        self.assertFalse(self.c.pending_stop)
        self.assertEqual(self.c.state,'MOVING')

    async def test_brief_heartbeat_gap_then_release_and_old_heartbeat(self):
        await self.jog()
        self.c.last_heartbeat=time.monotonic()-.1
        await self.c.command(dict(action='heartbeat',intent_id='hold'))
        self.assertFalse(self.c.pending_stop)
        await self.c.command(dict(action='stop',intent_id='hold'))
        with self.assertRaises(LabError):
            await self.c.command(dict(action='heartbeat',intent_id='hold'))
        with self.assertRaises(LabError):
            await self.jog()

    async def test_expired_hold_stops_and_cannot_revive(self):
        await self.jog()
        self.c.last_heartbeat=time.monotonic()-1
        task=asyncio.create_task(self.c._watchdog())
        await asyncio.sleep(.08)
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        self.assertIsNone(self.c.intent)
        with self.assertRaises(LabError):
            await self.c.command(dict(action='heartbeat',intent_id='hold'))

    async def test_cleanup_and_estop_latch_still_cancel_start(self):
        self.c.pending_stop=True
        with self.assertRaises(LabError):
            await self.jog()
        self.c.pending_stop=False
        self.c.estop_active=True
        with self.assertRaises(LabError):
            await self.jog()

    async def test_late_heartbeat_before_watchdog_cannot_extend_expired_hold(self):
        await self.jog()
        self.c.last_heartbeat=time.monotonic()-1
        with self.assertRaises(LabError):
            await self.c.command(dict(action='heartbeat',intent_id='hold'))
        self.assertTrue(self.c.pending_stop)
        self.assertIsNone(self.c.intent)

    async def test_background_does_not_rotate_display_registers(self):
        with patch.object(self.c.driver,'monitor_parameter_turn') as monitor:
            task=asyncio.create_task(self.c._poll_loop())
            await asyncio.sleep(.05)
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            monitor.assert_not_called()
