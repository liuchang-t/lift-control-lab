import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from lab.model import Config, LabError, load_config
from lab.service import Service


class PpLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_display_limits_round_trip_and_leave_jog_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp, patch('lab.service.ROOT',Path(tmp)), patch('lab.model.ROOT',Path(tmp)):
            cfg=Config(mode='sim',state_file=str(Path(tmp)/'zero.json'))
            service=Service(cfg)
            old_jog=(cfg.min_pv_speed,cfg.max_pv_speed)
            result=await service.update_config(dict(min_pp_speed_cm_s=.2,max_pp_speed_cm_s=5,cm_per_rev=.35921486))
            saved=json.loads((Path(tmp)/'.runtime/config.json').read_text())
            restored=load_config(None)
            for key,value in [('min_pp_speed',.2),('max_pp_speed',5)]:
                self.assertEqual(saved[key],cfg.pulse(value))
                self.assertEqual(restored.speed_pr(value,'pp'),saved[key])
                self.assertEqual(result['pp_limits'][key+'_cm_s'],cfg.cm(saved[key]))
                self.assertNotIn(key+'_cm_s',saved)
            self.assertEqual((restored.min_pv_speed,restored.max_pv_speed),old_jog)
            self.assertFalse(service.trace.items)
            await service.close()

    async def test_invalid_limits_do_not_replace_saved_configuration(self):
        with tempfile.TemporaryDirectory() as tmp,patch('lab.service.ROOT',Path(tmp)):
            service=Service(Config(mode='sim',state_file=str(Path(tmp)/'zero.json')))
            for body in [dict(min_pp_speed_cm_s=0),dict(max_pp_speed_cm_s=None),
                         dict(max_pp_speed=100000,max_pp_speed_cm_s=5),
                         dict(min_pp_speed_cm_s=2,max_pp_speed_cm_s=1)]:
                with self.subTest(body=body),self.assertRaises((LabError,ValueError)):
                    await service.update_config(body)
            self.assertFalse((Path(tmp)/'.runtime/config.json').exists())
            await service.close()
