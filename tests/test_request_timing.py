import asyncio
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from lab.model import Config, LabError
from lab.server import make_handler
from lab.service import Service
from lab.transport import request_trace_context


class ControlTimingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.service=Service(Config(mode='sim',state_file=str(Path(self.tmp.name)/'state.json')))
        self.service.connected=True
        self.service.connection_state='connected'

    async def asyncTearDown(self):
        await self.service.transport.close()
        self.tmp.cleanup()

    async def test_browser_server_and_dispatch_clocks_remain_separate(self):
        received=dict(epoch_s=100.,monotonic_s=20.,body_read_epoch_s=101.,body_read_monotonic_s=21.)
        browser=dict(event=dict(event='pointerdown',epoch_ms=5000.,performance_ms=4.,time_origin_ms=4996.),
                     sent=dict(event='send',epoch_ms=5001.,performance_ms=5.,time_origin_ms=4996.))
        async def command(body):
            self.service.trace.add('tx',frame='simulated')
            return dict(details={})
        with patch.object(self.service.controller,'command',side_effect=command):
            await self.service.request('POST','/api/control',dict(action='up',intent_id='hold',request_id='req',client_timing=browser),received_timing=received)
        rows=list(self.service.trace.items)
        request=next(row for row in rows if row['kind']=='control_request')
        self.assertEqual(request['browser'],browser)
        self.assertEqual(request['server_received'],received)
        self.assertGreater(request['server_scheduled']['monotonic_s'],21.)
        for kind in ('control_request','control_dispatch','tx','command'):
            row=next(row for row in rows if row['kind']==kind)
            self.assertEqual(row['request_id'],'req')
            self.assertEqual(row['intent_id'],'hold')
        self.assertIsNone(request_trace_context.get())
        self.service.trace.add('background')
        self.assertNotIn('request_id',self.service.trace.items[-1])

    async def test_concurrent_requests_keep_their_own_context(self):
        both=asyncio.Event()
        entered=0
        async def command(body):
            nonlocal entered
            entered+=1
            if entered==2:
                both.set()
            await both.wait()
            self.service.trace.add('tx',frame=body['request_id'])
            return dict(details={})
        with patch.object(self.service.controller,'command',side_effect=command):
            await asyncio.gather(*(self.service.request('POST','/api/control',dict(action='heartbeat',request_id=value,intent_id=value)) for value in ('a','b')))
        rows=[row for row in self.service.trace.items if row['kind']=='tx']
        self.assertEqual({(row['request_id'],row['intent_id'],row['frame']) for row in rows},{('a','a','a'),('b','b','b')})

    async def test_invalid_timing_is_ignored_and_error_context_is_reset(self):
        with patch.object(self.service.controller,'command',side_effect=LabError('rejected')):
            with self.assertRaises(LabError):
                await self.service.request('POST','/api/control',dict(action='up',client_timing={'event':{'epoch_ms':float('nan'),'performance_ms':'bad','time_origin_ms':10**400,'event':'pointerdown'}}))
        rows=list(self.service.trace.items)
        request=next(row for row in rows if row['kind']=='control_request')
        self.assertEqual(request['browser'],{'event':{'event':'pointerdown'}})
        failure=next(row for row in rows if row['kind']=='command_failed')
        self.assertEqual(failure['request_id'],request['request_id'])
        self.assertIsNone(request_trace_context.get())


class HttpReceiveTimingTests(unittest.TestCase):
    def test_http_thread_records_receive_before_dispatch_without_extra_request(self):
        loop=asyncio.new_event_loop()
        worker=threading.Thread(target=loop.run_forever,daemon=True)
        worker.start()
        class CaptureService:
            async def request(self,method,path,body,headers,received_timing=None):
                return dict(received=received_timing,scheduled=time.monotonic(),body=body)
        server=ThreadingHTTPServer(('127.0.0.1',0),make_handler(CaptureService(),loop,Path('.')))
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            request=urllib.request.Request('http://127.0.0.1:%s/api/control'%server.server_port,data=json.dumps({'action':'up','request_id':'http-timing'}).encode(),headers={'Content-Type':'application/json'})
            with opener.open(request,timeout=2) as response:
                result=json.load(response)
            received=result['received']
            self.assertLessEqual(received['monotonic_s'],received['body_read_monotonic_s'])
            self.assertLessEqual(received['body_read_monotonic_s'],result['scheduled'])
            self.assertEqual(result['body']['request_id'],'http-timing')
            self.assertGreater(received['epoch_s'],0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            loop.call_soon_threadsafe(loop.stop)
            worker.join(timeout=2)
            loop.close()
