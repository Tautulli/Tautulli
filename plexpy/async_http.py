"""Bounded connection pools for native asynchronous HTTP callers."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from contextvars import Context
from dataclasses import dataclass
from functools import partial
from http.cookiejar import CookieJar, DefaultCookiePolicy
from math import isfinite
import os
import ssl

import certifi
import httpx


_RESPONSE_BUDGET = 'tautulli_response_budget'
# Allows a 4K RGBA image or many pages of Plex metadata in one response.
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_DEFAULT_TOTAL_TIMEOUT = 120


@dataclass
class _ResponseBudget:
    remaining: int
    streaming: bool = False


class AsyncHTTPClient:
    """Own and close one workload's HTTP connections on its event loop."""

    def __init__(self, max_connections=25, *, max_pending=128, max_response_bytes=_MAX_RESPONSE_BYTES,
                 total_timeout=None):
        if max_connections < 1 or max_pending < 0 or max_response_bytes < 1:
            raise ValueError('Invalid HTTP connection or queue capacity')
        if total_timeout is not None and not (isfinite(total_timeout) and total_timeout > 0):
            raise ValueError('Invalid total HTTP timeout')
        self._clients = {}
        self._max_response_bytes = max_response_bytes
        self._total_timeout = total_timeout
        self._initializing = {}
        self._capacity = asyncio.Semaphore(max_connections)
        self._available = max_connections + max_pending
        self._limits = httpx.Limits(max_connections=max_connections,
                                    max_keepalive_connections=max_connections)

    @staticmethod
    def _load_ca_bundle():
        # Match the CA overrides supported by the requests clients.
        bundle = os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE') or certifi.where()
        if os.path.isdir(bundle):
            return ssl.create_default_context(capath=bundle)
        return ssl.create_default_context(cafile=bundle)

    @staticmethod
    async def _read_response(response):
        # HTTPX otherwise buffers intermediate redirects and authentication
        # challenges internally. They share this request's body budget.
        budget = response.request.extensions[_RESPONSE_BUDGET]
        if budget.streaming and not response.has_redirect_location:
            return
        body = await response.aread(max_bytes=budget.remaining)
        budget.remaining -= max(len(body), response.num_bytes_downloaded)

    def _build_client(self, verify):
        return httpx.AsyncClient(
            verify=self._load_ca_bundle() if verify else False, limits=self._limits, max_redirects=30,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            headers={'Accept-Encoding': 'gzip, deflate'},
            event_hooks={'response': [self._read_response]},
        )

    def _finish_initialization(self, verify, future):
        del self._initializing[verify]
        if not future.cancelled() and future.exception() is None:
            self._clients[verify] = future.result()

    async def _get_client(self, verify):
        if verify in self._clients:
            return self._clients[verify]
        if verify not in self._initializing:
            # Discover system proxies and load their CA bundles on a worker.
            # The pool owns this work even if the caller's deadline expires.
            try:
                future = asyncio.get_running_loop().run_in_executor(None, self._build_client, verify)
            except BlockingIOError as exc:
                raise httpx.PoolTimeout('Local HTTP setup capacity exhausted') from exc
            self._initializing[verify] = future
            future.add_done_callback(partial(self._finish_initialization, verify), context=Context())
        return await asyncio.shield(self._initializing[verify])

    async def aclose(self):
        await asyncio.gather(*(asyncio.shield(future) for future in self._initializing.values()),
                             return_exceptions=True)
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()

    @asynccontextmanager
    async def _admission(self):
        # Bound waiters before TLS setup and share capacity between TLS modes.
        if not self._available:
            raise httpx.PoolTimeout('Outbound HTTP queue is at capacity')
        self._available -= 1
        try:
            async with self._capacity:
                yield
        finally:
            self._available += 1

    def _deadline(self, timeout):
        # Retain the HTTPX inactivity timeouts alongside the whole-transfer limit.
        phase_total = sum(phase for phase in (timeout.connect, timeout.write, timeout.read)
                          if phase is not None and isfinite(phase) and phase > 0)
        return self._total_timeout or phase_total or _DEFAULT_TOTAL_TIMEOUT

    async def request(self, method, url, *, verify, timeout, headers=None, extensions=None, **kwargs):
        timeout = httpx.Timeout(timeout)
        try:
            async with asyncio.timeout(self._deadline(timeout)), self._admission():
                if headers is not None:
                    values = [(name, value) for name, value in headers.items() if value is not None]
                    headers = httpx.Headers(values, encoding='latin-1')
                client = await self._get_client(bool(verify))
                budget = _ResponseBudget(self._max_response_bytes)
                extensions = {**(extensions or {}), _RESPONSE_BUDGET: budget}
                return await client.request(method, url, timeout=timeout, headers=headers,
                                            extensions=extensions, **kwargs)
        except TimeoutError as exc:
            raise httpx.ReadTimeout('HTTP request exceeded its total deadline') from exc

    @asynccontextmanager
    async def stream_download(self, url, *, timeout):
        """Yield the status and a bounded iterator while holding downstream admission."""
        timeout = httpx.Timeout(timeout)
        budget = _ResponseBudget(self._max_response_bytes, streaming=True)
        try:
            async with asyncio.timeout(self._deadline(timeout)), self._admission():
                client = await self._get_client(True)
                async with client.stream('GET', url, timeout=timeout, follow_redirects=True,
                                         headers={'Accept-Encoding': 'identity'}, extensions={_RESPONSE_BUDGET: budget}) as response:
                    async with aclosing(response.aiter_bytes(max_bytes=budget.remaining)) as chunks:
                        yield response.status_code, chunks
        except TimeoutError as exc:
            raise httpx.ReadTimeout('HTTP download exceeded its total deadline') from exc
