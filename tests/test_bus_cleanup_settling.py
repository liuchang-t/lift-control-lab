import unittest
import time
from unittest.mock import patch
from lab.driver import Driver, StopNotSettled
from lab.model import Config
from lab.transport import Simulator, Trace

class BusCleanupSettlingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg=Config(mode='sim',home_enable_hold_s=0,home_disable_hold_s=0)
        self.trace=Trace();self.sim=Simulator(self.cfg,self.trace)
        self.driver=Driver(self.cfg,self.sim)
        self.driver.bus_enable_owned=True
        self.sim.regs[0x0307]=1

    def writes(self):
        frames=[bytes.fromhex(x['frame']) for x in self.trace.items if x['kind']=='tx']
        return [(int.from_bytes(f[2:4],'big'),int.from_bytes(f[4:6],'big')) for f in frames if f[1]==6]

    async def test_disable_settling_exits_force_and_retry_does_not_enable_again(self):
        original=self.driver.hold_home_di3
        async def settle(given,*args,**kwargs):
            if given==511:raise StopNotSettled('unload settling')
            return await original(given,*args,**kwargs)
        with patch.object(self.driver,'hold_home_di3',side_effect=settle):
            with self.assertRaises(StopNotSettled):await self.driver.release_bus_enable()
        self.assertEqual(self.sim.regs[0x0d11],0)
        self.assertTrue(self.driver.bus_enable_owned)
        self.assertTrue(await self.driver.release_bus_enable())
        self.assertEqual(self.writes().count((0x0d12,507)),1)
        self.assertFalse(self.driver.bus_enable_owned)

    async def test_force_exit_ack_loss_retries_exit_only(self):
        original=self.driver._write_register
        async def lose(address,value):
            await original(address,value)
            if (address,value)==(0x0d11,0):raise TimeoutError('exit ACK lost')
        with patch.object(self.driver,'_write_register',side_effect=lose):
            with self.assertRaises(TimeoutError):await self.driver.release_bus_enable()
        self.assertTrue(await self.driver.release_bus_enable())
        self.assertEqual(self.writes().count((0x0d12,507)),1)
        self.assertEqual(self.writes().count((0x0d11,0)),2)

    async def test_motion_during_both_holds_preserves_sequence_and_duration(self):
        self.cfg.home_enable_hold_s=.12
        self.cfg.home_disable_hold_s=.12
        original=self.driver._read_words
        count_position=0
        notices=[]
        async def moving(address,count):
            nonlocal count_position
            if self.sim.regs.get(0x0d11)==1:
                notices.append(self.driver.bus_hold_notice)
                if address==0x0b00:return [12]
                if address==0x0b07:
                    count_position+=1
                    return [count_position*100,0]
            return await original(address,count)
        with patch.object(self.driver,'_read_words',side_effect=moving):
            self.assertTrue(await self.driver.release_bus_enable())
        self.assertEqual(self.writes(),[(0x0d08,0),(0x0307,0),(0x0d11,1),
                                       (0x0d12,507),(0x0d12,511),(0x0d11,0)])
        for given in (507,511):
            begin=next(x for x in self.trace.items if x['kind']=='home_di3_hold' and x['given']==given)
            end=next(x for x in self.trace.items if x['kind']=='home_di3_hold_elapsed' and x['given']==given)
            self.assertGreaterEqual(end['at']-begin['at'],.12)
        self.assertEqual(len([x for x in self.trace.items if x['kind']=='bus_hold_motion_observed']),2)
        self.assertFalse(any(x['kind']=='bus_disable_withdrawn' for x in self.trace.items))
        self.assertTrue(any(notices))
        self.assertEqual(self.driver.bus_hold_notice,'')

    async def test_manual_ownership_handover_clears_pending_tail(self):
        self.driver._bus_cleanup_tail=(self.sim.epoch,'stationary')
        self.driver.bus_enable_owned=False
        self.assertIsNone(self.driver._bus_cleanup_tail)

    async def test_position_change_alone_is_diagnostic(self):
        self.cfg.home_enable_hold_s=.12
        self.sim.regs[0x0d11]=1;self.sim.regs[0x0d12]=507
        original=self.driver._read_words
        position=0
        async def feedback(address,count):
            nonlocal position
            if address==0x0b00:return [0]
            if address==0x0b07:
                position+=21
                return [position,0]
            return await original(address,count)
        with patch.object(self.driver,'_read_words',side_effect=feedback):
            await self.driver.hold_home_di3(507,lambda:None)
        observed=[x for x in self.trace.items if x['kind']=='bus_hold_motion_observed']
        self.assertEqual(observed[0]['position_delta'],21)
        self.assertFalse(observed[0]['intervention'])
        self.assertEqual(self.writes(),[])

    async def test_pending_tail_is_not_reused_on_new_connection(self):
        self.driver._bus_cleanup_tail=(self.sim.epoch-1,'stationary')
        self.assertTrue(await self.driver.release_bus_enable())
        self.assertEqual(self.writes().count((0x0d12,507)),1)

    async def test_feedback_motion_after_force_exit_is_recorded_without_waiting(self):
        original=self.driver.read_stop_feedback
        raw=0
        async def moving():
            nonlocal raw
            data=await original()
            if self.driver._bus_cleanup_tail and self.driver._bus_cleanup_tail[1]=='stationary':
                raw+=100
                data['position_feedback']=raw
            return data
        with patch.object(self.driver,'read_stop_feedback',side_effect=moving):
            self.assertTrue(await self.driver.release_bus_enable())
        record=next(x for x in self.trace.items if x['kind']=='bus_disable_final_feedback')
        self.assertEqual(record['position_feedback'],100)
        self.assertEqual(self.sim.regs[0x0d11],0)
        self.assertEqual(self.writes().count((0x0d12,507)),1)
        self.assertIsNone(await self.driver.release_bus_enable())

    async def test_hold_communication_error_is_not_settling(self):
        original=self.driver.hold_home_di3
        async def fail(given,*args,**kwargs):
            if given==511:raise TimeoutError('feedback unavailable')
            return await original(given,*args,**kwargs)
        with patch.object(self.driver,'hold_home_di3',side_effect=fail):
            with self.assertRaises(TimeoutError):await self.driver.release_bus_enable()
        self.assertEqual(self.driver.home_cleanup_serial,0)
        self.assertTrue(await self.driver.release_bus_enable())
        self.assertEqual(self.writes().count((0x0d12,507)),1)

    async def test_disable_motion_preserves_minimum_hold_then_exits_without_reenable(self):
        self.cfg.home_disable_hold_s=.12
        original=self.driver._read_words
        first_motion_at=None
        async def movement(address,count):
            nonlocal first_motion_at
            if address==0x0b00 and self.driver._bus_cleanup_tail and self.driver._bus_cleanup_tail[1]=='hold':
                if first_motion_at is None:first_motion_at=time.monotonic()
                return [2]
            return await original(address,count)
        with patch.object(self.driver,'_read_words',side_effect=movement):
            self.assertTrue(await self.driver.release_bus_enable())
        self.assertIsNotNone(first_motion_at)
        self.assertGreaterEqual(time.monotonic()-first_motion_at,.10)
        self.assertEqual(self.sim.regs[0x0d11],0)
        self.assertTrue(any(x['kind']=='home_di3_hold_elapsed' and x.get('given')==511 for x in self.trace.items))
        self.assertFalse(self.driver.bus_enable_owned)
        self.assertEqual(self.writes().count((0x0d12,507)),1)

    async def test_507_error_with_disconnect_retains_withdrawal_and_never_reenables(self):
        original=self.driver._write_register
        async def fail_disable(address,value):
            if (address,value)==(0x0d12,511):raise TimeoutError('disconnected')
            return await original(address,value)
        async def moving(*args,**kwargs):raise TimeoutError('hold read failed')
        with patch.object(self.driver,'hold_home_di3',side_effect=moving), patch.object(self.driver,'_write_register',side_effect=fail_disable):
            with self.assertRaises(TimeoutError):await self.driver.release_bus_enable()
        self.assertEqual(self.driver._bus_cleanup_tail[1],'abort_disable')
        self.assertEqual(self.sim.regs[0x0d12],507)
        await self.driver.resume_bus_disable_abort()
        self.assertEqual(self.sim.regs[0x0d11],0)
        self.assertEqual(self.sim.regs[0x0d12],511)
        self.assertEqual(self.writes().count((0x0d12,507)),1)

    async def test_force_selection_ack_loss_still_withdraws(self):
        original=self.driver._write_register
        async def lost(address,value):
            await original(address,value)
            if (address,value)==(0x0d11,1):raise TimeoutError('force ACK lost')
        with patch.object(self.driver,'_write_register',side_effect=lost):
            with self.assertRaises(TimeoutError):await self.driver.release_bus_enable()
        self.assertEqual(self.sim.regs[0x0d11],0)
        self.assertEqual(self.sim.regs[0x0d12],511)
        self.assertNotIn((0x0d12,507),self.writes())

    async def test_manual_takeover_prevents_old_transition_continuing(self):
        from lab.controller import MotionCancelled
        cancelled=False
        def checkpoint():
            if cancelled:raise MotionCancelled('manual takeover')
        async def takeover(*args,**kwargs):
            nonlocal cancelled
            cancelled=True
            self.driver.bus_enable_owned=False
            raise MotionCancelled('manual takeover')
        with patch.object(self.driver,'hold_home_di3',side_effect=takeover):
            with self.assertRaises(MotionCancelled):await self.driver.release_bus_enable(checkpoint)
        self.assertIsNone(self.driver._bus_cleanup_tail)
        self.assertNotIn((0x0d12,511),self.writes())
