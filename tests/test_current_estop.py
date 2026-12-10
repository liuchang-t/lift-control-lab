import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from lab.model import Config, LabError
from lab.service import Service
from lab.readiness import build_readiness


class CurrentEstopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',state_file=str(Path(self.tmp.name)/'state.json'),
                              home_enable_hold_s=0,home_disable_hold_s=0,stop_timeout_s=.3))
        self.s.connected=True
        self.s.connection_state='connected'
        self.c=self.s.controller
        self.sim=self.s.transport
        self.sim.regs[0x030C]=34
        self.sim.regs[0x030D]=0
        self.sim.inject('physical_cm',30)
        await self.c.arm()

    async def asyncTearDown(self):
        await self.sim.close()
        self.tmp.cleanup()

    def writes(self):
        fs=[bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind']=='tx']
        return [(int.from_bytes(f[2:4],'big'),int.from_bytes(f[4:6],'big')) for f in fs if f[1] in (6,16)]

    async def test_active_software_or_physical_estop_blocks_all_motion(self):
        for software in (True,False):
            self.c.emergency=software
            self.c.estop_active=not software
            for action in ('up','down','goto','min','max','home'):
                with self.subTest(software=software,action=action):
                    self.s.trace.clear()
                    with self.assertRaises(LabError):
                        await self.c.command(dict(action=action,intent_id='blocked',target_cm=20,confirm_homing=True))
                    self.assertEqual(self.writes(),[])
            await self.c.reread()
            self.assertTrue(self.c.emergency or self.c.estop_active)
            self.assertFalse(build_readiness(self.s,'test')['can_jog_up'])
        self.c.estop_active=False

    async def test_home_and_jog_both_estops_then_release_stop_without_arm(self):
        for motion in ('home','jog'):
            for physical in (False,True):
                with self.subTest(motion=motion,physical=physical):
                    await self.c.arm()
                    if motion=='home':
                        await self.c.command(dict(action='home',confirm_homing=True))
                    else:
                        await self.c.command(dict(action='up',intent_id=motion+str(physical)))
                    if physical:
                        self.sim.estop_low=True
                        await self.c.observe()
                        await self.c._confirm_stop()
                        with self.assertRaises(LabError):
                            await self.c.command(dict(action='up',intent_id='still-active'))
                        self.sim.estop_low=False
                        await self.c.observe()
                    else:
                        await self.c.stop(emergency=True)
                        with self.assertRaises(LabError):
                            await self.c.command(dict(action='up',intent_id='still-active'))
                        self.s.trace.clear()
                        await self.c.reset_estop()
                        self.assertEqual(self.writes(),[])
                    self.assertIsNone(self.sim.motion)
                    # No arm/preflight between release and these new manual holds.
                    for direction in ('up','down','up','down'):
                        token=motion+str(physical)+direction+str(self.c.epoch)
                        await self.c.command(dict(action=direction,intent_id=token))
                        self.assertEqual(self.sim.motion,direction)
                        self.s.trace.clear()
                        await self.c.command(dict(action='stop',intent_id=token))
                        self.assertIn((0x0D0B,65),self.writes())
                        self.assertIsNone(self.sim.motion)
                        self.assertEqual(self.c.stop_confirmation,'ack')
                        with self.assertRaises(LabError):
                            await self.c.command(dict(action='heartbeat',intent_id=token))

    async def test_unlock_during_cleanup_does_not_cancel_emergency_request(self):
        await self.c.command(dict(action='home',confirm_homing=True))
        self.c.emergency=True
        self.c._stop_intent(emergency=True)
        await self.c.reset_estop()
        self.assertFalse(self.c.emergency)
        self.assertTrue(self.c.pending_stop)
        with self.assertRaises(LabError):
            await self.c.command(dict(action='up',intent_id='too-early'))
        await self.c._confirm_stop()
        self.assertIn((0x0D08,512),self.writes())
        self.assertIn((0x0D12,475),self.writes())
        self.assertEqual(self.sim.regs[0x1003],3)
        self.assertFalse(self.c.pending_stop)

    async def test_software_unlock_cannot_override_current_physical_input(self):
        self.c.emergency=True
        self.c.estop_active=True
        await self.c.reset_estop()
        with self.assertRaises(LabError):
            await self.c.command(dict(action='up',intent_id='physical'))

    async def test_physical_release_cannot_unlock_software_button(self):
        await self.c.stop(emergency=True)
        await self.c._watch_estop(True)
        await self.c._watch_estop(False)
        self.assertTrue(self.c.emergency)
        with self.assertRaises(LabError):
            await self.c.command(dict(action='up',intent_id='software'))

    async def test_fresh_service_clears_software_lock_and_never_starts(self):
        self.c.emergency=True
        fresh=Service(self.s.config)
        try:
            self.assertFalse(fresh.controller.emergency)
            self.assertFalse(fresh.connected)
            self.assertIsNone(fresh.controller.intent)
            self.assertIsNone(fresh.transport.motion)
        finally:
            await fresh.transport.close()

    async def test_failed_jog_stop_never_claims_ack(self):
        await self.c.command(dict(action='up',intent_id='failed-ack'))
        self.c._stop_intent()
        with patch.object(self.c.driver,'jog_command',new=AsyncMock(side_effect=TimeoutError('no ACK'))):
            with self.assertRaises(TimeoutError):
                await self.c._confirm_stop()
        self.assertTrue(self.c.pending_stop)
        self.assertIsNone(self.c.stop_confirmation)

    async def test_direct_intervention_stays_available_while_locked(self):
        await self.c.stop(emergency=True)
        for action in ('servo_enable','servo_disable','servo_p03_enable','servo_p03_disable','reset_fault'):
            await self.c.command(dict(action=action))
            self.assertTrue(self.c.emergency)
        self.assertIn((0x0D01,1),self.writes())

    async def test_driver_emergency_stop_cannot_silently_skip_all_commands(self):
        await self.c.command(dict(action='up',intent_id='driver-case'))
        self.s.trace.clear()
        await self.c.driver.stop(emergency=True)
        self.assertIn((0x0D08,512),self.writes())

    async def test_connection_change_preserves_software_lock_until_restart(self):
        self.c.emergency=True
        await self.s.connect(dict(mode='sim'))
        try:
            self.assertTrue(self.s.controller.emergency)
            with self.assertRaises(LabError):
                await self.s.controller.command(dict(action='up',intent_id='reconnected'))
        finally:
            await self.s.close()

    async def test_stale_physical_recovery_does_not_interrupt_new_manual_jog(self):
        await self.c._watch_estop(True)
        await self.c._watch_estop(False)
        await self.c.command(dict(action='up',intent_id='new-intent'))
        self.s.trace.clear()
        await self.c._post_estop_recover()
        self.assertEqual(self.writes(),[])
        self.assertEqual(self.sim.motion,'up')
        await self.c.command(dict(action='stop',intent_id='new-intent'))
        self.assertIn((0x0D0B,65),self.writes())
