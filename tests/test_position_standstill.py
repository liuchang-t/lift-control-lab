import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from lab.model import Config
from lab.service import Service
from lab.driver import StopNotSettled
from lab.standstill import position_stable


def feedback(position=100, speed=50, alarm=0):
    return dict(position_feedback=position, speed_rpm=speed, alarm_code=alarm)


class PositionWindowTests(unittest.TestCase):
    def test_at_least_three_samples(self):
        self.assertFalse(position_stable([feedback(),feedback()]))

    def test_rpm_does_not_change_position_result(self):
        self.assertTrue(position_stable([feedback(speed=s) for s in (100,-50,10)]))

    def test_threshold_is_inclusive(self):
        self.assertTrue(position_stable([feedback(p) for p in (100,120,110)]))
        self.assertFalse(position_stable([feedback(p) for p in (100,121,110)]))

    def test_return_to_start_is_not_stable(self):
        self.assertFalse(position_stable([feedback(p,0) for p in (100,200,100)]))

    def test_cumulative_drift_is_not_stable(self):
        self.assertFalse(position_stable([feedback(p,0) for p in (100,115,130)]))


class PositionStopIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',state_file=str(Path(self.tmp.name)/'state.json'),
                              home_enable_hold_s=0,home_disable_hold_s=0))
        self.c=self.s.controller;self.d=self.c.driver;self.sim=self.s.transport
        self.sim.regs[0x0307]=1

    async def asyncTearDown(self):
        await self.s.close();self.tmp.cleanup()

    async def test_complete_disable_accepts_rpm_tail_in_both_windows(self):
        with patch.object(self.d,'read_stop_feedback',new=AsyncMock(return_value=feedback())):
            self.assertTrue(await self.d.release_bus_enable())
        self.assertEqual([self.sim.regs[0x0d11],self.sim.regs[0x0d12]],[0,511])

    async def test_final_position_is_recorded_without_repeating_enable(self):
        self.d._bus_cleanup_tail=(self.sim.epoch,'stationary')
        with patch.object(self.d,'read_stop_feedback',new=AsyncMock(return_value=feedback(150,20))) as read:
            self.assertTrue(await self.d._finish_bus_disable(lambda:None))
        self.assertEqual(read.await_count,1)
        record=next(x for x in self.s.trace.items if x['kind']=='bus_disable_final_feedback')
        self.assertEqual(record['position_feedback'],150)
        writes=[bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind']=='tx']
        self.assertFalse(any(f[1]==6 and f[2:6]==bytes.fromhex('0d1201fb') for f in writes))

    async def test_three_actual_samples_keep_60ms_spacing(self):
        sampled=[]
        async def sample():
            sampled.append(time.monotonic());return feedback()
        with patch.object(self.d,'read_stop_feedback',side_effect=sample):
            await self.d.stop_feedback_window(lambda:None)
        self.assertEqual(len(sampled),3)
        self.assertTrue(all(b-a>=.06 for a,b in zip(sampled,sampled[1:])))

    async def test_middle_alarm_601_is_not_lost(self):
        with patch.object(self.d,'read_stop_feedback',new=AsyncMock(side_effect=[feedback(),feedback(alarm=0x601),feedback()])):
            self.assertFalse(await self.d.release_bus_enable())
        self.assertEqual(self.sim.regs[0x0d11],0)

    async def test_manual_servo_button_accepts_stable_position_with_rpm_tail(self):
        with patch.object(self.c,'_observe_stop_feedback',new=AsyncMock(return_value=feedback())) as read:
            await self.c.set_servo_given(False)
        self.assertEqual(read.await_count,3)
        self.assertEqual([self.sim.regs[0x0d11],self.sim.regs[0x0d12]],[0,511])
