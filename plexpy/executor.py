"""Thread pools with explicit admission before executor submission."""

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import BoundedSemaphore

from anyio import CancelScope


# Let a SQLite transaction finish its configured busy retries during normal
# shutdown, while giving the supervisor a deadline for hung legacy I/O.
SHUTDOWN_TIMEOUT = 120


async def wait_for_completion(future):
    """Propagate cancellation after work that already owns a resource ends."""
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            while not future.done():
                try:
                    await asyncio.wait((future,))
                except asyncio.CancelledError:
                    continue
        if not future.cancelled():
            future.exception()
        raise


class WorkerBusy(BlockingIOError):
    pass


class WorkAdmission:
    """Bound callers before they can join an event loop's worker queue."""

    def __init__(self, capacity):
        self._available = capacity

    @contextmanager
    def admit(self, units=1):
        if not 0 < units <= self._available:
            raise WorkerBusy('Downstream worker queue is at capacity')

        self._available -= units
        try:
            yield
        finally:
            self._available += units


class BoundedThreadPool(ThreadPoolExecutor):
    def __init__(self, *, max_workers, thread_name_prefix):
        super().__init__(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        # Leave one batch waiting while all workers are busy.
        self._slots = BoundedSemaphore(max_workers * 2)

    def submit(self, fn, /, *args, **kwargs):
        # asyncio and APScheduler both submit from an event loop. Fail
        # immediately at the downstream limit instead of pausing the loop.
        if not self._slots.acquire(blocking=False):
            raise BlockingIOError('Thread pool is at capacity')

        result = Future()

        def run():
            if result.set_running_or_notify_cancel():
                return fn(*args, **kwargs)

        def complete(work):
            self._slots.release()
            if work.cancelled():
                result.cancel()
            elif not result.cancelled():
                failure = work.exception()
                if failure is None:
                    result.set_result(work.result())
                else:
                    result.set_exception(failure)

        # A cancelled caller must retain its slot until the backing work
        # item is dequeued. ThreadPoolExecutor does not remove it on cancel.
        try:
            work = super().submit(run)
        except BaseException:
            self._slots.release()
            raise
        work.add_done_callback(complete)
        return result

