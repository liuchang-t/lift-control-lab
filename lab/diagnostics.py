"""One-shot RTU observations. No polling loop or controller state transitions."""
import asyncio
import json
import time
import uuid
from itertools import islice
from pathlib import Path

from baseline.lift_modbus import build_read_holding_registers, parse_read_holding_registers
from .bus_scheduler import bus_priority, DIAGNOSTIC_PRIORITY, DiagnosticReadCancelled
from .transport import request_trace_context

# Start with the evidence not present in the protection sample. Avoid gaps
# in the monitor map and retain raw words where scaling is undocumented.
GROUPS = (
    (0x0B18, 1), (0x0B1A, 1), (0x0B01, 1), (0x0B05, 1),
    (0x0D05, 1), (0x0D08, 1), (0x0D0B, 1), (0x0D11, 3),
    (0x0B03, 2), (0x0B22, 1), (0x0B02, 1), (0x0B00, 1), (0x0B07, 2),
    (0x1003, 1), (0x1023, 1), (0x0302, 12), (0x0400, 4),
    (0x0200, 1), (0x0212, 1), (0x0A28, 5), (0x0C0E, 1),
    (0x0B0B, 1), (0x0B0D, 2), (0x0B0F, 2), (0x0B35, 2),
)


def _save(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


class Diagnostics:
    def __init__(self, ctrl):
        self.ctrl = ctrl
        self.task = self.last_start = None
        self.generation = 0
        self.latest = {}

    def interrupt(self):
        # Do not cancel an in-flight RTU transaction or discard its response.
        self.generation += 1

    def on_no_motion(self, data):
        c = self.ctrl
        if c.last_motion == c.started and c.started != self.last_start:
            self.last_start = c.started
            self.capture('startup_no_motion', data)

    def capture(self, reason='manual', data=None):
        c = self.ctrl
        if self.task and not self.task.done():
            return self.task
        transport = c.driver.transport
        key = (self.generation, c.epoch, transport.epoch, c.started, c.mode)
        stamp = time.time()
        name = time.strftime('%Y%m%d-%H%M%S', time.localtime(stamp)) + '-' + uuid.uuid4().hex[:12]
        record = dict(id=name, reason=reason, triggered_at=stamp, device=c.config.mode,
                      connection=transport.epoch, mode=c.mode, direction=c.direction,
                      state=c.state, target_cm=c.target_cm, intent=c.intent,
                      sample=dict(c.sample if data is None else data), sample_monotonic=c.sample_at,
                      trigger_monotonic=time.monotonic(), reads=[],
                      history=list(islice(reversed(c.trace.items), 200))[::-1])
        self.latest = dict(id=name, reason=reason, status='collecting')
        c.trace.add('diagnostic_started', snapshot_id=name, reason=reason)
        self.task = asyncio.create_task(self._run(record, key))
        return self.task

    async def _run(self, record, key):
        c = self.ctrl
        t = c.driver.transport
        slave = c.config.slave_id
        name = record['id']
        path = Path(c.config.state_file).parent / 'diagnostics' / (name + '.json')
        bus_priority.set(DIAGNOSTIC_PRIORITY)
        request_trace_context.set(dict(snapshot_id=name))

        def guard():
            if (key != (self.generation, c.epoch, t.epoch, c.started, c.mode)
                    or c._closed or c.pending_stop or c.startup_preparing
                    or c.state in ('STARTING', 'STOPPING') or c.driver.disable_hold_active
                    or not t.active or getattr(t, 'writer', True) is None
                    or (record['reason'] == 'startup_no_motion' and c.last_motion != c.started)):
                raise DiagnosticReadCancelled('控制流程或连接已变化')

        status = 'complete'
        try:
            for address, width in GROUPS:
                await asyncio.sleep(0)
                guard()
                request = build_read_holding_registers(slave, address, width)
                row = dict(address=f'0x{address:04X}', count=width, request=request.hex(' '))
                try:
                    response = await t.transaction(request, 5 + 2 * width, before_send=guard)
                    row.update(at=time.time(), response=response.hex(' '))
                    row['words'] = parse_read_holding_registers(response, slave, width)
                except DiagnosticReadCancelled:
                    raise
                except Exception as exc:
                    row.update(error=type(exc).__name__ + ': ' + str(exc), at=time.time())
                    status = 'partial'
                    record['reads'].append(row)
                    # A valid Modbus exception may indicate an unsupported
                    # monitor. Never retry a broken connection for diagnostics.
                    if 'response' in row and response[1] == 0x83:
                        continue
                    break
                record['reads'].append(row)
        except DiagnosticReadCancelled as exc:
            status = 'partial'
            record['interrupted'] = str(exc)
        except Exception as exc:
            status = 'partial'
            record['error'] = str(exc)
        # Preserve transport timestamps, independent of post-response RTU silence.
        frames = []
        for event in reversed(c.trace.items):
            if event['monotonic_s'] < record['trigger_monotonic']:
                break
            if event.get('snapshot_id') == name and event['kind'] in ('tx', 'rx', 'error'):
                frames.append(event)
        record.update(status=status, finished_at=time.time(), frames=frames[::-1])
        result = dict(id=name, reason=record['reason'], status=status,
                      count=sum('words' in r for r in record['reads']), total=len(GROUPS))
        try:
            await asyncio.get_running_loop().run_in_executor(None, _save, path, record)
            result['file'] = str(path)
        except Exception as exc:
            result.update(status='error', error=str(exc))
        self.latest = result
        c.trace.add('diagnostic_finished', snapshot_id=name, result=result)
        return result
