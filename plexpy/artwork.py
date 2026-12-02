"""Shared, bounded upstream artwork fetches for one web server lifetime."""

import asyncio
from contextvars import Context
from dataclasses import dataclass
from functools import partial

from starlette.requests import ClientDisconnect

from plexpy.executor import wait_for_completion


class ArtworkQueueFull(Exception):
    """The artwork fetch or caller queue has reached capacity."""


@dataclass
class _Fetch:
    task: asyncio.Task
    waiters: int = 0


class ArtworkRequests:
    # Leave room for normal artwork-heavy pages beyond the active Plex pool.
    _LIMIT = 128
    _WAITER_LIMIT = 256
    _CACHE_CHECK_LIMIT = 2
    _CACHE_CHECK_TIMEOUT = 0.05

    def __init__(self):
        self._fetches = {}
        self._tasks = set()
        self._cache_checks = set()
        self._closed = False
        self._waiters = 0

    async def fetch(self, key, start, *, deadline, wait_for_disconnect=None):
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError

        fetch = self._fetches.get(key)
        if (self._closed or self._waiters >= self._WAITER_LIMIT
                or (fetch is None and len(self._tasks) >= self._LIMIT)):
            raise ArtworkQueueFull

        if fetch is None:
            # The operation uses side-effect-free request inputs, not a waiter's
            # request-local session or response. It can outlive that waiter.
            task = asyncio.create_task(start(), context=Context())
            self._tasks.add(task)
            task.add_done_callback(partial(self._finished, tasks=self._tasks))
            fetch = self._fetches[key] = _Fetch(task)
        fetch.waiters += 1
        self._waiters += 1

        disconnect = None
        try:
            async with asyncio.timeout_at(deadline):
                if wait_for_disconnect is None:
                    return await asyncio.shield(fetch.task)

                disconnect = asyncio.create_task(wait_for_disconnect())
                await asyncio.wait((fetch.task, disconnect), return_when=asyncio.FIRST_COMPLETED)
                if disconnect.done():
                    disconnect.result()
                    raise ClientDisconnect
                return fetch.task.result()
        finally:
            # One client can leave without cancelling work shared by another.
            fetch.waiters -= 1
            if fetch.waiters == 0:
                del self._fetches[key]
                fetch.task.cancel()
            try:
                if disconnect is not None:
                    disconnect.cancel()
                    await wait_for_completion(asyncio.gather(disconnect, return_exceptions=True))
            finally:
                self._waiters -= 1

    async def try_cached(self, check, *, deadline):
        timeout = min(self._CACHE_CHECK_TIMEOUT, deadline - asyncio.get_running_loop().time())
        if self._closed or timeout <= 0 or len(self._cache_checks) >= self._CACHE_CHECK_LIMIT:
            return None

        task = asyncio.create_task(check(), context=Context())
        self._cache_checks.add(task)
        task.add_done_callback(partial(self._finished, tasks=self._cache_checks))
        try:
            done, _ = await asyncio.wait((task,), timeout=timeout)
            if done:
                return task.result()
        finally:
            # Deliver the placeholder immediately even if a filesystem call
            # cannot stop yet. Its worker and cache-check slots drain together.
            task.cancel()

    @staticmethod
    def _finished(task, *, tasks):
        tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def aclose(self):
        self._closed = True
        tasks = tuple(self._tasks | self._cache_checks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
