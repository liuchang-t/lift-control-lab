"""Short-lived actual-read sharing during bus disable cleanup."""
import asyncio
import time
from contextvars import ContextVar

fresh_feedback = ContextVar('fresh_stop_feedback', default=False)


class SharedReads:
    def __init__(self, read, transport, active):
        self.read, self.transport, self.active = read, transport, active
        self.cache = {}
        self.locks = {}
        self.di_started = 0.
        self.feedback_users = 0

    def barrier(self):
        monitor = self.transport.registers
        return (self.transport.epoch, getattr(self.transport, 'write_generation', 0),
                max((v['serial'] for v in monitor.write_words.values()), default=0))

    async def __call__(self, address, count):
        key = address, count
        eligible = self.active() and (key == (0x0B03, 1) or
            self.feedback_users and key in ((0x0B00, 1), (0x0B07, 2), (0x0B22, 1)))
        if not eligible:
            started = time.monotonic()
            result = await self.read(address, count)
            if key == (0x0B03, 1):
                self.di_started = started
            return result
        # A burst must not wait on an ordinary reader excluded by that burst.
        if self.transport.lock.owns_burst():
            return await self._read_shared(key)
        async with self.locks.setdefault(key, asyncio.Lock()):
            return await self._read_shared(key)

    async def _read_shared(self, key):
        address, count = key
        barrier = self.barrier()
        item = self.cache.get(key)
        fresh = fresh_feedback.get() and key != (0x0B03, 1)
        if not fresh and item and item[0] == barrier and time.monotonic()-item[1] <= .03:
            started, values = item[2], item[3]
        else:
            started = time.monotonic()
            try:
                values = await self.read(address, count)
            except BaseException:
                self.cache.pop(key, None)
                raise
            if self.barrier() == barrier:
                self.cache[key] = (barrier, time.monotonic(), started, list(values))
        if key == (0x0B03, 1):
            self.di_started = started
        return list(values)
