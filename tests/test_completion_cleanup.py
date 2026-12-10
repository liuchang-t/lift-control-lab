import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from lab.model import Config, load_config
from lab.service import Service


class CompletionCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',home_enable_hold_s=0,home_disable_hold_s=0,
                              state_file=str(Path(self.tmp.name)/'state.json')))
        self.c=self.s.controller;self.d=self.c.driver;self.sim=self.s.transport
        await self.c.observe()
        self.sim.regs[0x0307]=1
        self.d.bus_enable_owned=True
        self.c.armed=True;self.c.trusted=True
        self.data=dict(self.c.sample,di3_logic=1,speed_rpm=100,alarm_code=0)
        self.s.trace.clear()

    async def asyncTearDown(self):
        self.c.pending_stop=False;self.c.mode=None
        await self.s.close();self.tmp.cleanup()

    def writes(self):
        fs=[bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind']=='tx']
        return [(int.from_bytes(f[2:4],'big'),int.from_bytes(f[4:6],'big')) for f in fs if f[1]==6]

    def pp(self):
        self.c.mode='pp';self.c.state='MOVING';self.c.direction='up'
        self.c.target_cm=self.c.position_target_cm=10
        self.c.position_connection=self.sim.epoch
        self.data.update(position_feedback=self.s.config.pulse(10),status_word=3)

    async def test_pp_completion_skips_stop_window_and_keeps_all_writes(self):
        self.pp()
        await self.c._monitor_motion(self.data)
        self.assertTrue(self.c.pending_stop)
        with patch.object(self.c,'_observe_stop_feedback',side_effect=AssertionError('redundant stop window')), \
             patch.object(self.d,'stop_feedback_window',side_effect=AssertionError('redundant driver window')):
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(self.writes(),[(0xd08,256),(0xd08,0),(0xd08,0),(0x307,0),
                                       (0xd11,1),(0xd12,507),(0xd12,511),(0xd11,0)])
        self.assertEqual(self.c.position_status,'complete')
        self.assertEqual(self.c.stop_confirmation,'drive_complete')

    async def test_pp_requires_current_target_and_completion_flag(self):
        self.pp()
        for data in (dict(self.data,status_word=2),dict(self.data,position_feedback=self.s.config.pulse(5))):
            await self.c._monitor_motion(data)
            self.assertFalse(self.c.pending_stop)

    async def test_home_current_completion_does_not_require_extra_host_arrival_window(self):
        self.c.mode='home';self.c.state='HOMING';self.c.home_connection=self.sim.epoch
        self.c.home_seen_incomplete=True
        self.c.home_seen_lower=self.c.home_seen_release=False
        self.data.update(home_attained=True,position_feedback=123,speed_rpm=30)
        await self.c._monitor_home(self.data)
        self.assertEqual(self.c.home_status,'complete')
        with patch.object(self.c,'_observe_stop_feedback',side_effect=AssertionError('redundant window')):
            self.assertTrue(await self.c._confirm_stop())
        self.assertTrue(self.c.trusted)

    async def test_home_old_complete_flag_does_not_finish_new_task(self):
        self.c.mode='home';self.c.state='HOMING';self.c.home_connection=self.sim.epoch
        self.c.home_seen_incomplete=False
        self.data['home_attained']=True
        await self.c._monitor_home(self.data)
        self.assertFalse(self.c.pending_stop)

    async def test_manual_stop_after_completion_intent_requires_position_confirmation(self):
        self.pp();await self.c._monitor_motion(self.data)
        self.c._stop_intent(global_stop=True)
        samples=[dict(self.data,position_feedback=p) for p in (100,200,300)]
        with patch.object(self.c,'_observe_stop_feedback',new=AsyncMock(side_effect=samples)):
            self.assertFalse(await self.c._confirm_stop())
        self.assertNotIn((0xd12,507),self.writes())

    async def test_emergency_does_not_reuse_normal_completion(self):
        for physical in (False,True):
            self.c.pending_stop=False;self.c.estop_active=False
            self.c._stop_physical=False;self.c._stop_emergency=False
            self.pp();await self.c._monitor_motion(self.data)
            if physical:
                self.c._estop_trip()
            else:
                self.c._stop_intent(emergency=True)
            samples=[dict(self.data,position_feedback=p) for p in (100,200,300)]
            with patch.object(self.c,'_observe_stop_feedback',new=AsyncMock(side_effect=samples)) as read:
                self.assertFalse(await self.c._confirm_stop())
            self.assertEqual(read.await_count,3)
            self.assertNotEqual(self.c._completed_stop_epoch,self.c.epoch)

    async def test_connection_change_does_not_reuse_completion(self):
        self.pp();await self.c._monitor_motion(self.data)
        self.sim.epoch+=1
        samples=[dict(self.data,position_feedback=p) for p in (100,200,300)]
        with patch.object(self.c,'_observe_stop_feedback',new=AsyncMock(side_effect=samples)) as read:
            self.assertFalse(await self.c._confirm_stop())
        self.assertEqual(read.await_count,3)
        self.assertNotIn((0xd12,507),self.writes())

    async def test_601_before_completion_cleanup_is_preserved_without_force_writes(self):
        self.pp();await self.c._monitor_motion(self.data)
        self.sim.regs[0xb22]=0xe601
        self.assertTrue(await self.c._confirm_stop())
        self.assertNotIn((0xd12,507),self.writes())
        self.assertNotIn((0xd01,1),self.writes())
        self.assertIn('601',self.c.fault)

    async def test_final_feedback_is_one_observation_not_position_gate(self):
        self.d._bus_cleanup_tail=(self.sim.epoch,'stationary')
        data=dict(position_feedback=123456,speed_rpm=50,alarm_code=0)
        with patch.object(self.d,'read_stop_feedback',new=AsyncMock(return_value=data)) as read:
            self.assertTrue(await self.d._finish_bus_disable(lambda:None))
        self.assertEqual(read.await_count,1)
        record=next(x for x in self.s.trace.items if x['kind']=='bus_disable_final_feedback')
        self.assertEqual(record['position_feedback'],123456)
        self.assertEqual(self.writes(),[])

    async def test_configurable_stop_window_count_interval_and_span(self):
        self.s.config.stop_sample_count=4
        self.s.config.stop_sample_interval_s=.02
        self.s.config.stop_position_span=30
        self.c.mode='pp';self.c._stop_intent()
        times=[]
        async def sample():
            times.append(time.monotonic())
            return dict(speed_rpm=90,position_feedback=100+10*(len(times)-1),alarm_code=0)
        with patch.object(self.c,'_observe_stop_feedback',side_effect=sample), \
             patch.object(self.d,'release_bus_enable',new=AsyncMock(return_value=True)):
            self.assertTrue(await self.c._confirm_stop())
        self.assertEqual(len(times),4)
        self.assertTrue(all(b-a>=.02 for a,b in zip(times,times[1:])))


class CleanupConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_save_and_restart_preserve_all_timing_fields_without_writes(self):
        fields=dict(home_enable_hold_s=2,home_disable_hold_s=.1,stop_sample_count=4,
                    stop_sample_interval_s=.08,stop_position_span=30,di_wait_timeout_s=2.5,
                    di_poll_interval_s=.03,servo_stop_timeout_s=4,stop_retry_interval_s=.07,stop_timeout_s=1.5)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);example=root/'example.json';example.write_text(json.dumps({'home_enable_hold_s':4,'stop_timeout_s':3}))
            s=Service(Config(mode='sim',state_file=str(root/'state.json')))
            try:
                with patch('lab.service.ROOT',root),patch('lab.model.ROOT',root):
                    await s.update_config(fields)
                    loaded=load_config(str(example))
                    for key,value in fields.items():self.assertEqual(getattr(loaded,key),value)
                self.assertEqual(list(s.trace.items),[])
            finally:await s.close()

    def test_legacy_config_seeds_new_timeouts_and_preserves_holds(self):
        c=Config(stop_timeout_s=1.2,home_enable_hold_s=2.3,home_disable_hold_s=.4)
        self.assertEqual((c.di_wait_timeout_s,c.servo_stop_timeout_s),(1.2,1.2))
        self.assertEqual((c.home_enable_hold_s,c.home_disable_hold_s),(2.3,.4))
        self.assertEqual(Config(di_wait_timeout_s=6,stop_timeout_s=1).di_wait_timeout_s,6)

    def test_invalid_timing_values_are_rejected(self):
        for key,value in [('stop_sample_count',1),('stop_sample_count',2.5),('stop_position_span',-1),
                          ('stop_position_span',True),('di_wait_timeout_s',float('nan')),
                          ('di_poll_interval_s',0),('stop_retry_interval_s',-1),('servo_stop_timeout_s',0),
                          ('stop_sample_interval_s',float('inf'))]:
            with self.subTest(key=key,value=value):
                with self.assertRaises(ValueError):Config(**{key:value}).validate()
