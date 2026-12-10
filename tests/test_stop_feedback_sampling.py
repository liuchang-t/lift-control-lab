import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from lab.controller import MotionCancelled
from lab.model import Config
from lab.service import Service


class StopFeedbackSamplingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',state_file=str(Path(self.tmp.name)/'state.json'),
                              home_enable_hold_s=0,home_disable_hold_s=0))
        self.c=self.s.controller; self.d=self.c.driver; self.sim=self.s.transport
        await self.c.observe()
        self.c.mode='pp';self.c.state='MOVING';self.c.armed=True
        self.d.bus_enable_owned=True;self.sim.regs[0x0307]=1
        self.s.trace.clear()

    async def asyncTearDown(self):
        self.c.mode=None;self.c.pending_stop=False
        await self.s.close();self.tmp.cleanup()

    def frames(self):
        return [(x,bytes.fromhex(x['frame'])) for x in self.s.trace.items if x['kind']=='tx']

    def writes(self):
        return [(int.from_bytes(f[2:4],'big'),int.from_bytes(f[4:6],'big'))
                for _,f in self.frames() if f[1]==6]

    def feedback(self,rpm=0,pos=100):
        return dict(speed_rpm=rpm,position_feedback=pos,alarm_code=0)

    async def test_stop_uses_narrow_reads_and_preserves_sequence_and_60ms(self):
        self.c._stop_intent()
        with patch.object(self.d,'sample',side_effect=AssertionError('full status read')):
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(self.writes(),[(0x0D08,256),(0x0D08,0),(0x0D08,0),
            (0x0307,0),(0x0D11,1),(0x0D12,507),(0x0D12,511),(0x0D11,0)])
        reads=[int.from_bytes(f[2:4],'big') for _,f in self.frames() if f[1]==3]
        for address in (0x0C0D,0x0B02,0x0B04):self.assertNotIn(address,reads)
        samples=[x for x in self.s.trace.items if x['kind']=='stop_feedback_sample']
        self.assertEqual(len(samples),3)
        rpms=[x for x,f in self.frames() if f[1]==3 and f[2:4]==bytes.fromhex('0b00')]
        self.assertGreaterEqual(rpms[1]['monotonic_s']-samples[0]['monotonic_s'],.06)
        self.assertFalse(hasattr(self.d,'disable_measurement'))
        self.assertNotIn('disable_measurements',self.c.snapshot()['details'])

    async def test_rpm_tail_does_not_block_position_window(self):
        self.c._stop_intent()
        sample=AsyncMock(side_effect=[self.feedback(30),self.feedback(20),self.feedback(10)])
        with patch.object(self.c,'_observe_stop_feedback',new=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)) as release:
            self.assertTrue(await self.c._confirm_stop())
        samples=release.call_args.kwargs['stationary_samples'][0]
        self.assertEqual([x['speed_rpm'] for x in samples],[30,20,10])
        self.assertEqual(self.writes().count((0x0D08,256)),1)

    async def test_return_to_start_does_not_hide_position_excursion(self):
        self.c._stop_intent()
        sample=AsyncMock(side_effect=[self.feedback(pos=p) for p in (100,150,100,100,100)])
        with patch.object(self.c,'_observe_stop_feedback',new=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)) as release:
            self.assertFalse(await self.c._confirm_stop())
            self.assertFalse(await self.c._confirm_stop())
            release.assert_not_awaited()
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(sample.await_count,5)

    async def test_slow_drift_uses_full_range_not_adjacent_deltas(self):
        self.c._stop_intent()
        sample=AsyncMock(side_effect=[self.feedback(pos=p) for p in (100,115,130)])
        with patch.object(self.c,'_observe_stop_feedback',new=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)) as release:
            self.assertFalse(await self.c._confirm_stop())
            release.assert_not_awaited()

    async def test_new_stop_intent_does_not_reuse_old_sample(self):
        self.c._stop_intent()
        sample=AsyncMock(side_effect=[self.feedback(pos=p) for p in (0,50,100,100,100,100)])
        with patch.object(self.c,'_observe_stop_feedback',new=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)):
            self.assertFalse(await self.c._confirm_stop())
            self.c.take_manual_control();self.c.mode='pp';self.c._stop_intent()
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(sample.await_count,6)

    async def test_connection_change_discards_window_and_resends_stop(self):
        self.c._stop_intent();calls=0
        async def sample():
            nonlocal calls
            calls+=1
            if calls==2:self.sim.epoch+=1
            return self.feedback()
        with patch.object(self.c,'_observe_stop_feedback',side_effect=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)):
            self.assertFalse(await self.c._confirm_stop())
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(calls,5)
        self.assertEqual(self.writes().count((0x0D08,256)),2)

    async def test_failed_sample_discards_window_and_does_not_prepare_enable(self):
        self.c._stop_intent()
        sample=AsyncMock(side_effect=[self.feedback(pos=0),self.feedback(pos=50),self.feedback(pos=100),
                                     TimeoutError('read lost'),self.feedback(),self.feedback(),self.feedback()])
        with patch.object(self.c,'_observe_stop_feedback',new=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)) as release:
            self.assertFalse(await self.c._confirm_stop())
            with self.assertRaises(TimeoutError):await self.c._confirm_stop()
            release.assert_not_awaited()
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(sample.await_count,7)

    async def test_manual_takeover_between_samples_cancels_preparation(self):
        self.c._stop_intent()
        async def takeover():
            self.c.take_manual_control()
            return self.feedback()
        with patch.object(self.c,'_observe_stop_feedback',side_effect=takeover):
            with self.assertRaises(MotionCancelled):await self.c._confirm_stop()
        self.assertNotIn((0x0D12,507),self.writes())
        self.assertFalse(self.c.pending_stop)

    async def test_poll_loop_pauses_during_confirmation_and_resumes_during_hold(self):
        self.c._stop_intent()
        sample=AsyncMock(return_value=self.c.sample)
        with patch.object(self.c,'observe',new=sample):
            task=asyncio.create_task(self.c._poll_loop())
            try:
                await asyncio.sleep(.045);sample.assert_not_awaited()
                self.d.disable_hold_active=True
                await asyncio.sleep(.04)
                self.assertGreater(sample.await_count,0)
            finally:
                task.cancel();await asyncio.gather(task,return_exceptions=True)
                self.d.disable_hold_active=False

    async def test_stop_feedback_updates_alarm_and_motion_but_not_cached_di_edge(self):
        self.c.sample['estop_active']=True
        self.sim.regs[0x0B22]=0xE601
        with patch.object(self.c,'_watch_estop',new=AsyncMock()) as watch:
            result=await self.c._observe_stop_feedback()
            watch.assert_not_awaited()
        self.assertEqual(result['alarm_code'],0x601)
        self.assertEqual(result['alarm_raw'],0xE601)
        self.assertEqual(self.c.alarms[-1]['raw_code'],0xE601)

    async def test_position_reset_still_checks_home_attained_evidence(self):
        self.c.trusted=True;self.c.last_raw=12345
        self.c.sample.update(position_feedback=12345,home_attained=True)
        self.sim.physical=0
        self.sim.counter_offset=0
        self.sim.home_attained=False
        self.sim.regs[0x0B04]=3
        result=await self.c._observe_stop_feedback()
        self.assertFalse(self.c.trusted)
        self.assertFalse(result['home_attained'])
        self.assertIn(0x0B04,[int.from_bytes(f[2:4],'big') for _,f in self.frames() if f[1]==3])

    async def test_preparation_write_and_actual_readback_exclude_ordinary_poll(self):
        running=True
        async def poll():
            while running:
                await self.d.wire.read_registers(0x0C0D,1)
                await asyncio.sleep(0)
        task=asyncio.create_task(poll())
        try:
            await self.d.release_bus_enable()
        finally:
            running=False;await task
        frames=[f for _,f in self.frames()]
        for i,f in enumerate(frames):
            if f[1]==6 and (int.from_bytes(f[2:4],'big'),int.from_bytes(f[4:6],'big')) in \
                    ((0x0D08,0),(0x0307,0),(0x0D11,1),(0x0D12,507),(0x0D12,511)):
                self.assertEqual(frames[i+1][1],3)
                self.assertEqual(frames[i+1][2:4],f[2:4])

    async def test_expired_window_is_not_reused(self):
        self.c._stop_intent()
        sample=AsyncMock(side_effect=[self.feedback(pos=0),self.feedback(pos=50),self.feedback(pos=100),self.feedback(),self.feedback(),self.feedback()])
        with patch.object(self.c,'_observe_stop_feedback',new=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)):
            self.assertFalse(await self.c._confirm_stop())
            data,at,key=self.c._stop_feedback_previous
            self.c._stop_feedback_previous=(data,at-99,key)
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(sample.await_count,6)

    async def test_write_during_sampling_discards_pair(self):
        self.c._stop_intent();calls=0
        async def sample():
            nonlocal calls
            calls+=1
            if calls==2:
                await self.d.wire.write_register(0x0307,0)
            return self.feedback()
        with patch.object(self.c,'_observe_stop_feedback',side_effect=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)) as release:
            self.assertFalse(await self.c._confirm_stop())
            release.assert_not_awaited()
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(calls,5)

    async def test_hold_error_clears_polling_flag(self):
        with patch.object(self.d,'hold_home_di3_inner',side_effect=TimeoutError('read failed')):
            with self.assertRaises(TimeoutError):
                await self.d.hold_home_di3(507,lambda:None)
        self.assertFalse(self.d.disable_hold_active)

    async def test_511_does_not_spawn_load_measurement(self):
        await self.d._write_register(0x0D12,511)
        await asyncio.sleep(.12)
        self.assertNotIn(0x0B02,[int.from_bytes(f[2:4],'big') for _,f in self.frames() if f[1]==3])
        self.assertFalse(any(x['kind'].startswith('disable_measurement') for x in self.s.trace.items))
