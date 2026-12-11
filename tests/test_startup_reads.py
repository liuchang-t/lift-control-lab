import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from lab.model import Config
from lab.service import Service
from lab.controller import MotionCancelled


class StartupReadsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',poll_s=.01,home_enable_hold_s=0,home_disable_hold_s=0,
                              state_file=str(Path(self.tmp.name)/'state.json')))
        self.c=self.s.controller;self.d=self.c.driver;self.sim=self.s.transport
        self.sim.inject('physical_cm',5)
        self.sim.regs[0x030C]=34
        self.sim.regs[0x030D]=0
        await self.c.reread()
        await self.c.observe()
        self.c.trusted=True
        self.s.trace.clear()

    async def asyncTearDown(self):
        await self.s.close();self.tmp.cleanup()

    def frames(self):
        return [bytes.fromhex(e['frame']) for e in self.s.trace.items if e['kind']=='tx']

    async def test_pp_uses_two_full_driver_samples_and_one_narrow_check(self):
        with patch.object(self.d,'sample',wraps=self.d.sample) as full, \
             patch.object(self.d,'read_stop_feedback',wraps=self.d.read_stop_feedback) as narrow:
            await self.d.start_pp(20000,self.s.config.pulse(8),'up',lambda:None)
        self.assertEqual(full.await_count,2)
        self.assertEqual(narrow.await_count,1)

    async def test_home_reads_units_and_parameters_once_per_request(self):
        with patch.object(self.d,'read_parameters',side_effect=AssertionError('unrelated parameter scan')), \
             patch.object(self.d,'read_home_parameters',wraps=self.d.read_home_parameters) as params, \
             patch.object(self.d,'read_unit_parameters',wraps=self.d.read_unit_parameters) as units:
            await self.c.command(dict(action='home',confirm_homing=True))
        self.assertEqual(params.await_count,1)
        self.assertEqual(units.await_count,1)
        self.assertFalse(self.c.startup_preparing)
        self.assertEqual(self.sim.motion,'home')

    async def test_preparation_pauses_only_ordinary_polling(self):
        self.c.startup_preparing=True
        with patch.object(self.c,'observe',new=AsyncMock()) as observe:
            task=asyncio.create_task(self.c._poll_loop())
            try:
                await asyncio.sleep(.05)
                observe.assert_not_awaited()
            finally:
                task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.sim.estop_low=True
        task=asyncio.create_task(self.c._fast_estop_loop())
        try:
            for _ in range(50):
                if self.c.estop_active:break
                await asyncio.sleep(.01)
            self.assertTrue(self.c.estop_active)
            self.assertTrue(any(f[1]==6 and f[2:6]==bytes.fromhex('0d 08 02 00') for f in self.frames()))
        finally:
            task.cancel();await asyncio.gather(task,return_exceptions=True)
            self.c.startup_preparing=False

    async def test_stop_during_home_preparation_cancels_start_without_waiting_for_preparation(self):
        entered=asyncio.Event();resume=asyncio.Event()
        original=self.d.require_units
        async def paused():
            entered.set();await resume.wait();return await original()
        with patch.object(self.d,'require_units',side_effect=paused):
            task=asyncio.create_task(self.c.command(dict(action='home',confirm_homing=True)))
            await asyncio.wait_for(entered.wait(),1)
            try:
                await asyncio.wait_for(self.c.stop(),2)
                self.assertTrue(any(f[1]==6 and f[2:6]==bytes.fromhex('0d 08 01 00') for f in self.frames()))
            finally:
                resume.set()
            with self.assertRaises(MotionCancelled):await task
        self.assertFalse(self.c.startup_preparing)
        self.assertFalse(any(f[1]==6 and f[2:6]==bytes.fromhex('0d 08 00 80') for f in self.frames()))

    async def test_failed_preparation_resumes_polling_scope(self):
        with patch.object(self.d,'require_units',side_effect=TimeoutError('read failed')):
            with self.assertRaises(Exception):
                await self.c.command(dict(action='home',confirm_homing=True))
        self.assertFalse(self.c.startup_preparing)
        self.assertFalse(any(f[1]==6 and f[2:6]==bytes.fromhex('0d 08 00 80') for f in self.frames()))

    async def test_home_values_not_configured_are_freshly_read(self):
        self.s.config.home_creep_speed=None
        self.sim.regs[0x1026]=12345
        self.sim.regs[0x1027]=0
        await self.d.home(lambda:None,lambda:None)
        self.assertEqual(self.d.parameters['home_creep_speed'],12345)
        self.assertFalse(any(f[1]==16 and f[2:4]==bytes.fromhex('10 26') for f in self.frames()))

    async def _start_with_watchdog_and_slow_bus(self, action, at_lower=False):
        if at_lower:
            self.sim.inject('physical_cm',0)
            await self.c.observe()
        self.s.config.control_latency_s=.25
        self.sim.faults['delay_ms']=10
        self.c.sample_at-=1  # Deliberately old before the fresh preparation reads.
        await self.c.start()
        result=await self.c.command(dict(action=action,confirm_homing=True,target_cm=8))
        self.assertEqual(self.c.state,'HOMING' if action=='home' else 'MOVING')
        self.assertFalse(self.c.pending_stop)
        self.assertNotIn('反馈超过',self.c.fault)
        self.assertIsNone(self.d.startup_observer)
        self.assertFalse(self.c.startup_preparing)
        self.assertTrue(result['online'])
        self.assertEqual(self.c.sample['di3_logic'],1)
        self.assertGreater(self.c.sample_at,self.c.started-.25)

    async def test_home_with_live_watchdog_survives_preparation_longer_than_feedback_budget(self):
        await self._start_with_watchdog_and_slow_bus('home')

    async def test_home_from_lower_limit_with_live_watchdog(self):
        await self._start_with_watchdog_and_slow_bus('home',at_lower=True)

    async def test_pp_with_live_watchdog_survives_preparation_longer_than_feedback_budget(self):
        await self._start_with_watchdog_and_slow_bus('goto')

    async def test_motion_feedback_expiry_is_not_exempted_by_preparation_scope(self):
        for mode,state in (('pp','MOVING'),('home','HOMING')):
            with self.subTest(mode=mode):
                self.c.mode=mode;self.c.state=state;self.c.startup_preparing=True
                self.c.pending_stop=False;self.c.sample_at-=10
                with patch.object(self.c,'_confirm_stop',new=AsyncMock(return_value=False)):
                    task=asyncio.create_task(self.c._watchdog())
                    try:
                        await asyncio.sleep(.02)
                        self.assertTrue(self.c.pending_stop)
                        self.assertIn('位置反馈超过保护延迟预算',self.c.fault)
                    finally:
                        task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.c.startup_preparing=False
