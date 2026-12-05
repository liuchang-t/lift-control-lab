import unittest
from unittest.mock import patch
from lab.registers import RegisterMonitor

class FreshnessTests(unittest.TestCase):
    def row(self, address, age, mode=None, epoch=1):
        monitor=RegisterMonitor()
        for offset in range(2):
            monitor.read_words[address+offset]=dict(value=0,at=100-age,epoch=1,source='read',serial=1)
        with patch('lab.registers.time.monotonic',return_value=100):
            return next(r for r in monitor.snapshot(epoch,stale_after=1,active_mode=mode)['registers'] if r['address']==address)

    def test_paused_display_parameters_have_no_periodic_expiry(self):
        for address in (0x1003,0x100E,0x1017,0x1019,0x101B,0x101D,0x101F,
                        0x1023,0x1024,0x1026,0x1028,0x102A,0x4604):
            row=self.row(address,1000)
            self.assertFalse(row['stale'])
            self.assertEqual(row['polling_kind'],'on_demand')
            self.assertIsNone(row['stale_after_s'])

    def test_active_mode_selects_only_actively_read_parameters(self):
        for mode,addresses in (
            ('pp',(0x1003,0x100E,0x1017,0x1019,0x101B,0x101D,0x101F)),
            ('home',(0x1003,0x1023,0x1024,0x1026,0x1028)),
        ):
            for address in addresses:
                self.assertFalse(self.row(address,1000)['stale'])
                row=self.row(address,2,mode)
                self.assertTrue(row['stale'])
                self.assertEqual(row['polling_kind'],'active')
        for mode,address in (('pv',0x4604),('pv',0x1019),('pv',0x1003),
                             ('pp',0x102A),('home',0x101B)):
            self.assertFalse(self.row(address,1000,mode)['stale'])
            self.assertEqual(self.row(address,1000,mode)['polling_kind'],'on_demand')

    def test_static_di_and_jog_command_are_only_read_on_demand(self):
        for address in range(0x0306,0x030E):
            row=self.row(address,1000,'pv')
            self.assertFalse(row['stale'])
            self.assertEqual(row['polling_kind'],'on_demand')
        for mode in (None,'pv','pp','home'):
            row=self.row(0x0D0B,1000,mode)
            self.assertFalse(row['stale'])
            self.assertEqual(row['polling_kind'],'command')
            self.assertIsNone(row['stale_after_s'])

    def test_fast_feedback_retains_fast_expiry(self):
        self.assertFalse(self.row(0x0B00,.9)['stale'])
        self.assertTrue(self.row(0x0B00,1.1)['stale'])

    def test_unscheduled_observations_age_without_scheduled_expiry(self):
        for address in (0x0A28,0x0D08,0x0502,0x0202):
            row=self.row(address,1000)
            self.assertFalse(row['stale'])
            self.assertIsNone(row['stale_after_s'])
            self.assertEqual(row['age_s'],1000)
            self.assertTrue(self.row(address,0,epoch=2)['stale'])

    def test_incomplete_multiword_remains_invalid(self):
        monitor=RegisterMonitor()
        monitor.read_words[0x1019]=dict(value=1,at=100,epoch=1,source='read',serial=1)
        row=next(r for r in monitor.snapshot(1)['registers'] if r['address']==0x1019)
        self.assertTrue(row['stale'])
