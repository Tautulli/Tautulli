import asyncio
from contextlib import suppress
import gzip
import ssl
from threading import Event, get_ident
import zlib

import httpx
from httpx import _utils as httpx_utils
import pytest

from plexpy import request
from plexpy.async_http import AsyncHTTPClient
from plexpy.executor import WorkerBusy
from tests.test_async_requests import upstream as upstream
from tests.test_web_server import no_network as no_network


def test_trickling_upstream_releases_its_connection_after_the_total_deadline(app_config, monkeypatch):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')

    async def scenario():
        first_chunk = asyncio.Event()
        disconnected = asyncio.Event()
        chunks = 0

        async def serve(reader, writer):
            nonlocal chunks
            path = b''
            try:
                path = (await reader.readline()).split()[1]
                await reader.readuntil(b'\r\n\r\n')
                if path != b'/slow':
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')
                    await writer.drain()
                    return

                writer.write(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n')
                while True:
                    writer.write(b'1\r\nx\r\n')
                    await writer.drain()
                    chunks += 1
                    first_chunk.set()
                    try:
                        if not await asyncio.wait_for(reader.read(1), 0.02):
                            return
                    except TimeoutError:
                        pass
            except ConnectionError:
                pass
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()
                if path == b'/slow':
                    disconnected.set()

        client = AsyncHTTPClient(max_connections=1, total_timeout=0.4)
        other_workload = AsyncHTTPClient(max_connections=1)
        try:
            async with await asyncio.start_server(serve, '127.0.0.1', 0) as server:
                base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
                async with asyncio.TaskGroup() as requests:
                    held = requests.create_task(request.request_response2_async(client, base + '/slow', timeout=1))
                    await asyncio.wait_for(first_chunk.wait(), 2)
                    assert await request.request_content_async(other_workload, base + '/healthy') == b'ok'
                    assert not held.done()
                    assert await asyncio.wait_for(asyncio.shield(held), 2) == (
                        None, 'Request to the remote host timed out.', None,
                    )
                    assert chunks > 1
                    await asyncio.wait_for(disconnected.wait(), 2)
                    assert await request.request_content_async(client, base + '/healthy') == b'ok'
        finally:
            await client.aclose()
            await other_workload.aclose()

    asyncio.run(scenario())


def test_total_deadline_includes_waiting_for_a_connection(upstream):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        arrivals = []

        async def receive(outbound):
            path = outbound.url.path
            arrivals.append(path)
            if path == '/held':
                started.set()
                await release.wait()
            return httpx.Response(200, content=b'ok')

        upstream(receive)
        client = AsyncHTTPClient(max_connections=1, max_pending=1)
        try:
            async with asyncio.TaskGroup() as requests:
                held = requests.create_task(client.request(
                    'GET', 'http://upstream.invalid/held', verify=False, timeout=10,
                ))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    with pytest.raises(httpx.ReadTimeout, match='total deadline'):
                        await asyncio.wait_for(client.request(
                            'GET', 'http://upstream.invalid/queued', verify=False, timeout=0.05,
                        ), 2)
                    assert arrivals == ['/held']
                finally:
                    release.set()
                assert (await held).content == b'ok'

            response = await client.request('GET', 'http://upstream.invalid/next', verify=False, timeout=1)
            assert response.content == b'ok'
            assert arrivals == ['/held', '/next']
        finally:
            await client.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize('encoding, encode', [
    ('identity', bytes), ('gzip', gzip.compress), ('deflate', zlib.compress),
])
def test_oversized_body_is_rejected_and_closed_before_end_of_stream(upstream, app_config, encoding, encode):
    async def scenario():
        closed = asyncio.Event()

        class Body(httpx.AsyncByteStream):
            def __init__(self, content, *, hold=False):
                self.content = content
                self.hold = hold

            async def __aiter__(self):
                yield encode(self.content)
                if self.hold:
                    await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        async def receive(outbound):
            if outbound.url.path == '/large':
                body = Body(b'x' * 8192, hold=True)
            else:
                body = Body(b'expected')
            return httpx.Response(200, headers={'Content-Encoding': encoding}, stream=body)

        upstream(receive)
        client = AsyncHTTPClient(max_connections=1, max_response_bytes=1024)
        try:
            response, error, _ = await asyncio.wait_for(
                request.request_response2_async(client, 'http://upstream.invalid/large'), 2,
            )
            assert response is None
            assert 'exceeds its byte limit' in error
            assert closed.is_set()
            assert await request.request_content_async(client, 'http://upstream.invalid/healthy') == b'expected'
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_successful_capped_bodies_preserve_connection_reuse(app_config, monkeypatch):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')

    async def scenario():
        connections = 0
        paths = []
        finished = asyncio.Event()

        async def serve(reader, writer):
            nonlocal connections
            connections += 1
            try:
                while line := await reader.readline():
                    paths.append(line.split()[1])
                    await reader.readuntil(b'\r\n\r\n')
                    body = gzip.compress(b'normal response')
                    writer.write((f'HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n'
                                  'Content-Encoding: gzip\r\n\r\n').encode('ascii') + body)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                finished.set()

        async with await asyncio.start_server(serve, '127.0.0.1', 0) as server:
            base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
            client = AsyncHTTPClient(max_connections=1, max_response_bytes=1024)
            try:
                assert await request.request_content_async(client, base + '/first') == b'normal response'
                assert await request.request_content_async(client, base + '/second') == b'normal response'
            finally:
                await client.aclose()
            await asyncio.wait_for(finished.wait(), 2)

        assert paths == [b'/first', b'/second']
        assert connections == 1

    asyncio.run(scenario())


def test_redirect_bodies_share_the_budget_for_one_request(upstream, app_config):
    async def scenario():
        async def receive(outbound):
            if outbound.url.path == '/redirect':
                return httpx.Response(302, headers={'Location': '/final'}, content=b'redirect body')
            return httpx.Response(200, content=b'final body')

        upstream(receive)
        client = AsyncHTTPClient(max_connections=1, max_response_bytes=20)
        try:
            response, error, _ = await request.request_response2_async(client, 'http://upstream.invalid/redirect')
            assert response is None
            assert 'exceeds its byte limit' in error
            assert await request.request_content_async(client, 'http://upstream.invalid/final') == b'final body'
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_cancellation_closes_upstream_body_and_restores_capacity(upstream, app_config):
    async def scenario():
        started = asyncio.Event()
        closed = asyncio.Event()

        class PendingBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'partial'
                started.set()
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        async def receive(outbound):
            if outbound.url.path == '/held':
                return httpx.Response(200, stream=PendingBody())
            return httpx.Response(200, content=b'healthy')

        upstream(receive)
        client = AsyncHTTPClient(max_connections=1, max_pending=0)
        try:
            async with asyncio.TaskGroup() as requests:
                held = requests.create_task(request.request_response2_async(client, 'http://upstream.invalid/held'))
                await asyncio.wait_for(started.wait(), 2)
                held.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await held

            assert closed.is_set()
            assert await request.request_content_async(client, 'http://upstream.invalid/healthy') == b'healthy'
        finally:
            await client.aclose()

    asyncio.run(scenario())



@pytest.mark.parametrize('budget', ['responses', 'bytes', 'redirects'])
def test_completed_http_bodies_have_bounded_decode_admission(app_config, monkeypatch, upstream, budget):
    monkeypatch.setattr(request, '_RESPONSE_WORKERS', 1)
    if budget == 'redirects':
        monkeypatch.setattr(request, '_DECODE_BODY_BUDGET', 1150)
    elif budget == 'bytes':
        monkeypatch.setattr(request, '_DECODE_BODY_BUDGET', 600)
    else:
        monkeypatch.setattr(request, '_RESPONSE_PENDING', 1)
    started, release = Event(), Event()
    received = []
    validated = []

    async def receive(outbound):
        name = outbound.url.path.lstrip('/')
        if name.startswith('redirect/'):
            return httpx.Response(302, headers={'Location': '/' + name.split('/')[1]}, content=b'x' * 256)
        received.append(name)
        return httpx.Response(200, json={'name': name, 'padding': 'x' * 256})

    def validate(payload):
        validated.append(payload['name'])
        if payload['name'] == 'active':
            started.set()
            assert release.wait(5), 'the decoder never resumed'
        return True

    upstream(receive)

    async def scenario():
        client = AsyncHTTPClient(max_connections=1, max_pending=0)
        base_url = 'http://upstream.invalid/redirect/' if budget == 'redirects' else 'http://upstream.invalid/'

        async def fetch(name):
            return (await request.request_json_async(
                client, base_url + name, validator=validate,
            ))['name']

        try:
            async with asyncio.TaskGroup() as requests:
                active = requests.create_task(fetch('active'))
                assert await asyncio.to_thread(started.wait, 2)
                queued = requests.create_task(fetch('queued'))
                async with asyncio.timeout(2):
                    while received != ['active', 'queued']:
                        await asyncio.sleep(0)
                try:
                    with pytest.raises(WorkerBusy):
                        await asyncio.wait_for(fetch('excess'), 0.5)
                    assert received[-1] == 'excess'
                    assert validated == ['active']
                    queued.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await queued
                    replacement = requests.create_task(fetch('replacement'))
                finally:
                    release.set()
                assert await active == 'active'
                assert await replacement == 'replacement'
            assert validated == ['active', 'replacement']
        finally:
            release.set()
            await client.aclose()

    asyncio.run(scenario())



def test_https_proxy_discovery_and_trust_initialization_run_on_a_worker(app_config, monkeypatch):
    async def scenario():
        received = asyncio.Event()
        loop_thread = get_ident()
        discovery, certificates = [], []
        discover = httpx_utils.getproxies
        load = ssl.create_default_context

        def observe_discovery():
            discovery.append(get_ident())
            return discover()

        def observe_certificates(*args, **kwargs):
            certificates.append(get_ident())
            return load(*args, **kwargs)

        async def proxy(reader, writer):
            try:
                first_record_byte = await reader.readexactly(1)
                if first_record_byte == b'\x16':
                    received.set()
            finally:
                writer.close()
                await writer.wait_closed()

        monkeypatch.setattr(httpx_utils, 'getproxies', observe_discovery)
        monkeypatch.setattr(ssl, 'create_default_context', observe_certificates)
        client = AsyncHTTPClient()
        try:
            async with await asyncio.start_server(proxy, '127.0.0.1', 0) as server:
                port = server.sockets[0].getsockname()[1]
                monkeypatch.setenv('http_proxy', f'https://127.0.0.1:{port}')
                monkeypatch.setenv('no_proxy', '')
                with pytest.raises(httpx.ConnectError):
                    await client.request('GET', 'http://origin.invalid/', verify=False, timeout=2)
                assert received.is_set()
        finally:
            await client.aclose()

        assert discovery and all(thread != loop_thread for thread in discovery)
        # Disabling origin verification still verifies a configured HTTPS proxy.
        assert certificates and all(thread != loop_thread for thread in certificates)

    asyncio.run(scenario())


def test_cancelled_proxy_discovery_is_reused_and_drained(monkeypatch, upstream):
    preparing, release = Event(), Event()
    discovered = []
    discover = httpx_utils.getproxies

    def hold_discovery():
        discovered.append(True)
        preparing.set()
        assert release.wait(5), 'system proxy discovery was never released'
        return discover()

    async def receive(outbound):
        return httpx.Response(200, content=b'ready')

    upstream(receive)
    monkeypatch.setattr(httpx_utils, 'getproxies', hold_discovery)

    async def scenario():
        client = AsyncHTTPClient(max_connections=1, max_pending=0)

        async def fetch():
            return await client.request('GET', 'http://origin.invalid/', verify=False, timeout=2)

        try:
            async with asyncio.TaskGroup() as requests:
                first = requests.create_task(fetch())
                try:
                    assert await asyncio.to_thread(preparing.wait, 2)
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(first, 0.5)
                    second = requests.create_task(fetch())
                    await asyncio.sleep(0)
                    assert not second.done()
                finally:
                    release.set()
                assert (await second).content == b'ready'
                assert discovered == [True]
        finally:
            release.set()
            await client.aclose()

    asyncio.run(scenario())
