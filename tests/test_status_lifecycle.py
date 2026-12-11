import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from lab.model import Config,LabError
from lab.service import Service
from lab.readiness import build_readiness

class StatusLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Service(Config(mode='sim',home_enable_hold_s=0,home_disable_hold_s=0,state_file=str(Path(self.tmp.name)/'state.json')))
        self.c=self.s.controller;self.sim=self.s.transport
        self.s.connected=True;self.s.connection_state='connected'
        self.sim.inject('physical_cm',5)
        await self.c.reread();await self.c.observe();self.c.trusted=True
        self.s.trace.clear()
    async def asyncTearDown(self):
        await self.s.close();self.tmp.cleanup()
    def writes(self):
        return [e['frame'] for e in self.s.trace.items if e['kind']=='tx' and bytes.fromhex(e['frame'])[1] in (6,16)]
    async def test_recovered_feedback_clears_current_fault_without_commands_or_reference_changes(self):
        self.c._fault('状态采集/保护失败：TimeoutError',kind='observation')
        self.assertEqual(self.c.state,'FAULT')
        await self.c.observe()
        self.assertEqual(self.c.fault,'');self.assertIn(self.c.state,('IDLE','DISARMED'))
        self.assertTrue(self.c.trusted);self.assertEqual(self.writes(),[])
        self.assertTrue(any(e['kind']=='controller_issue_resolved' for e in self.s.trace.items))
    async def test_no_read_does_not_expire_fault_by_elapsed_time(self):
        self.c._fault('读取失败',kind='observation');self.c.sample_at-=100
        self.c._reconcile_fault()
        self.assertEqual(self.c.fault,'读取失败')
    async def test_reference_loss_remains_until_reference_is_established(self):
        self.c.reference.invalidate('设备重启')
        self.c._fault('位置参考重置',kind='reference')
        await self.c.observe();self.assertEqual(self.c.fault,'位置参考重置')
        self.c.reference.establish();await self.c.observe()
        self.assertEqual(self.c.fault,'');self.assertEqual(self.writes(),[])
    async def test_eeprom_condition_requires_actual_recovery(self):
        self.sim.regs[0xc0d]=1
        self.c._fault('EEPROM设置非0',kind='eeprom')
        await self.c.observe();self.assertNotEqual(self.c.fault,'')
        self.sim.regs[0xc0d]=0;await self.c.observe()
        self.assertEqual(self.c.fault,'');self.assertEqual(self.writes(),[])
    async def test_alarm601_remains_while_reported_then_clears_without_reset(self):
        self.sim.regs[0xb22]=0xe601
        self.c._set_fault('601回零失败','alarm601')
        await self.c.observe();self.assertNotEqual(self.c.fault,'')
        self.sim.regs[0xb22]=0;await self.c.observe()
        self.assertEqual(self.c.fault,'');self.assertEqual(self.writes(),[])
    async def test_fresh_feedback_does_not_clear_pending_stop_or_software_latch(self):
        self.c._stop_intent();self.c._stop_wait_error(TimeoutError())
        await self.c.observe()
        self.assertTrue(self.c.pending_stop);self.assertNotEqual(self.c.fault,'')
        await self.c._confirm_stop()
        self.assertFalse(self.c.pending_stop);self.assertEqual(self.c.fault,'')
        self.c.emergency=True;self.c.fault='软件急停已锁定'
        await self.c.observe();self.assertEqual(self.c.fault,'软件急停已锁定')
        await self.c.reset_estop();self.assertEqual(self.c.fault,'')
    async def test_successful_pp_retires_old_operation_failure_and_can_report_complete(self):
        self.c.fault='上一次启动失败';self.c.state='FAULT'
        await self.c.command(dict(action='goto',target_cm=8))
        self.assertEqual(self.c.fault,'');self.assertEqual(self.c.state,'MOVING')
        data=dict(self.c.sample,status_word=3,position_feedback=self.s.config.pulse(8))
        await self.c._monitor_motion(data);await self.c._confirm_stop()
        self.assertEqual(self.c.position_status,'complete')
        self.assertEqual(self.c.fault,'')
    async def test_new_alarm_is_not_hidden_by_retiring_old_communication_issue(self):
        self.c._fault('旧通信错误',kind='observation');self.sim.regs[0xb22]=0xe620
        await self.c.observe();d=self.c.snapshot()['details']
        self.assertEqual(d['faults'],[]);self.assertEqual(d['alarm_raw'],0xe620)
    async def test_rejection_is_retired_on_actual_condition_change(self):
        self.c.pending_stop=True
        self.s._record_rejection('停止尚未确认','home')
        self.assertIsNotNone(self.s.current_rejection())
        self.c.pending_stop=False
        self.assertIsNone(self.s.current_rejection());self.assertEqual(self.writes(),[])
    async def test_late_failed_request_does_not_replace_newer_success(self):
        entered=asyncio.Event();resume=asyncio.Event()
        async def command(body):
            if body['action']=='home':
                entered.set();await resume.wait();raise LabError('旧HOME已取消')
            return self.c.snapshot()
        with patch.object(self.c,'command',side_effect=command):
            old=asyncio.create_task(self.s.request('POST','/api/control',{'action':'home'},{}))
            await entered.wait()
            await self.s.request('POST','/api/control',{'action':'stop'}, {})
            resume.set()
            with self.assertRaises(LabError):await old
        self.assertIsNone(self.s.current_rejection());self.assertEqual(self.writes(),[])

    async def test_late_heartbeat_does_not_publish_global_rejection(self):
        await self.c.command(dict(action='up',intent_id='new'))
        with self.assertRaises(LabError):
            await self.s.request('POST','/api/control',dict(action='heartbeat',intent_id='old'),{})
        self.assertIsNone(self.s.current_rejection())
        self.assertEqual(self.c.intent,'new')
