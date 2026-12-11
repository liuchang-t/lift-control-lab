import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from lab.bus_scheduler import BusScheduler, DIAGNOSTIC_PRIORITY, bus_priority
from lab.diagnostics import GROUPS
from lab.model import Config, LabError
from lab.service import Service


class DiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Service(Config(mode='sim', state_file=str(Path(self.tmp.name)/'state.json'),
                                home_enable_hold_s=0, home_disable_hold_s=0))
        self.s.connected = True
        self.s.connection_state = 'connected'
        self.c = self.s.controller
        self.sim = self.s.transport
        self.sim.inject('physical_cm', 5)
        await self.c.arm()
        await self.c.observe()
        self.diag = self.c.diagnostics
        self.s.trace.clear()

    async def asyncTearDown(self):
        self.sim.faults['offline'] = False
        self.c.mode = None
        self.c.pending_stop = False
        await self.s.close()
        self.tmp.cleanup()

    def tx(self):
        return [bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind']=='tx']

    async def test_manual_snapshot_cache_and_read_only(self):
        for _ in range(3):
            await self.s.request('GET','/api/registers')
        self.assertEqual(self.tx(), [])
        self.sim.regs[0x0b18] = 123
        result = await self.s.request('POST','/api/diagnostics')
        self.assertEqual(result['status'], 'complete')
        record = json.loads(Path(result['file']).read_text())
        self.assertEqual(record['reads'][0]['words'], [123])
        self.assertEqual([f['kind'] for f in record['frames']], ['tx','rx']*len(GROUPS))
        self.assertEqual(record['frames'][0]['frame'],record['reads'][0]['request'])
        self.assertEqual(len(self.tx()), len(GROUPS))
        self.assertTrue(all(f[1]==3 for f in self.tx()))
        self.assertEqual((await self.s.request('GET','/api/registers'))['diagnostic'],result)
        self.assertEqual(len(self.tx()), len(GROUPS))

    async def test_auto_once_per_stationary_start_all_modes(self):
        c = self.c
        c.trusted = True
        c.target_cm = 10
        c.direction = 'up'
        data = dict(c.sample, speed_rpm=0, di3_logic=1, home_attained=False, status_word=2)
        for mode in ('pp','home','pv'):
            c.mode = mode
            c.state = 'HOMING' if mode=='home' else 'MOVING'
            c.started = c.last_motion = time.monotonic()-60
            c.progress_raw = data['position_feedback']
            monitor = c._monitor_home if mode=='home' else c._monitor_motion
            await monitor(data)
            first = self.diag.task
            result = await first
            self.assertEqual(result['status'],'complete')
            self.assertEqual(json.loads(Path(result['file']).read_text())['mode'],mode)
            await monitor(data)
            self.assertIs(first,self.diag.task)
            self.assertFalse(c.pending_stop)
        self.assertEqual(len(self.tx()),3*len(GROUPS))
        self.assertTrue(all(f[1]==3 for f in self.tx()))

    async def test_normal_motion_then_pause_does_not_capture(self):
        c = self.c
        c.mode, c.state = 'pv', 'MOVING'
        c.started = c.last_motion = time.monotonic()-60
        await c._monitor_motion(dict(c.sample,speed_rpm=10))
        c.last_motion -= 10
        await c._monitor_motion(dict(c.sample,speed_rpm=0))
        self.assertTrue(c.jog_no_motion)
        self.assertIsNone(self.diag.task)
        self.assertEqual(self.tx(),[])

    async def test_release_during_capture_saves_partial_without_late_reads(self):
        await self.c.command(dict(action='up',intent_id='test'))
        self.s.trace.clear()
        self.sim.inject('delay_ms',10)
        task = self.diag.capture()
        self.assertIs(task,self.diag.capture())
        for _ in range(100):
            if self.tx():
                break
            await asyncio.sleep(.001)
        await self.c.command(dict(action='stop',intent_id='test'))
        result = await task
        self.assertEqual(result['status'],'partial')
        self.assertEqual(result['count'],1)
        self.assertEqual(self.tx()[1][1:6], bytes.fromhex('06 0d 0b 00 41'))
        self.assertIsNone(self.sim.motion)
        self.assertFalse(any(x.get('snapshot_id') and x['kind']=='tx'
                             for x in list(self.s.trace.items)[3:]))

    async def test_no_frames_after_queued_estop_or_connection_change(self):
        async with self.sim.lock:
            task = self.diag.capture()
            await asyncio.sleep(.005)
            self.c._estop_trip()
        self.assertEqual((await task)['count'],0)
        task = self.diag.capture()
        self.sim.epoch += 1
        self.assertEqual((await task)['count'],0)
        self.assertEqual(self.tx(),[])

    async def test_capture_never_starts_in_control_windows(self):
        for obj,field in [(self.c,'startup_preparing'),(self.c,'pending_stop'),
                          (self.c.driver,'disable_hold_active')]:
            setattr(obj,field,True)
            with self.assertRaises(LabError):
                await self.s.request('POST','/api/diagnostics')
            setattr(obj,field,False)
        self.assertEqual(self.tx(),[])

    async def test_timeout_has_no_retry_or_control_fault(self):
        self.sim.inject('offline')
        state = self.c.state, self.c.fault, self.c.epoch
        result = await self.diag.capture()
        self.assertEqual(result['status'],'partial')
        self.assertEqual(len(self.tx()),1)
        self.assertEqual((self.c.state,self.c.fault,self.c.epoch),state)

    async def test_diagnostic_reads_cannot_inherit_di_priority(self):
        request = bytes.fromhex('01 03 0b 03 00 02')
        self.assertEqual(BusScheduler.priority(request),10)
        token = bus_priority.set(DIAGNOSTIC_PRIORITY)
        try:
            self.assertEqual(BusScheduler.priority(request),40)
            self.assertEqual(BusScheduler.priority(bytes.fromhex('01 06 0d 08 01 00')),0)
        finally:
            bus_priority.reset(token)
