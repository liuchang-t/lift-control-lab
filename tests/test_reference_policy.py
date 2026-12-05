import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from lab.reference import ReferenceState, reference_write_reason
from lab.alarms import describe
from lab.model import Config
from lab.service import Service
from lab.transport import Simulator
from lab.registers import CATALOG, polling_policy


class ReferenceEvidenceTests(unittest.TestCase):
    def test_temporary_loss_of_observation_does_not_destroy_reference(self):
        state=ReferenceState()
        state.establish()
        state.require_verification('通信超时')
        self.assertTrue(state.established)
        self.assertFalse(state.trusted)
        revision=state.revision
        self.assertTrue(state.verify(revision))
        self.assertTrue(state.trusted)

    def test_delayed_verification_cannot_restore_reference_after_restart(self):
        state=ReferenceState()
        state.establish()
        state.require_verification('重连核验')
        previous=state.revision
        state.invalidate('驱动器重启，计数归零')
        self.assertFalse(state.verify(previous))
        self.assertFalse(state.verify())
        self.assertFalse(state.established)
        state.establish()
        self.assertTrue(state.trusted)

    def test_general_alarms_do_not_claim_coordinate_loss(self):
        for raw in (0x900,0xE900,0x121,0x6121,0x410,0x430,0xB00,0x730,0x731,0x601,0xE601,0x620,0xFFFF):
            with self.subTest(raw=raw):
                self.assertFalse(describe(raw)['reference_lost'])
        for raw in (0x733,0x735):
            self.assertTrue(describe(raw)['reference_lost'])
        self.assertTrue(describe(0x740)['reference_suspect'])

    def test_manual_control_and_future_home_method_do_not_change_reference(self):
        for address,values in ((0x0D01,[1]),(0x0307,[1]),(0x0D11,[1]),(0x0D12,[507]),
                               (0x0D08,[0]),(0x0D08,[3]),(0x0D08,[64]),(0x0D08,[256]),
                               (0x0D08,[512]),(0x0D14,[0]),(0x0D0B,[17]),(0x1023,[17]),(0x1024,[20000,0])):
            with self.subTest(address=address,values=values):
                self.assertEqual(reference_write_reason(address,values),'')

    def test_di6_configuration_is_visible_with_actual_polling_policy(self):
        rows={row[0]:row for row in CATALOG}
        for address in (0x030C,0x030D):
            self.assertEqual(rows[address][4],'RW')
            self.assertEqual(polling_policy(address)['polling_kind'],'on_demand')

    def test_coordinate_writes_and_home_start_invalidate_at_send(self):
        for address,values in ((0x0D08,[128]),(0x0D14,[1]),(0x0D14,[2]),(0x0D13,[0,1]),
                               (0x0B07,[0,0]),(0x0502,[20000,0]),(0x1010,[1,0])):
            self.assertTrue(reference_write_reason(address,values))
        self.assertEqual(reference_write_reason(0x0502,[10000,0],{0x0502:10000,0x0503:0}),'')


class RuntimeConfigurationReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_settings_keep_established_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            s=Service(Config(mode='sim',state_file=str(root/'state.json')))
            try:
                s.controller.trusted=True
                s.controller.home_status='complete'
                with patch('lab.service.ROOT',root):
                    for update in ({'soft_upper_cm':170},{'poll_s':.3},{'home_speed':22000},
                                   {'home_enable_hold_s':3},{'cm_per_rev':.36}):
                        await s.update_config(update)
                        self.assertTrue(s.controller.trusted,update)
                        self.assertEqual(s.controller.home_status,'complete')
            finally:
                await s.close()


class ReferenceRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.s=Service(Config(mode='sim',state_file=str(self.root/'state.json'),
                              home_enable_hold_s=0,home_disable_hold_s=0))
        self.s.connected=True
        self.s.connection_state='connected'
        self.c=self.s.controller
        self.sim=self.s.transport
        self.sim.inject('physical_cm',5)
        await self.c.arm()
        self.sim.home_attained=True
        await self.c.observe()
        self.c.trusted=True
        self.c.home_status='complete'

    async def asyncTearDown(self):
        await self.s.close()
        self.temp.cleanup()

    async def test_runtime_save_retains_coordinate_fingerprint(self):
        expected=self.c.driver.expected_words[0x1016]
        with patch('lab.service.ROOT',self.root):
            await self.s.update_config({'poll_s':.3})
        self.assertEqual(self.c.driver.expected_words[0x1016],expected)
        self.sim.regs[0x1016]=1 if expected==0 else 0
        await self.c.arm()
        self.assertFalse(self.c.reference.established)

    async def test_plain_read_timeout_then_check_restores_existing_reference(self):
        self.c._stop_wait_error(ConnectionError('read timeout'))
        self.assertTrue(self.c.reference.established)
        self.assertTrue(self.c.reference.pending)
        self.assertFalse(self.c.trusted)
        await self.c.arm()
        self.assertTrue(self.c.trusted)
        self.assertEqual(self.c.home_status,'complete')
        self.assertFalse(any(x['kind']=='home_started' for x in self.s.trace.items))

    async def test_same_real_target_reconnect_verifies_without_home(self):
        # A new network transport observing the same simulated physical drive.
        self.s.config.mode='real'
        physical=self.sim.physical
        regs=dict(self.sim.regs)
        def factory(config,trace):
            sim=Simulator(config,trace)
            sim.regs.update(regs)
            sim.physical=physical
            sim.home_attained=True
            return sim
        with patch('lab.service.TcpTransport',side_effect=factory),patch('asyncio.open_connection',side_effect=AssertionError('hardware forbidden')):
            await self.s.connect({'mode':'real','confirm_real':True})
            ctrl=self.s.controller
            self.assertTrue(ctrl.reference.established)
            await ctrl.arm(hardware_confirmed=True)
            self.assertTrue(ctrl.trusted)
            self.assertEqual(ctrl.home_status,'complete')

    async def test_same_target_reconnect_count_reset_and_lost_completion_requires_home(self):
        self.s.config.mode='real'
        def factory(config,trace):
            sim=Simulator(config,trace)
            sim.physical=0
            sim.home_attained=False
            return sim
        with patch('lab.service.TcpTransport',side_effect=factory),patch('asyncio.open_connection',side_effect=AssertionError('hardware forbidden')):
            await self.s.connect({'mode':'real','confirm_real':True})
            ctrl=self.s.controller
            self.assertFalse(ctrl.reference.established)
            await ctrl.arm(hardware_confirmed=True)
            self.assertFalse(ctrl.trusted)

    async def test_explicit_disconnect_keeps_evidence_for_restart_detection(self):
        self.s.config.mode='real'
        await self.s.disconnect()
        self.assertEqual(self.s.controller.sample,{})
        self.assertTrue(self.s.controller.reference.established)
        def factory(config,trace):
            sim=Simulator(config,trace)
            sim.physical=0
            sim.home_attained=False
            return sim
        with patch('lab.service.TcpTransport',side_effect=factory),patch('asyncio.open_connection',side_effect=AssertionError('hardware forbidden')):
            await self.s.connect({'mode':'real','confirm_real':True})
            self.assertFalse(self.s.controller.reference.established)
            await self.s.controller.arm(hardware_confirmed=True)
            self.assertFalse(self.s.controller.trusted)

    async def test_explicit_disconnect_same_coordinates_recover_without_home(self):
        self.s.config.mode='real'
        physical=self.sim.physical
        regs=dict(self.sim.regs)
        await self.s.disconnect()
        def factory(config,trace):
            sim=Simulator(config,trace)
            sim.physical=physical
            sim.home_attained=True
            sim.regs.update(regs)
            return sim
        with patch('lab.service.TcpTransport',side_effect=factory),patch('asyncio.open_connection',side_effect=AssertionError('hardware forbidden')):
            await self.s.connect({'mode':'real','confirm_real':True})
            await self.s.controller.arm(hardware_confirmed=True)
            self.assertTrue(self.s.controller.trusted)

    async def test_drive_reset_evidence_does_not_require_tcp_reconnect(self):
        epoch=self.sim.epoch
        self.sim.counter_offset=-self.sim.physical
        self.sim.home_attained=False
        await self.c.observe()
        self.assertEqual(self.sim.epoch,epoch)
        self.assertFalse(self.c.reference.established)
        await self.c.arm()
        self.assertFalse(self.c.trusted)

    async def test_transport_reset_with_zero_count_does_not_become_successful_home(self):
        self.sim.inject('power_cycle')
        await self.c.observe()
        self.assertFalse(self.c.reference.established)
        await self.c.arm()
        self.assertFalse(self.c.trusted)
