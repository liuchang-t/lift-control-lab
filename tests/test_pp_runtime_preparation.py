import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from lab.model import Config, LabError
from lab.service import Service
from lab.driver import ParameterChanged


class PpRuntimePreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',home_enable_hold_s=0,home_disable_hold_s=0,
                              pp_acceleration_cm_s2=3,pp_deceleration_cm_s2=2,
                              pp_emergency_deceleration_cm_s2=4,
                              state_file=str(Path(self.tmp.name)/'state.json')))
        self.c=self.s.controller;self.d=self.c.driver;self.sim=self.s.transport
        self.sim.inject('physical_cm',.1)
        await self.c.reread();await self.c.observe();self.c.trusted=True
        self.s.trace.clear()

    async def asyncTearDown(self):
        await self.s.close();self.tmp.cleanup()

    def set32(self,address,value):
        self.sim.regs[address]=value&65535
        self.sim.regs[address+1]=(value>>16)&65535

    def frames(self):
        return [bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind']=='tx']

    def change_runtime(self):
        for a,v in ((0x1019,100000),(0x101b,10000),(0x101d,11000),(0x101f,12000)):
            # Deliberately retain a different historical expectation.
            self.d.expected_words[a]=1234;self.d.expected_words[a+1]=0
            self.set32(a,v)

    async def start_pp(self):
        await self.c.command(dict(action='goto',target_cm=8))
        self.assertEqual(self.c.state,'MOVING')
        self.assertEqual(self.sim.motion,'pp')

    def assert_profile_readbacks(self):
        desired={0x1019:self.c.applied_speed,
                 0x101b:self.s.config.acceleration_pr(3),
                 0x101d:self.s.config.acceleration_pr(2),
                 0x101f:self.s.config.acceleration_pr(4)}
        fs=self.frames()
        start=next(i for i,f in enumerate(fs) if f[1:6]==bytes.fromhex('06 0d 08 00 03'))
        for a,v in desired.items():
            self.assertEqual(self.sim.regs[a]|self.sim.regs[a+1]<<16,v)
            self.assertEqual(self.d.expected_words[a]|self.d.expected_words[a+1]<<16,v)
            writes=[i for i,f in enumerate(fs[:start]) if f[1]==16 and int.from_bytes(f[2:4],'big')==a]
            self.assertEqual(len(writes),1)
            read=fs[writes[0]+1]
            self.assertEqual(read[1:6],bytes([3,a>>8,a&255,0,2]))

    async def test_changed_historical_runtime_is_replaced_and_read_back_before_start(self):
        self.change_runtime()
        await self.start_pp()
        self.assert_profile_readbacks()

    async def test_communication_recovery_and_successful_home_keep_old_pp_baseline_without_blocking(self):
        self.change_runtime()
        self.sim.epoch+=1
        await self.c.observe()
        self.assertTrue(self.c.reference.pending)
        # Public observation recovers communication, then HOME establishes a
        # fresh coordinate without refreshing unrelated historical PP settings.
        self.c.reference.invalidate('模拟驱动器重启，必须重新回零')
        await self.c.command(dict(action='home',confirm_homing=True))
        deadline=time.monotonic()+3
        while time.monotonic()<deadline and self.c.home_status!='complete':
            sample=await self.c.observe();await self.c._monitor_home(sample)
            await asyncio.sleep(.01)
        self.assertEqual(self.c.home_status,'complete')
        await self.c._confirm_stop()
        self.assertTrue(self.c.trusted)
        self.assertEqual(self.d.expected_words[0x1019],1234)
        self.s.trace.clear()
        await self.start_pp()
        self.assert_profile_readbacks()

    async def test_unconfigured_ramps_use_current_values_for_active_checks(self):
        self.change_runtime()
        self.s.config.pp_acceleration_cm_s2=None
        self.s.config.pp_deceleration_cm_s2=None
        self.s.config.pp_emergency_deceleration_cm_s2=None
        await self.start_pp()
        for a,v in ((0x101b,10000),(0x101d,11000),(0x101f,12000)):
            self.assertEqual(self.d.expected_words[a],v)
            self.assertFalse(any(f[1]==16 and int.from_bytes(f[2:4],'big')==a for f in self.frames()))
        self.set32(0x101b,10001)
        with self.assertRaises(ParameterChanged):
            await self.d.check_active_parameters('pp',lambda:None)

    async def test_current_maximum_still_limits_requested_speed(self):
        self.change_runtime();self.set32(0x1017,1)
        with self.assertRaisesRegex(LabError,'最大速度'):
            await self.start_pp()
        self.assertFalse(any(f[1:6]==bytes.fromhex('06 0d 08 00 03') for f in self.frames()))

    async def test_reference_parameter_change_is_still_rejected(self):
        self.sim.regs[0x0202]=1
        with self.assertRaises(ParameterChanged):
            await self.d.prepare_pp_parameters(lambda:None)

    async def test_actual_readback_mismatch_still_prevents_start(self):
        self.change_runtime()
        original=self.d._read_words
        async def mismatched(address,count):
            values=await original(address,count)
            if address==0x1019 and count==2:return [values[0]^1,values[1]]
            return values
        with patch.object(self.d,'_read_words',side_effect=mismatched):
            with self.assertRaises(LabError):await self.start_pp()
        self.assertFalse(any(f[1:6]==bytes.fromhex('06 0d 08 00 03') for f in self.frames()))
