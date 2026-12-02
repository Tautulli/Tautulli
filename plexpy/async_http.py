"""Bounded connection pools for native asynchronous HTTP callers."""

import asyncio
from http.cookiejar import CookieJar, DefaultCookiePolicy
import os
import ssl

import certifi
import httpx


class AsyncHTTPClient:
    """Own and close one workload's HTTP connections on its event loop."""

    def __init__(self, max_connections=25):
        self._clients = {}
        self._initialize = asyncio.Lock()
        self._capacity = asyncio.Semaphore(max_connections)
        self._limits = httpx.Limits(max_connections=max_connections,
                                    max_keepalive_connections=max_connections)

    def _client(self, verify):
        if verify:
            # Match the CA overrides supported by the requests clients.
            bundle = os.environ.get('REQUESTS_CA_BUNDLE') or os.environ.get('CURL_CA_BUNDLE') or certifi.where()
            verify_context = (ssl.create_default_context(capath=bundle) if os.path.isdir(bundle)
                              else ssl.create_default_context(cafile=bundle))
        else:
            verify_context = False

        return httpx.AsyncClient(
            verify=verify_context, limits=self._limits, max_redirects=30,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )

    async def aclose(self):
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()

    async def request(self, method, url, *, verify, timeout, headers=None, **kwargs):
        if headers is not None:
            values = [(name, value) for name, value in headers.items() if value is not None]
            headers = httpx.Headers(values, encoding='latin-1')

        verify = bool(verify)
        if verify not in self._clients:
            # Parse the CA bundle off the event loop, once per TLS mode and
            # workload. Creating clients does not open network connections.
            async with self._initialize:
                if verify not in self._clients:
                    self._clients[verify] = await asyncio.to_thread(self._client, verify)

        # Admission covers both TLS modes. Queued requests yield and start
        # their network timeouts only after admission.
        async with self._capacity:
            return await self._clients[verify].request(method, url, timeout=timeout, headers=headers, **kwargs)
