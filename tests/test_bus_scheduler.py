import asyncio
import unittest
from unittest.mock import patch

from baseline.lift_modbus import build_read_holding_registers, build_write_single_register
from lab.driver import Driver
from lab.model import Config, LabError
from lab.transport import Simulator, Trace


class BusSchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = Simulator(Config(mode='sim'), Trace())
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def settle(self):
        # Let every queued coroutine reach its next synchronization point.
        for _ in range(4):
            await asyncio.sleep(0)

    async def read(self, address):
        return await self.transport.transaction(build_read_holding_registers(1,address,1),7)

    async def stop(self, address=0x0D08, value=256):
        return await self.transport.transaction(build_write_single_register(1,address,value),8)

    async def test_stop_overtakes_queued_poll_only_after_current_response(self):
        entered, release = asyncio.Event(), asyncio.Event()
        order = []
        original = self.transport._exchange
        async def exchange(request, length):
            address = int.from_bytes(request[2:4],'big')
            order.append(('begin',address))
            if address == 0x0B00:
                entered.set()
                await release.wait()
            response = await original(request,length)
            order.append(('end',address))
            return response
        with patch.object(self.transport,'_exchange',side_effect=exchange):
            current = self.spawn(self.read(0x0B00))
            await asyncio.wait_for(entered.wait(),1)
            poll = self.spawn(self.read(0x0B03))
            await self.settle()
            stop = self.spawn(self.stop())
            await self.settle()
            self.assertEqual(order,[('begin',0x0B00)])
            release.set()
            await asyncio.wait_for(asyncio.gather(current,poll,stop),1)
        self.assertEqual(order,[('begin',0x0B00),('end',0x0B00),
                                ('begin',0x0D08),('end',0x0D08),
                                ('begin',0x0B03),('end',0x0B03)])

    async def test_burst_excludes_poll_but_allows_stop_between_frames(self):
        first, resume = asyncio.Event(), asyncio.Event()
        order = []
        original = self.transport._exchange
        async def exchange(request,length):
            order.append(int.from_bytes(request[2:4],'big'))
            return await original(request,length)
        async def burst():
            async with self.transport.lock.burst():
                await self.read(0x0D11)
                first.set()
                await resume.wait()
                await self.read(0x0D0B)
        with patch.object(self.transport,'_exchange',side_effect=exchange):
            owner = self.spawn(burst())
            await asyncio.wait_for(first.wait(),1)
            poll = self.spawn(self.read(0x0B03))
            await self.settle()
            stop = self.spawn(self.stop())
            await asyncio.wait_for(stop,1)
            self.assertFalse(poll.done())
            self.assertEqual(order,[0x0D11,0x0D08])
            resume.set()
            await asyncio.wait_for(asyncio.gather(owner,poll),1)
        self.assertEqual(order,[0x0D11,0x0D08,0x0D0B,0x0B03])

    async def test_all_stop_control_values_preempt_burst(self):
        for address,value in ((0x0D08,0),(0x0D08,256),(0x0D08,512),
                              (0x0D0B,1),(0x0D0B,65)):
            async with self.transport.lock.burst():
                stopped = self.spawn(self.stop(address,value))
                await asyncio.wait_for(stopped,1)

    async def test_stop_cancels_old_jog_before_direction_is_sent(self):
        driver = Driver(self.transport.config,self.transport)
        entered,release = asyncio.Event(),asyncio.Event()
        cancelled = False
        original = self.transport._exchange
        async def exchange(request,length):
            if request[1] == 3 and request[2:4] == bytes.fromhex('0d 11'):
                entered.set()
                await release.wait()
            return await original(request,length)
        def checkpoint():
            if cancelled:
                raise LabError('released')
        with patch.object(self.transport,'_exchange',side_effect=exchange):
            start = self.spawn(driver.start_jog(3000,'up',checkpoint))
            await asyncio.wait_for(entered.wait(),1)
            poll = self.spawn(self.read(0x0B03))
            cancelled = True
            stop = self.spawn(self.stop(0x0D0B,1))
            await self.settle()
            release.set()
            with self.assertRaises(LabError):
                await asyncio.wait_for(start,1)
            await asyncio.wait_for(asyncio.gather(poll,stop),1)
        frames = [bytes.fromhex(x['frame']) for x in self.transport.trace.items if x['kind']=='tx']
        self.assertFalse(any(f[1:6] == bytes.fromhex('06 0d 0b 00 11') for f in frames))
        self.assertFalse(self.transport.lock.locked())

    async def test_cancelled_burst_owner_releases_waiting_poll(self):
        entered = asyncio.Event()
        async def owner():
            async with self.transport.lock.burst():
                entered.set()
                await asyncio.Event().wait()
        burst = self.spawn(owner())
        await asyncio.wait_for(entered.wait(),1)
        poll = self.spawn(self.read(0x0B03))
        await self.settle()
        self.assertFalse(poll.done())
        burst.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await burst
        await asyncio.wait_for(poll,1)
        self.assertFalse(self.transport.lock.locked())

    async def test_cancelled_queued_request_does_not_block_followers(self):
        await self.transport.lock.acquire()
        cancelled = self.spawn(self.read(0x0B00))
        following = self.spawn(self.read(0x0B03))
        await self.settle()
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        self.transport.lock.release()
        await asyncio.wait_for(following,1)
        self.assertFalse(self.transport.lock.locked())

    async def test_exchange_failure_releases_burst_and_transaction(self):
        with self.assertRaises(TimeoutError):
            async with self.transport.lock.burst():
                self.transport.faults['offline'] = True
                await self.read(0x0B00)
        self.transport.faults['offline'] = False
        await asyncio.wait_for(self.read(0x0B03),1)
        self.assertFalse(self.transport.lock.locked())

    async def test_cancellation_after_slot_grant_releases_it_for_next_request(self):
        await self.transport.lock.acquire()
        granted = self.spawn(self.read(0x0B00))
        following = self.spawn(self.read(0x0B03))
        await self.settle()
        self.transport.lock.release()
        # Cancel after the scheduler granted the slot, before the waiter resumes.
        granted.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await granted
        await asyncio.wait_for(following,1)
        self.assertFalse(self.transport.lock.locked())

    async def test_cancelled_queued_burst_does_not_steal_or_leak_owner(self):
        entered,resume = asyncio.Event(),asyncio.Event()
        async def first():
            async with self.transport.lock.burst():
                entered.set()
                await resume.wait()
                await self.read(0x0D11)
        async def second():
            async with self.transport.lock.burst():
                await self.read(0x0D0B)
        owner = self.spawn(first())
        await asyncio.wait_for(entered.wait(),1)
        queued = self.spawn(second())
        poll = self.spawn(self.read(0x0B03))
        await self.settle()
        queued.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued
        self.assertFalse(poll.done())
        resume.set()
        await asyncio.wait_for(asyncio.gather(owner,poll),1)
        async with self.transport.lock.burst():
            await self.read(0x0D0B)
        self.assertFalse(self.transport.lock.locked())

    async def test_stop_reorders_granted_poll_before_exchange_has_started(self):
        order = []
        original = self.transport._exchange
        async def exchange(request,length):
            order.append(int.from_bytes(request[2:4],'big'))
            return await original(request,length)
        with patch.object(self.transport,'_exchange',side_effect=exchange):
            await self.transport.lock.acquire()
            poll = self.spawn(self.read(0x0B03))
            await self.settle()
            self.transport.lock.release()
            # _wake has granted poll, but its coroutine has not resumed. Enter
            # stop directly without yielding first: neither frame is in flight.
            await self.stop()
            await asyncio.wait_for(poll,1)
        self.assertEqual(order,[0x0D08,0x0B03])


    async def test_diagnostic_read_yields_to_control_and_stop(self):
        from lab.bus_scheduler import bus_priority
        await self.transport.lock.acquire()
        async def diagnostic():
            token=bus_priority.set(12)
            try:return await self.read(0x0B02)
            finally:bus_priority.reset(token)
        slow=self.spawn(diagnostic())
        await self.settle()
        control=self.spawn(self.read(0x0D12))
        stop=self.spawn(self.stop())
        await self.settle()
        self.transport.lock.release()
        await asyncio.wait_for(asyncio.gather(slow,control,stop),1)
        tx=[bytes.fromhex(x['frame']) for x in self.transport.trace.items if x['kind']=='tx']
        self.assertEqual([int.from_bytes(f[2:4],'big') for f in tx],[0x0D08,0x0D12,0x0B02])



    async def test_stop_feedback_precedes_normal_poll_but_follows_stop_write_and_di(self):
        from lab.bus_scheduler import bus_priority
        await self.transport.lock.acquire()
        async def diagnostic():
            token=bus_priority.set(12)
            try:return await self.read(0x0B02)
            finally:bus_priority.reset(token)
        normal=self.spawn(self.read(0x0B00))
        sampling=self.spawn(diagnostic())
        di=self.spawn(self.read(0x0B03))
        write=self.spawn(self.stop(0x0D12,511))
        stop=self.spawn(self.stop())
        await self.settle()
        self.transport.lock.release()
        await asyncio.wait_for(asyncio.gather(normal,sampling,di,write,stop),1)
        frames=[bytes.fromhex(x['frame']) for x in self.transport.trace.items if x['kind']=='tx']
        self.assertEqual([int.from_bytes(f[2:4],'big') for f in frames],[0x0D08,0x0D12,0x0B03,0x0B02,0x0B00])


class FakeRtuStream:
    def __init__(self):
        self.buffer = bytearray()
        self.frames = []
        self.closed = False
        self.block_stop = False
        self.stop_reading = asyncio.Event()
        self.release_stop = asyncio.Event()

    def write(self, request):
        from baseline.lift_modbus import append_crc
        self.frames.append(request)
        if request[1] == 3:
            self.buffer.extend(append_crc(bytes.fromhex('01 03 02 00 00')))
        else:
            self.buffer.extend(request)

    async def drain(self):
        pass

    async def readexactly(self, length):
        if self.block_stop and self.frames[-1][1] == 6:
            self.stop_reading.set()
            await self.release_stop.wait()
        if self.closed:
            raise ConnectionError('fake socket closed')
        result = bytes(self.buffer[:length])
        del self.buffer[:length]
        return result

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class TcpBusSchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from lab.transport import TcpTransport
        self.transport = TcpTransport(Config(mode='sim',timeout=1),Trace())
        self.stream = FakeRtuStream()
        self.transport.reader = self.transport.writer = self.stream
        self.tasks = []

    async def asyncTearDown(self):
        self.stream.release_stop.set()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    async def read(self):
        return await self.transport.transaction(build_read_holding_registers(1,0x0B03,1),7)

    async def stop(self):
        return await self.transport.transaction(build_write_single_register(1,0x0D08,256),8)

    async def settle(self):
        for _ in range(4):
            await asyncio.sleep(0)

    async def test_tcp_child_requeues_poll_before_writer_write(self):
        entered,resume = asyncio.Event(),asyncio.Event()
        original = self.transport._exchange
        async def exchange(request,length,before_send=None):
            if request[1] == 3:
                entered.set()
                await resume.wait()
            return await original(request,length,before_send)
        with patch.object(self.transport,'_exchange',side_effect=exchange):
            poll = self.spawn(self.read())
            await asyncio.wait_for(entered.wait(),1)
            stop = self.spawn(self.stop())
            await self.settle()
            self.assertEqual(self.stream.frames,[])
            resume.set()
            await asyncio.wait_for(asyncio.gather(poll,stop),1)
        self.assertEqual([int.from_bytes(f[2:4],'big') for f in self.stream.frames],
                         [0x0D08,0x0B03])
        self.assertFalse(self.transport.lock.locked())

    async def test_cancel_requeued_poll_preserves_active_stop_socket_and_slot(self):
        entered,resume = asyncio.Event(),asyncio.Event()
        original = self.transport._exchange
        self.stream.block_stop = True
        async def exchange(request,length,before_send=None):
            if request[1] == 3:
                entered.set()
                await resume.wait()
            return await original(request,length,before_send)
        with patch.object(self.transport,'_exchange',side_effect=exchange):
            poll = self.spawn(self.read())
            await asyncio.wait_for(entered.wait(),1)
            stop = self.spawn(self.stop())
            await self.settle()
            resume.set()
            await asyncio.wait_for(self.stream.stop_reading.wait(),1)
            poll.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await poll
            self.assertTrue(self.transport.lock.locked())
            self.assertFalse(self.stream.closed)
            self.stream.release_stop.set()
            await asyncio.wait_for(stop,1)
        self.assertFalse(self.transport.lock.locked())
        self.assertEqual(len(self.stream.frames),1)
        self.assertEqual(self.stream.frames[0][1:6],bytes.fromhex('06 0d 08 01 00'))

    async def test_diagnostic_cancel_before_frame_keeps_connection(self):
        from lab.bus_scheduler import DiagnosticReadCancelled
        calls=0
        def guard():
            nonlocal calls
            calls+=1
            if calls==2:raise DiagnosticReadCancelled('measurement superseded')
        with self.assertRaises(DiagnosticReadCancelled):
            await self.transport.transaction(build_read_holding_registers(1,0x0B02,1),7,before_send=guard)
        self.assertEqual(self.stream.frames,[])
        self.assertFalse(self.stream.closed)
        self.assertIs(self.transport.writer,self.stream)
