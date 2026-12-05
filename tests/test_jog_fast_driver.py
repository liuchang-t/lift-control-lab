import unittest
from unittest.mock import patch

from lab.driver import Driver
from lab.model import Config, LabError
from lab.transport import Simulator, Trace


class JogFastDriverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = Config(mode='sim')
        self.trace = Trace()
        self.transport = Simulator(self.config, self.trace)
        self.driver = Driver(self.config, self.transport)

    def frames(self):
        return [bytes.fromhex(item['frame']) for item in self.trace.items if item['kind'] == 'tx']

    async def test_start_without_status_sweep_or_driver_alarm_gate(self):
        self.transport.regs[0x0B22] = 0xE620
        self.transport.regs[0x0B03] = 0
        with patch.object(self.driver, 'sample', side_effect=AssertionError('full status read')):
            await self.driver.start_jog(3000, 'up', lambda: None)
        reads = [(int.from_bytes(f[2:4], 'big'), int.from_bytes(f[4:6], 'big'))
                 for f in self.frames() if f[1] == 3]
        self.assertEqual(reads, [(0x0D11, 1), (0x0D0B, 1)])
        self.assertEqual(self.frames()[-1][2:6], bytes.fromhex('0d 0b 00 11'))

    async def test_each_press_uses_current_jog_register_not_historical_ack(self):
        for current, expected in ((0, [1, 17]), (1, [17]), (0, [1, 17])):
            self.transport.regs[0x0D0B] = current
            self.trace.clear()
            await self.driver.start_jog(3000, 'up', lambda: None)
            values = [int.from_bytes(f[4:6], 'big') for f in self.frames()
                      if f[1] == 6 and f[2:4] == bytes.fromhex('0d 0b')]
            self.assertEqual(values, expected)

    async def test_cancel_checkpoint_prevents_direction_after_enable(self):
        def checkpoint():
            if self.driver.jog_enable_epoch is not None:
                raise LabError('released')
        with self.assertRaises(LabError):
            await self.driver.start_jog(3000, 'up', checkpoint)
        self.assertFalse(any(f[1:6] == bytes.fromhex('06 0d 0b 00 11') for f in self.frames()))

    async def test_force_di_exit_is_read_back_before_direction(self):
        self.transport.regs[0x0D11] = 1
        await self.driver.start_jog(3000, 'down', lambda: None)
        frames = self.frames()
        exit_index = next(i for i, f in enumerate(frames) if f[1:6] == bytes.fromhex('06 0d 11 00 00'))
        self.assertEqual(frames[exit_index+1][1:6], bytes.fromhex('03 0d 11 00 01'))
        self.assertEqual(frames[-1][1:6], bytes.fromhex('06 0d 0b 00 21'))

    async def test_renew_does_not_depend_on_monitor_cache_freshness(self):
        self.driver.force_observed = None
        await self.driver.renew_jog('up', lambda: None)
        self.assertEqual(len(self.frames()), 1)
        self.assertEqual(self.frames()[0][1:6], bytes.fromhex('06 0d 0b 00 11'))

    async def test_samples_reuse_static_input_reads_and_do_not_poll_jog_command(self):
        await self.driver.sample()
        self.trace.clear()
        await self.driver.sample()
        addresses = [int.from_bytes(f[2:4], 'big') for f in self.frames() if f[1] == 3]
        self.assertNotIn(0x0D0B, addresses)
        self.assertFalse(set(addresses) & set(range(0x0306, 0x030E)))

    async def test_manual_write_invalidates_static_config_until_actual_read(self):
        await self.driver.sample()
        await self.driver.wire.write_register(0x0307, 1)
        self.trace.clear()
        sample = await self.driver.sample()
        self.assertEqual(sample['di3_logic'], 1)
        self.assertTrue(any(f[1:6] == bytes.fromhex('03 03 06 00 08') for f in self.frames()))

    async def test_pp_refresh_covers_all_required_motion_parameters(self):
        self.driver.force_observed = dict(selection=0, given=511, di3=1,
                                         at=__import__('time').monotonic(), epoch=self.transport.epoch)
        await self.driver.check_active_parameters('pp', lambda: None)
        self.assertTrue(any(f[1:6] == bytes.fromhex('03 10 17 00 0a') for f in self.frames()))
