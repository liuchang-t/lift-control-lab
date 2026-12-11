"""Frame-boundary priority scheduling; an in-flight RTU exchange is never split."""
import asyncio
import contextvars

# Default reads use 20; dedicated stop feedback uses 12.
DIAGNOSTIC_PRIORITY = 40
bus_priority = contextvars.ContextVar("bus_priority", default=20)
from contextlib import asynccontextmanager


class DiagnosticReadCancelled(RuntimeError):
    """A read-only observation was retired before transmission."""


class BusScheduler:
    def __init__(self):
        self._locked = False
        self._holder = None
        self._waiters = []
        self._serial = 0
        self._burst_owner = None
        self._burst_gate = asyncio.Lock()

    def owns_burst(self):
        return self._burst_owner is asyncio.current_task()

    def locked(self):
        return self._locked

    def owned_by(self, task):
        return self._holder is not None and self._holder[2] is task

    @staticmethod
    def is_stop(request):
        if len(request) < 6 or request[1] != 6:
            return False
        address = int.from_bytes(request[2:4], 'big')
        value = int.from_bytes(request[4:6], 'big')
        return ((address == 0x0D08 and value in (0, 256, 512)) or
                (address == 0x0D0B and value in (1, 65)))

    @classmethod
    def priority(cls, request):
        if cls.is_stop(request):
            return 0
        if len(request)>=6:
            function=request[1]
            address=int.from_bytes(request[2:4],'big')
            count=int.from_bytes(request[4:6],'big')
            if function in (6,16):
                return 5
            if function == 3 and bus_priority.get() == DIAGNOSTIC_PRIORITY:
                return DIAGNOSTIC_PRIORITY
            if function==3 and any(address<=critical<address+count for critical in (0x0B03,0x0D11,0x0D12,0x0307)):
                return 10
        return bus_priority.get()

    def _wake(self):
        if self._locked:
            return
        candidates = [w for w in self._waiters if not w[3].done() and
                      (self._burst_owner is None or w[2] is self._burst_owner or w[0] == 0)]
        if not candidates:
            return
        waiter = min(candidates, key=lambda w: (w[0], w[1]))
        self._waiters.remove(waiter)
        self._locked = True
        self._holder = waiter
        waiter[3].set_result(True)

    def _must_yield(self, priority, task):
        if self._burst_owner is not None and task is not self._burst_owner and priority != 0:
            return True
        return any(not w[3].done() and w[0] < priority and
                   (self._burst_owner is None or w[2] is self._burst_owner or w[0] == 0)
                   for w in self._waiters)

    async def acquire(self, priority=20, owner_task=None):
        task = owner_task or asyncio.current_task()
        if task is self._burst_owner:
            priority = min(priority, 10)
        self._serial += 1
        serial = self._serial
        while True:
            future = asyncio.get_running_loop().create_future()
            waiter = (priority, serial, task, future)
            self._waiters.append(waiter)
            self._wake()
            try:
                await future
                if self._must_yield(priority, task):
                    # A grant is not a transmitted frame: re-check after wakeup.
                    self.release()
                    continue
                return True
            except BaseException:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                elif future.done() and not future.cancelled():
                    self._locked = False
                    self._holder = None
                self._wake()
                raise

    async def before_frame(self):
        # TcpTransport's timeout wrapper creates a child task. Reconsider the
        # parent's frame slot immediately before writer.write, after connect.
        holder = self._holder
        if holder and self._must_yield(holder[0], holder[2]):
            self.release()
            try:
                await self.acquire(holder[0], owner_task=holder[2])
            except BaseException:
                # The caller's transaction context no longer owns a slot.
                raise

    def release(self):
        if not self._locked:
            raise RuntimeError('Bus scheduler is not acquired')
        self._locked = False
        self._holder = None
        self._wake()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        self.release()

    @asynccontextmanager
    async def transaction(self, request):
        task = asyncio.current_task()
        await self.acquire(self.priority(request))
        try:
            yield
        finally:
            if self.owned_by(task):
                self.release()

    @asynccontextmanager
    async def burst(self):
        task = asyncio.current_task()
        if self._burst_owner is task:
            yield
            return
        async with self._burst_gate:
            self._burst_owner = task
            try:
                yield
            finally:
                self._burst_owner = None
                self._wake()
