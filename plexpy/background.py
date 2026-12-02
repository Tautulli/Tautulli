"""Process-owned event loop for scheduled jobs."""

import asyncio
from concurrent.futures import Future, InvalidStateError
from contextvars import Context
from datetime import timezone
from threading import Lock, Thread, current_thread

from apscheduler.executors.pool import BasePoolExecutor
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.schedulers.background import BackgroundScheduler
from anyio import to_thread

from plexpy import logger
from plexpy.async_http import AsyncHTTPClient
from plexpy.database import DatabaseWork
from plexpy.executor import BoundedThreadPool, SHUTDOWN_TIMEOUT
from plexpy.exporter import ExportWork


_SUBMISSION_LIMIT = 32
_JOB_OBSERVER_LIMIT = 128


class _JobFuture(Future):
    """Let async observers detach from a process-owned result on cancellation."""

    def __init__(self):
        super().__init__()
        self._async_waiters = set()
        self._async_wait_lock = Lock()
        self.add_done_callback(self._wake_waiters)

    async def wait(self):
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        waiter = (loop, ready)
        with self._async_wait_lock:
            pending = not self.done()
            if pending:
                if len(self._async_waiters) >= _JOB_OBSERVER_LIMIT:
                    raise BlockingIOError('Too many callers are waiting for the same background job')
                self._async_waiters.add(waiter)
        if pending:
            try:
                await ready
            finally:
                with self._async_wait_lock:
                    self._async_waiters.discard(waiter)
        if self.cancelled():
            raise asyncio.CancelledError
        return self.result()

    def _wake_waiters(self, _):
        with self._async_wait_lock:
            waiters = tuple(self._async_waiters)
            self._async_waiters.clear()

        for loop, ready in waiters:
            try:
                loop.call_soon_threadsafe(self._wake, ready)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    @staticmethod
    def _wake(ready):
        if not ready.done():
            ready.set_result(None)


class LegacySchedulerExecutor(BasePoolExecutor):
    def __init__(self):
        super().__init__(BoundedThreadPool(max_workers=10, thread_name_prefix='Legacy scheduled jobs'))


class LegacyScheduler(BackgroundScheduler):
    def __init__(self):
        self._legacy = LegacySchedulerExecutor()
        self._stopped = None
        super().__init__(timezone=timezone.utc, executors={'default': self._legacy})

    def close(self, *, timeout=SHUTDOWN_TIMEOUT):
        if self._stopped is None:
            if not self.running:
                return
            self._stopped = Future()
            Thread(target=self._stop_and_drain, name='Tautulli scheduled callback shutdown', daemon=True).start()
        try:
            self._stopped.result(timeout)
        except TimeoutError as error:
            raise TimeoutError('Scheduled callbacks did not finish shutting down') from error

    def _stop_and_drain(self):
        try:
            # APScheduler holds its scheduler locks while stopping executors.
            # Join callbacks after releasing those locks so running jobs can
            # finish any scheduler calls they already made.
            self.shutdown(wait=False)
            self._legacy.shutdown(wait=True)
        except BaseException as error:
            self._stopped.set_exception(error)
        else:
            self._stopped.set_result(None)


class BackgroundJobs:
    """Own the scheduler and downstream budget across web server restarts."""

    def __init__(self):
        self.plex_socket = None
        self._admission = Lock()
        self._pending = 0
        self._shared = {}
        self._accepting = True
        self._ready = Future()
        self._thread = Thread(target=self._run, name='Tautulli background jobs', daemon=True)
        self._thread.start()
        self._ready.result()

    def _run(self):
        try:
            asyncio.run(self._serve())
        except BaseException as exc:
            if self._ready.done():
                raise
            self._ready.set_exception(exc)

    async def _serve(self):
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self.playback_poll_lock = asyncio.Lock()
        # Keep async jobs' local work separate from legacy jobs that may
        # still wait on network I/O in the scheduler's legacy pool.
        self._loop.set_default_executor(BoundedThreadPool(max_workers=4, thread_name_prefix='Background I/O'))
        self._legacy = LegacySchedulerExecutor()
        self.scheduler = AsyncIOScheduler(
            event_loop=self._loop, timezone=timezone.utc,
            executors={'legacy': self._legacy},
        )
        self.plex_client = AsyncHTTPClient(max_connections=4)
        self.github_client = AsyncHTTPClient(max_connections=2)
        self.relay_validation_client = AsyncHTTPClient(max_connections=2)
        self.analytics_client = AsyncHTTPClient(max_connections=1, max_pending=1, max_response_bytes=64 * 1024,
                                                total_timeout=15)
        self._database = DatabaseWork()
        self._database_jobs = set()
        self.exports = ExportWork()
        self._ready.set_result(None)

        try:
            await self._stop.wait()
        finally:
            with self._admission:
                self._accepting = False
            if self.scheduler.running:
                self.scheduler.shutdown(wait=False)
                # APScheduler enqueues shutdown on this loop. Let it stop
                # scheduling and cancel its native jobs before draining them.
                await asyncio.sleep(0)
            tasks = asyncio.all_tasks() - {asyncio.current_task()}
            for task in tasks:
                if task not in self._database_jobs and not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.exports.aclose()
            await self._database.aclose()
            await self.analytics_client.aclose()
            await self.relay_validation_client.aclose()
            await self.github_client.aclose()
            await self.plex_client.aclose()
            # Stop scheduler submissions on the loop, then join the already
            # admitted legacy work without borrowing its saturated pool.
            await to_thread.run_sync(self._legacy.shutdown)

    async def run_database(self, operation, /, *args, **kwargs):
        return await self._database.run_background(operation, *args, **kwargs)

    def submit_database_job(self, operation, /, *args, **kwargs):
        """Admit one maintenance operation of this kind and drain it on shutdown."""
        async def run():
            try:
                return await self.run_database(operation, *args, **kwargs)
            except Exception:
                logger.exception('Tautulli BackgroundJobs :: Database job failed.')
                raise

        return self._submit(run(), key=operation, drain=True)

    def submit(self, coroutine, *, key=None):
        return self._submit(coroutine, key=key, drain=False)

    def _submit(self, coroutine, *, key, drain):
        if not asyncio.iscoroutine(coroutine):
            raise TypeError('A coroutine is required')
        with self._admission:
            if self._accepting and key is not None and key in self._shared:
                coroutine.close()
                if drain:
                    raise BlockingIOError('Database job is already pending or running')
                return self._shared[key]
            if not self._accepting or self._pending >= _SUBMISSION_LIMIT:
                coroutine.close()
                raise BlockingIOError('Background job admission is unavailable')

            result = _JobFuture()
            if drain:
                # The admitted database job owns its inputs until completion.
                result.set_running_or_notify_cancel()
            # Admission and shutdown enqueue under one lock so shutdown
            # cannot pass callbacks that already own a slot. Do not inherit a
            # web request's auth state or executor context in process work.
            try:
                self._loop.call_soon_threadsafe(self._start_job, coroutine, result, key, drain, context=Context())
            except BaseException:
                coroutine.close()
                raise
            self._pending += 1
            if key is not None:
                self._shared[key] = result
            return result

    def _start_job(self, coroutine, result, key, drain):
        with self._admission:
            start = (self._accepting or drain) and not result.cancelled()
        if not start:
            coroutine.close()
            self._release_submission(key)
            result.cancel()
            return

        task = self._loop.create_task(coroutine)
        if drain:
            self._database_jobs.add(task)

        def cancel_job(future):
            if future.cancelled() and not task.done():
                if current_thread() is self._thread:
                    task.cancel()
                else:
                    self._loop.call_soon_threadsafe(task.cancel)

        def finish_job(task):
            if drain:
                self._database_jobs.discard(task)
            self._release_submission(key)
            if task.cancelled():
                if drain:
                    result.set_exception(asyncio.CancelledError())
                else:
                    result.cancel()
                return
            error = task.exception()
            try:
                if error is not None:
                    result.set_exception(error)
                else:
                    result.set_result(task.result())
            except InvalidStateError:
                # The submitting thread can cancel while completion is published.
                if not result.cancelled():
                    raise

        task.add_done_callback(finish_job)
        result.add_done_callback(cancel_job)

    def _release_submission(self, key):
        with self._admission:
            self._pending -= 1
            if key is not None:
                del self._shared[key]

    def close(self, *, timeout=SHUTDOWN_TIMEOUT):
        if self._thread.is_alive():
            with self._admission:
                if self._accepting:
                    self._accepting = False
                    try:
                        self._loop.call_soon_threadsafe(self._stop.set)
                    except RuntimeError:
                        if not self._loop.is_closed():
                            raise
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise TimeoutError('Background jobs did not finish shutting down')
