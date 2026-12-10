import asyncio
import time
import unittest
from unittest.mock import patch

from lab.driver import Driver, HomeFaultDeferred
from lab.model import Config, LabError
from lab.transport import Simulator, Trace


class CleanupReadSharingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = Config(mode='sim', home_enable_hold_s=0, home_disable_hold_s=0)
        self.trace = Trace()
        self.sim = Simulator(self.config, self.trace)
        self.driver = Driver(self.config, self.sim)
        self.driver.bus_enable_owned = True
        self.driver._bus_cleanup_tail = (self.sim.epoch, 'hold')

    def reads(self, address):
        frames = [bytes.fromhex(x['frame']) for x in self.trace.items if x['kind'] == 'tx']
        return [int.from_bytes(f[4:6], 'big') for f in frames
                if f[1] == 3 and int.from_bytes(f[2:4], 'big') == address]

    async def test_concurrent_di_consumers_share_one_actual_read(self):
        values = await asyncio.gather(*(self.driver._read_words(0x0B03, 1) for _ in range(3)))
        self.assertEqual(values, [values[0]] * 3)
        self.assertEqual(self.reads(0x0B03), [1])
        await asyncio.sleep(.04)
        await self.driver._read_words(0x0B03, 1)
        self.assertEqual(self.reads(0x0B03), [1, 1])

    async def test_write_and_connection_changes_require_new_di_read(self):
        await self.driver._read_words(0x0B03, 1)
        await self.driver._write_register(0x0D11, 1)
        await self.driver._write_register(0x0D12, 507)
        self.assertEqual((await self.driver._read_words(0x0B03, 1))[0] & 4, 0)
        await self.driver._write_register(0x0D12, 511)
        self.assertEqual((await self.driver._read_words(0x0B03, 1))[0] & 4, 4)
        self.sim.epoch += 1
        await self.driver._read_words(0x0B03, 1)
        self.assertEqual(len(self.reads(0x0B03)), 4)

    async def test_attempted_write_without_response_invalidates_shared_read(self):
        await self.driver._read_words(0x0B03, 1)
        self.sim.faults['offline'] = True
        with self.assertRaises(TimeoutError):
            await self.driver.wire.write_register(0x0D11, 1)
        self.sim.faults['offline'] = False
        await self.driver._read_words(0x0B03, 1)
        self.assertEqual(len(self.reads(0x0B03)), 2)

    async def test_normal_operation_does_not_cache_di(self):
        self.driver.bus_enable_owned = False
        await self.driver._read_words(0x0B03, 1)
        await self.driver._read_words(0x0B03, 1)
        self.assertEqual(len(self.reads(0x0B03)), 2)

    async def test_burst_does_not_wait_on_excluded_reader_lock(self):
        lock = self.driver.shared_reads.locks.setdefault((0x0B03, 1), asyncio.Lock())
        await lock.acquire()
        try:
            async with self.sim.lock.burst():
                # wait_for creates a different task, so timeout the entire test
                # externally rather than changing the burst owner here.
                await self.driver._read_words(0x0B03, 1)
        finally:
            lock.release()
        self.assertEqual(self.reads(0x0B03), [1])

    async def test_final_feedback_has_three_distinct_reads_shared_with_background(self):
        original = self.driver.read_stop_feedback
        observed = []
        async def sample():
            result = await original()
            # The background consumer does not inherit the final verifier's
            # requirement for a new frame.
            from lab.shared_reads import fresh_feedback
            token = fresh_feedback.set(False)
            try:
                task = asyncio.create_task(self.driver.wire.read_registers(0x0B22, 1))
            finally:
                fresh_feedback.reset(token)
            observed.append(await task)
            return result
        with patch.object(self.driver, 'read_stop_feedback', side_effect=sample):
            first, middle, second = await self.driver.stop_feedback_window(lambda: None)
        self.assertEqual(first, second)
        for address in (0x0B00, 0x0B07, 0x0B22):
            self.assertEqual(len(self.reads(address)), 3)
        self.assertEqual(len(observed), 3)

    async def test_exit_uses_one_actual_combined_readback(self):
        self.driver._bus_cleanup_tail = (self.sim.epoch, 'exit')
        self.sim.regs[0x0D11] = 1
        self.sim.regs[0x0D12] = 511
        self.assertTrue(await self.driver._finish_bus_disable(lambda: None))
        self.assertEqual(self.reads(0x0D11), [2])
        self.assertEqual(len(self.reads(0x0B00)), 1)
        self.assertEqual(len(self.reads(0x0B07)), 1)

    async def test_combined_readback_checks_both_words(self):
        self.driver._bus_cleanup_tail = (self.sim.epoch, 'exit')
        original = self.driver._read_words
        async def wrong(address, count):
            values = await original(address, count)
            return [0, 507] if (address, count) == (0x0D11, 2) else values
        with patch.object(self.driver, '_read_words', side_effect=wrong):
            with self.assertRaises(LabError):
                await self.driver._finish_bus_disable(lambda: None)
        self.assertEqual(self.reads(0x0B00), [])

    async def test_hold_deadline_does_not_start_remainder_of_diagnostic_round(self):
        self.config.home_disable_hold_s = .03
        original = self.driver._read_words
        async def slow(address, count):
            values = await original(address, count)
            if address == 0x0B22:
                await asyncio.sleep(.04)
            return values
        started = time.monotonic()
        with patch.object(self.driver, '_read_words', side_effect=slow):
            await self.driver.hold_home_di3(511, lambda: None)
        self.assertGreaterEqual(time.monotonic()-started, .03)
        self.assertEqual(self.reads(0x0D11), [])
        self.assertEqual(self.reads(0x0B00), [])

    async def test_alarm_received_at_deadline_is_not_ignored(self):
        self.config.home_disable_hold_s = .01
        async def fault(address, count):
            await asyncio.sleep(.02)
            return [0xE601]
        with patch.object(self.driver, '_read_words', side_effect=fault):
            with self.assertRaises(HomeFaultDeferred):
                await self.driver.hold_home_di3(511, lambda: None)

    async def test_home_exit_deadline_skips_optional_feedback(self):
        self.config.home_disable_hold_s = .01
        self.sim.regs[0x0D11] = 1
        self.sim.regs[0x0D12] = 511
        original = self.driver.read_force_inputs
        async def slow():
            result = await original()
            await asyncio.sleep(.02)
            return result
        with patch.object(self.driver, 'read_force_inputs', side_effect=slow):
            await self.driver._hold_home_exit_given(511, lambda: None)
        self.assertEqual(self.reads(0x0B00), [])
        self.assertEqual(self.reads(0x0B07), [])

    async def test_mandatory_readback_failure_at_deadline_is_not_ignored(self):
        self.config.home_disable_hold_s = .01
        async def failed():
            await asyncio.sleep(.02)
            raise TimeoutError('actual read failed')
        with patch.object(self.driver, 'read_force_inputs', side_effect=failed):
            with self.assertRaises(TimeoutError):
                await self.driver.hold_home_di3(511, lambda: None, allow_fault_clear=True)

    async def test_stationary_retry_rechecks_given_instead_of_old_confirmation(self):
        from lab.driver import StopNotSettled
        self.driver._bus_cleanup_tail = (self.sim.epoch, 'exit')
        self.sim.regs[0x0D11] = 1
        self.sim.regs[0x0D12] = 511
        with patch.object(self.driver, 'read_stop_feedback', side_effect=TimeoutError('final read lost')):
            with self.assertRaises(TimeoutError):
                await self.driver._finish_bus_disable(lambda: None)
        # An external writer is not represented by this connection's write counter.
        self.sim.regs[0x0D12] = 507
        with self.assertRaises(LabError):
            await self.driver._finish_bus_disable(lambda: None)
        self.assertEqual(self.reads(0x0D11), [2, 2])
