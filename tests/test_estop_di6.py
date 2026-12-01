import os
import tempfile
import unittest
import uuid
from pathlib import Path

from lab.model import Config, LabError
from lab.service import Service


class EstopDi6Tests(unittest.IsolatedAsyncioTestCase):
    """DI6(FunIN.34) 硬件急停：锁存、清空运动指令、恢复后不得续走。"""

    async def asyncSetUp(self):
        self.state_file = str(Path(tempfile.gettempdir()) / ('estop_%s.json' % uuid.uuid4().hex))
        self.s = Service(Config(mode='sim', home_enable_hold_s=0, home_disable_hold_s=0,
                                state_file=self.state_file,
                                poll_s=.02, deadman_s=.15, stop_timeout_s=.12))
        self.c = self.s.controller
        self.s.connected = True
        self.s.connection_state = 'connected'
        self.sim = self.s.transport
        self.sim.inject('physical_cm', 5)
        self.sim.regs[0x030C] = 34      # P03-12 = 34 紧急停机
        self.sim.regs[0x030D] = 0       # P03-13 = 0 低电平有效
        self.sim.estop_low = False      # 常开按钮未按下
        await self.c.arm()

    async def asyncTearDown(self):
        await self.s.close()
        try:
            os.remove(self.state_file)
        except OSError:
            pass

    def writes(self):
        frames = [bytes.fromhex(x['frame']) for x in self.s.trace.items if x['kind'] == 'tx']
        return [(int.from_bytes(f[2:4], 'big'), int.from_bytes(f[4:6], 'big'))
                for f in frames if f[1] == 6]

    async def test_estop_clears_commands_and_blocks_resume(self):
        self.c.speeds['pv'] = self.c.config.units.rpm_to_cm_s(60)
        await self.c.command(dict(action='up', intent_id='h1'))
        self.assertEqual(self.sim.motion, 'up')

        # 拍下急停
        self.s.trace.clear()
        self.sim.estop_low = True
        await self.c.observe()
        self.assertTrue(self.c.estop_latched)
        self.assertTrue(self.c.estop_active)
        self.assertFalse(self.c.armed)
        await self.c._confirm_stop()
        self.assertIsNone(self.sim.motion)
        self.assertEqual(self.sim.regs[0x0D08], 0)   # 控制字清零
        # P0D-11 不再被写入：实测写 1/65 都会让驱动器挂起 JOG 使能请求，
        # 导致外部按钮被判 Er.121；急停只清总线控制字。
        self.assertNotIn(0x0D0B, [a for a, v in self.writes()])

        # 恢复急停开关：仍锁存、不允许动作
        self.sim.estop_low = False
        await self.c.observe()
        self.assertTrue(self.c.estop_latched)
        self.assertIsNone(self.sim.motion)
        with self.assertRaises(LabError):
            await self.c.command(dict(action='up', intent_id='h2'))
        with self.assertRaises(LabError):
            await self.c.arm()

        # 点击“复位设备”后仍需“检查 / 恢复”才允许动作
        await self.c.reset_estop()
        self.assertFalse(self.c.estop_latched)
        await self.c.arm()
        await self.c.command(dict(action='up', intent_id='h3'))
        self.assertEqual(self.sim.motion, 'up')

    async def test_estop_while_idle_latches(self):
        await self.c.observe()
        self.sim.estop_low = True
        await self.c.observe()
        self.assertTrue(self.c.estop_latched)
        self.assertFalse(self.c.armed)
        with self.assertRaises(LabError):
            await self.c.arm()


if __name__ == '__main__':
    unittest.main()
