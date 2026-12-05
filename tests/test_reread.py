import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from lab.model import Config, LabError
from lab.service import Service


class RereadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Service(Config(mode='sim', state_file=str(Path(self.tmp.name)/'state.json'),
                                travel_cm=5, soft_lower_cm=.1, soft_upper_cm=4.5,
                                poll_s=.02, home_enable_hold_s=0, home_disable_hold_s=0))
        self.c, self.sim = self.s.controller, self.s.transport

    async def asyncTearDown(self):
        await self.s.close()
        self.tmp.cleanup()

    async def until(self, predicate):
        deadline = time.monotonic()+6
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            await asyncio.sleep(.01)

    def writes(self):
        frames = [bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind']=='tx']
        return [f for f in frames if f[1] in (6,16)]

    async def test_connect_home_pp_stop_and_jog_without_arm(self):
        with patch.object(self.c, 'arm', side_effect=AssertionError('obsolete prerequisite')):
            await self.s.start()
            self.assertEqual(self.writes(), [])
            self.assertTrue(self.c.driver.expected_words)
            self.c.armed = False
            await self.c.command(dict(action='home', confirm_homing=True))
            await self.until(lambda:self.c.trusted and not self.c.pending_stop)
            self.c.armed = False
            await self.c.command(dict(action='goto', target_cm=1))
            await self.until(lambda:self.c.mode is None and not self.c.pending_stop)
            self.assertEqual(self.c.position_status, 'complete')
            await self.c.command(dict(action='goto', target_cm=3))
            await self.c.stop()
            await self.until(lambda:not self.c.pending_stop)
            self.c.armed = False
            await self.c.command(dict(action='goto', target_cm=2))
            await self.c.stop()
            await self.until(lambda:not self.c.pending_stop)
            for direction in ('up','down'):
                await self.c.command(dict(action=direction, intent_id=direction))
                self.c.armed = False
                await self.c.command(dict(action='heartbeat', intent_id=direction))
                await self.c.command(dict(action='stop', intent_id=direction))
            self.assertIsNone(self.sim.motion)

    async def test_reread_is_read_only_during_alarm_and_software_lock(self):
        self.s.connected=True
        self.s.connection_state='connected'
        self.c.emergency=True
        self.c.fault='existing diagnostic'
        self.sim.inject('alarm',0x601)
        epoch=self.c.epoch
        report=await self.s.request('POST','/api/reread',{}, {})
        self.assertIn('failures',report)
        self.assertEqual(self.writes(),[])
        self.assertTrue(self.c.emergency)
        self.assertEqual(self.c.fault,'existing diagnostic')
        self.assertEqual(self.c.epoch,epoch)
        self.assertFalse(self.c.trusted)

    async def test_reread_preserves_manual_takeover(self):
        self.s.connected=True
        self.s.connection_state='connected'
        self.s.manual_active={'client':'manual'}
        self.c.manual_active=True
        await self.s.request('POST','/api/reread',{}, {})
        self.assertTrue(self.s.manual_active)
        self.assertTrue(self.c.manual_active)
        self.assertEqual(self.writes(),[])

    async def test_reread_during_motion_or_cleanup_returns_cache(self):
        for mode,pending in [('pv',False),(None,True)]:
            self.c.mode=mode
            self.c.pending_stop=pending
            with patch.object(self.c.driver,'preflight',side_effect=AssertionError('unexpected reads')):
                self.assertTrue((await self.c.reread())['cached'])
        self.c.mode=None
        self.c.pending_stop=False

    async def reference(self):
        self.sim.inject('physical_cm',2)
        self.sim.home_attained=True
        await self.c.observe()
        await self.c.reread()
        self.c.reference.establish()
        self.c.reference.require_verification('test reconnect')

    async def test_idle_feedback_recovers_pending_reference_without_arm(self):
        await self.reference()
        with patch.object(self.c,'arm',side_effect=AssertionError('obsolete')):
            await self.c.start()
            await self.until(lambda:self.c.trusted)
        self.assertEqual(self.writes(),[])

    async def test_pp_preparation_verifies_pending_reference(self):
        await self.reference()
        await self.c.command(dict(action='goto',target_cm=3))
        self.assertTrue(self.c.trusted)
        self.assertEqual(self.c.mode,'pp')

    async def test_late_read_cannot_restore_new_reference_loss(self):
        await self.reference()
        original=self.c.driver.preflight
        async def read():
            report=await original()
            self.c.reference.invalidate('new reset')
            return report
        with patch.object(self.c.driver,'preflight',side_effect=read):
            await self.c.reread()
        self.assertFalse(self.c.trusted)
        self.assertFalse(self.c.reference.established)

    async def test_reread_cannot_restore_rebooted_coordinate(self):
        await self.reference()
        self.sim.inject('physical_cm',0)
        self.sim.home_attained=False
        await self.c.reread()
        self.assertFalse(self.c.reference.established)
        with self.assertRaises(LabError):
            await self.c.command(dict(action='goto',target_cm=2))

    async def test_stopped_preparation_does_not_send_start(self):
        original=self.c.driver.preflight
        async def read():
            report=await original()
            self.c._stop_intent(reason='operator stop')
            return report
        with patch.object(self.c.driver,'preflight',side_effect=read):
            with self.assertRaises(LabError):
                await self.c.command(dict(action='home',confirm_homing=True))
        self.assertEqual(self.writes(),[])


    async def test_pp_eeprom_change_still_requests_stop_without_armed_flag(self):
        await self.s.start()
        self.sim.inject('physical_cm',2)
        await self.c.observe()
        self.c.reference.establish()
        await self.c.command(dict(action='goto',target_cm=4))
        self.c.armed=False
        self.sim.regs[0x0C0D]=1
        await self.until(lambda:self.c.pending_stop or self.c.mode is None)
        await self.until(lambda:not self.c.pending_stop)
        self.assertIsNone(self.sim.motion)
        self.assertEqual(self.sim.regs[0x0C0D],1)
