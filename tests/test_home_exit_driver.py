import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from lab.driver import Driver, StopNotSettled
from lab.model import Config, LabError
from lab.transport import Simulator, Trace


class HomeExitDriverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config=Config(mode='sim',home_enable_hold_s=0,home_disable_hold_s=0,stop_timeout_s=.03)
        self.trace=Trace()
        self.sim=Simulator(self.config,self.trace)
        self.driver=Driver(self.config,self.sim)
        self.sim.regs[0x1003]=6
        self.sim.regs[0x0307]=1
        self.driver.home_enable_owned=True

    def frames(self):
        return [bytes.fromhex(item['frame']) for item in self.trace.items if item['kind']=='tx']

    def writes(self):
        return [(int.from_bytes(f[2:4],'big'),int.from_bytes(f[4:6],'big'))
                for f in self.frames() if f[1] in (6,16)]

    async def test_termination_sequence_reads_each_write_before_next_and_never_resets_alarm(self):
        self.sim.regs[0x0B22]=0xE601
        with patch.object(self.driver,'sample',side_effect=AssertionError('full status read')):
            self.assertTrue(await self.driver.terminate_home())
        self.assertEqual(self.writes(),[(0x0307,0),(0x0D11,1),(0x0D12,475),
                         (0x0D12,511),(0x102A,2),(0x1003,3),(0x0D11,0)])
        frames=self.frames()
        for i,frame in enumerate(frames):
            if frame[1] in (6,16):
                following=frames[i+1]
                self.assertEqual(following[1],3)
                self.assertEqual(following[2:4],frame[2:4])
        self.assertTrue(self.driver.home_exit_complete)
        self.assertFalse(self.driver.home_exit_in_progress)
        self.assertEqual(self.sim.regs[0x1003],3)
        self.assertEqual(self.sim.regs[0x0D11],0)
        self.assertEqual(self.sim.regs[0x0D12],511)
        self.assertNotIn(0x0D01,[a for a,v in self.writes()])
        count=len(frames)
        await self.driver.terminate_home()
        self.assertEqual(len(self.frames()),count)

    async def test_motion_during_475_does_not_prevent_511_or_mode_exit(self):
        self.config.home_enable_hold_s=.02
        moving=dict(speed_rpm=120,position_feedback=1000,alarm_code=0)
        with patch.object(self.driver,'read_stop_feedback',new=AsyncMock(return_value=moving)):
            await self.driver.terminate_home()
        self.assertIn((0x0D12,511),self.writes())
        self.assertTrue(self.driver.home_exit_complete)
        observed=[x for x in self.trace.items if x['kind']=='home_exit_feedback']
        self.assertTrue(any(x['given']==475 and x['speed_rpm']==120 for x in observed))

    async def test_lost_475_reply_withdraws_and_retry_does_not_repeat_enable_edge(self):
        original=self.driver._write_register
        async def lost(address,value):
            await original(address,value)
            if (address,value)==(0x0D12,475):
                raise TimeoutError('475 reply lost after applied')
        with patch.object(self.driver,'_write_register',side_effect=lost):
            with self.assertRaises(TimeoutError):
                await self.driver.terminate_home()
        self.assertEqual(self.sim.regs[0x0D12],511)
        self.assertEqual(self.sim.regs[0x0D11],0)
        self.assertTrue(self.driver.home_exit_in_progress)
        await self.driver.terminate_home()
        self.assertEqual(self.writes().count((0x0D12,475)),1)
        self.assertTrue(self.driver.home_exit_complete)

    async def test_failed_511_still_attempts_force_exit_and_retry_only_withdraws(self):
        original=self.driver._write_register
        async def fail(address,value):
            if (address,value)==(0x0D12,511):
                raise TimeoutError('511 unavailable')
            return await original(address,value)
        with patch.object(self.driver,'_write_register',side_effect=fail):
            with self.assertRaises(TimeoutError):
                await self.driver.terminate_home()
        self.assertEqual(self.sim.regs[0x0D11],0)
        self.assertEqual(self.driver.home_exit_stage,'withdraw')
        await self.driver.terminate_home()
        self.assertEqual(self.writes().count((0x0D12,475)),1)
        self.assertTrue(self.driver.home_exit_complete)

    async def test_di6_mismatch_times_out_then_withdraws_without_mode_success(self):
        original=self.driver._read_words
        async def bad_di(address,count):
            values=await original(address,count)
            if address==0x0B03 and self.sim.regs[0x0D12]==475:
                return [values[0]|32]
            return values
        with patch.object(self.driver,'_read_words',side_effect=bad_di):
            with self.assertRaises(LabError):
                await self.driver.terminate_home()
        self.assertEqual(self.sim.regs[0x0D11],0)
        self.assertEqual(self.sim.regs[0x0D12],511)
        self.assertFalse(self.driver.home_exit_complete)
        self.assertEqual(self.sim.regs[0x1003],6)

    async def test_manual_takeover_checkpoint_prevents_old_withdrawal_writes(self):
        cancelled=False
        original=self.driver._write_register
        def checkpoint():
            if cancelled:
                raise LabError('manual takeover')
        async def takeover(address,value):
            nonlocal cancelled
            await original(address,value)
            if (address,value)==(0x0D12,475):
                cancelled=True
                self.driver.cancel_home_exit()
        with patch.object(self.driver,'_write_register',side_effect=takeover):
            with self.assertRaises(LabError):
                await self.driver.terminate_home(checkpoint)
        self.assertEqual(self.writes()[-1],(0x0D12,475))
        self.assertFalse(self.driver.home_exit_in_progress)
        self.assertFalse(self.driver.home_exit_complete)

    async def test_fresh_stationary_pair_is_reused_and_stale_pair_is_resampled(self):
        stopped=dict(speed_rpm=0,position_feedback=0,alarm_code=0)
        pair=(stopped,stopped,stopped)
        with patch.object(self.driver,'read_stop_feedback',new=AsyncMock(return_value=stopped)) as read:
            result=await self.driver.stop_feedback_window(lambda:None,(pair,time.monotonic()))
            self.assertEqual(result,pair)
            read.assert_not_awaited()
            await self.driver.stop_feedback_window(lambda:None,(pair,time.monotonic()-100))
            self.assertEqual(read.await_count,3)

    async def test_independent_normal_disable_still_checks_stationary_before_force(self):
        moving=[dict(speed_rpm=0,position_feedback=p,alarm_code=0) for p in (1000,1050,1000)]
        with patch.object(self.driver,'read_stop_feedback',new=AsyncMock(side_effect=moving)):
            with self.assertRaises(StopNotSettled):
                await self.driver.release_bus_enable()
        self.assertFalse(self.writes())

    async def test_normal_disable_keeps_verified_write_order(self):
        with patch.object(self.driver,'sample',side_effect=AssertionError('full status read')):
            await self.driver.release_bus_enable()
        self.assertEqual(self.writes(),[(0x0D08,0),(0x0307,0),(0x0D11,1),
                                       (0x0D12,507),(0x0D12,511),(0x0D11,0)])

    async def test_task_cancel_with_valid_intent_withdraws_force_without_repeating_475(self):
        entered=asyncio.Event()
        async def waiting(given,checkpoint):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(self.driver,'_hold_home_exit_given',side_effect=waiting):
            task=asyncio.create_task(self.driver.terminate_home())
            await asyncio.wait_for(entered.wait(),1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.sim.regs[0x0D12],511)
        self.assertEqual(self.sim.regs[0x0D11],0)
        self.assertEqual(self.writes().count((0x0D12,475)),1)
        self.assertEqual(self.driver.home_exit_stage,'pv_zero')
        await self.driver.terminate_home()
        self.assertTrue(self.driver.home_exit_complete)
        self.assertEqual(self.writes().count((0x0D12,475)),1)

    async def test_task_cancel_after_manual_takeover_cannot_send_old_withdrawal(self):
        entered=asyncio.Event()
        manual=False
        def checkpoint():
            if manual:
                raise LabError('manual owns the bus')
        async def waiting(given,checkpoint):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(self.driver,'_hold_home_exit_given',side_effect=waiting):
            task=asyncio.create_task(self.driver.terminate_home(checkpoint))
            await asyncio.wait_for(entered.wait(),1)
            manual=True
            self.driver.cancel_home_exit()
            task.cancel()
            with self.assertRaisesRegex(LabError,'manual owns'):
                await task
        self.assertEqual(self.writes()[-1],(0x0D12,475))
        self.assertFalse(self.driver.home_exit_in_progress)
