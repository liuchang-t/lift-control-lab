import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from lab.model import Config, LabError
from lab.service import Service


class HomeExitControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',state_file=str(Path(self.tmp.name)/'state.json'),
                              home_enable_hold_s=0,home_disable_hold_s=0,poll_s=.02,stop_timeout_s=.2))
        self.s.connected=True
        self.s.connection_state='connected'
        self.c=self.s.controller
        self.sim=self.s.transport
        self.sim.regs[0x030C]=34
        self.sim.regs[0x030D]=0
        self.sim.estop_low=False
        self.sim.inject('physical_cm',5)
        self.sim.inject('home_resume_after_stop')
        await self.c.arm()

    async def asyncTearDown(self):
        await self.sim.close()
        self.tmp.cleanup()

    def writes(self):
        frames=[bytes.fromhex(row['frame']) for row in self.s.trace.items if row['kind']=='tx']
        return [(int.from_bytes(frame[2:4],'big'),int.from_bytes(frame[4:6],'big'))
                for frame in frames if frame[1] in (6,16)]

    async def home(self):
        await self.c.command(dict(action='home',confirm_homing=True))
        self.s.trace.clear()

    async def test_simulator_reproduces_mode6_resume_and_mode3_cancels_context(self):
        await self.home()
        self.sim.estop_low=True
        self.sim.tick()
        await self.c.driver.wire.write_register(0x0D08,512)
        await self.c.driver.wire.write_register(0x0D08,256)
        await self.c.driver.wire.write_register(0x0D08,0)
        self.assertIsNone(self.sim.motion)
        self.assertIsNotNone(self.sim.home_paused_phase)
        self.sim.estop_low=False
        self.sim.tick()
        self.assertEqual(self.sim.motion,'home')
        self.sim.estop_low=True
        self.sim.tick()
        await self.c.driver.wire.write_register(0x1003,3)
        self.sim.estop_low=False
        self.sim.tick()
        self.assertIsNone(self.sim.motion)
        self.assertIsNone(self.sim.home_paused_phase)

    async def test_software_estop_exits_home_without_turning_virtual_di6_into_physical_edge(self):
        await self.home()
        generation=self.c._estop_generation
        await self.c.stop(emergency=True)
        self.assertFalse(self.c.pending_stop)
        self.assertEqual(self.sim.regs[0x1003],3)
        self.assertEqual(self.sim._i32(0x102A),0)
        self.assertEqual((self.sim.regs[0x0D11],self.sim.regs[0x0D12]),(0,511))
        self.assertIsNone(self.sim.home_paused_phase)
        self.assertEqual(self.c._estop_generation,generation)
        self.assertFalse(self.c.estop_latched)
        self.assertTrue(self.c.emergency)
        self.assertNotIn((0x0D01,1),self.writes())
        writes=self.writes()
        self.assertLess(writes.index((0x0D08,512)),writes.index((0x0D08,256)))
        self.assertLess(writes.index((0x0D08,0)),writes.index((0x0D12,475)))
        self.assertLess(writes.index((0x0D12,475)),writes.index((0x0D12,511)))
        self.assertLess(writes.index((0x0D12,511)),writes.index((0x1003,3)))

    async def test_physical_estop_at_lower_phase_exits_before_release_reset(self):
        await self.home()
        self.sim.physical=0
        self.sim.home_phase='release'
        self.sim.faults['home_never_complete']=True
        self.sim.estop_low=True
        await self.c.observe()
        await self.c._confirm_stop()
        self.assertTrue(self.c.estop_latched)
        self.assertEqual(self.sim.regs[0x1003],3)
        self.assertIsNone(self.sim.home_paused_phase)
        self.assertNotIn((0x0D01,1),self.writes())
        self.sim.estop_low=False
        await self.c.observe()
        writes=self.writes()
        self.assertLess(writes.index((0x1003,3)),writes.index((0x0D01,1)))
        self.assertIsNone(self.sim.motion)
        self.assertEqual((self.sim.regs[0x0D11],self.sim.regs[0x0D12]),(0,511))

    async def test_home_exit_commands_precede_stationary_observation(self):
        await self.home()
        original=self.c._observe_stop_feedback
        async def observe():
            self.assertEqual(self.sim.regs[0x1003],3,'HOME exit must precede controller stationary wait')
            return await original()
        with patch.object(self.c,'_observe_stop_feedback',side_effect=observe):
            await self.c.stop(emergency=True)
        self.assertFalse(self.c.pending_stop)

    async def test_normal_home_stop_retains_verified_cleanup_sequence(self):
        await self.home()
        with patch.object(self.c.driver,'terminate_home',new=AsyncMock()) as terminate:
            await self.c.stop()
        terminate.assert_not_awaited()
        self.assertEqual(self.sim.regs[0x1003],6)
        self.assertNotIn((0x0D12,475),self.writes())
        self.assertIn((0x0D12,507),self.writes())

    async def test_exit_failure_defers_release_reset_and_manual_reset_remains_available(self):
        await self.home()
        self.sim.estop_low=True
        await self.c.observe()
        with patch.object(self.c.driver,'terminate_home',new=AsyncMock(side_effect=TimeoutError('mode exit unavailable'))):
            try:
                await self.c._confirm_stop()
            except TimeoutError:
                pass
            self.sim.estop_low=False
            await self.c.observe()
        self.assertTrue(self.c.pending_stop)
        self.assertNotIn((0x0D01,1),self.writes())
        await self.c.command(dict(action='reset_fault'))
        self.assertIn((0x0D01,1),self.writes())
        self.assertFalse(self.c._home_exit_required)

    async def test_normal_home_completion_does_not_exit_mode_or_inject_di6(self):
        self.sim.inject('physical_cm',.1)
        with patch.object(self.c.driver,'terminate_home',new=AsyncMock()) as terminate:
            await self.home()
            deadline=time.monotonic()+2
            while time.monotonic()<deadline and self.c.home_status!='complete':
                sample=await self.c.observe()
                await self.c._monitor_home(sample)
                await asyncio.sleep(.01)
            self.assertEqual(self.c.home_status,'complete')
            await self.c._confirm_stop()
        terminate.assert_not_awaited()
        self.assertEqual(self.sim.regs[0x1003],6)
        self.assertNotIn((0x0D12,475),self.writes())
        self.assertTrue(self.c.trusted)

    async def test_forced_di_samples_cannot_fabricate_physical_release(self):
        await self.home()
        self.sim.estop_low=True
        await self.c.observe()
        before_exit=time.monotonic()
        generation=self.c._estop_generation
        await self.c._confirm_stop()
        self.s.trace.clear()
        await self.c._watch_estop(False,observed_at=before_exit)
        self.assertTrue(self.c.estop_active)
        self.assertEqual(self.c._estop_generation,generation)
        self.assertNotIn((0x0D01,1),self.writes())

    async def test_manual_reset_interrupts_home_exit_without_old_flow_continuing(self):
        await self.home()
        entered,resume=asyncio.Event(),asyncio.Event()
        original=self.c.driver._hold_home_exit_given
        async def hold(given,checkpoint):
            if given==475:
                entered.set()
                await resume.wait()
            return await original(given,checkpoint)
        with patch.object(self.c.driver,'_hold_home_exit_given',side_effect=hold):
            stopping=asyncio.create_task(self.c.stop(emergency=True))
            await asyncio.wait_for(entered.wait(),1)
            await self.c.command(dict(action='reset_fault'))
            before=self.writes()
            self.assertIn((0x0D01,1),before)
            resume.set()
            await asyncio.wait_for(stopping,1)
        self.assertEqual(self.writes(),before)
        self.assertFalse(self.c._home_exit_required)
        self.assertFalse(self.c.driver.home_exit_in_progress)

    async def test_release_during_exit_is_reset_after_pending_stop_clears(self):
        await self.home()
        self.sim.estop_low=True
        await self.c.observe()
        entered,resume=asyncio.Event(),asyncio.Event()
        original=self.c.driver._hold_home_exit_given
        async def hold(given,checkpoint):
            if given==475:
                entered.set()
                await resume.wait()
            return await original(given,checkpoint)
        with patch.object(self.c.driver,'_hold_home_exit_given',side_effect=hold):
            stopping=asyncio.create_task(self.c._confirm_stop())
            await asyncio.wait_for(entered.wait(),1)
            generation=self.c._estop_generation
            self.sim.estop_low=False
            await self.c.observe()
            self.assertEqual(self.c._estop_generation,generation)
            self.assertTrue(self.c.estop_active)
            self.assertNotIn((0x0D01,1),self.writes())
            resume.set()
            await asyncio.wait_for(stopping,1)
        self.assertFalse(self.c.pending_stop)
        self.assertEqual(self.c.estop_recovery['state'],'pending')
        self.assertNotIn((0x0D01,1),self.writes())
        await self.c.start()
        try:
            deadline=time.monotonic()+1
            while time.monotonic()<deadline and self.c.estop_recovery['state']!='complete':
                await asyncio.sleep(.01)
            self.assertEqual(self.c.estop_recovery['state'],'complete')
            self.assertEqual(self.writes().count((0x0D01,1)),1)
            self.assertLess(self.writes().index((0x1003,3)),self.writes().index((0x0D01,1)))
            self.assertIsNone(self.sim.motion)
        finally:
            await self.c.close()

    async def test_home_acknowledgement_waits_for_stop_after_mode_exit_has_completed(self):
        await self.home()
        self.sim.estop_low=True
        await self.c.observe()
        original=self.c._observe_stop_feedback
        raw=0
        async def moving():
            nonlocal raw
            raw+=100
            data=await original()
            return dict(data,speed_rpm=100,position_feedback=raw)
        with patch.object(self.c,'_observe_stop_feedback',side_effect=moving):
            self.assertFalse(await self.c._confirm_stop())
            self.assertFalse(self.c._home_exit_required)
            self.assertEqual(self.sim.regs[0x1003],3)
            self.assertTrue(self.c.pending_stop)
            self.sim.estop_low=False
            await self.c.reset_estop()
            with self.assertRaises(LabError):
                await self.c.command(dict(action='up',intent_id='pending'))
            self.assertTrue(self.c.pending_stop)
            self.assertTrue(self.c.estop_latched)
            self.assertNotIn((0x0D01,1),self.writes())
        await self.c._confirm_stop()
        await self.c._post_estop_recover()
        self.assertFalse(self.c.pending_stop)
        self.assertFalse(self.c.estop_latched)
        self.assertEqual(self.c.estop_recovery['state'],'complete')
        self.assertEqual(self.writes().count((0x0D01,1)),1)
