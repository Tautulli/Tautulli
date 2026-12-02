import asyncio

import httpx
import pytest

import plexpy
from plexpy import request
from plexpy.async_http import AsyncHTTPClient


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.setenv('NO_PROXY', '*')

    def install(handler):
        async def handle(transport, request):
            return await handler(request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', handle)

    return install


def test_request_keeps_existing_query_and_form_encoding(upstream, app_config):
    seen = []

    async def receive(outbound):
        seen.append((outbound.method, outbound.url.query,
                     outbound.headers['content-type'], await outbound.aread()))
        return httpx.Response(200, content=b'ok')

    upstream(receive)

    async def send():
        client = AsyncHTTPClient()
        try:
            return await request.request_content_async(
                client, 'http://upstream.invalid/path?channel=crew%20one',
                method='post', params=[('channel', 'two'), ('ignored', None)],
                data={'title': b'caf\xc3\xa9', 'flag': True, 'part': ['a', 'b']},
            )
        finally:
            await client.aclose()

    assert asyncio.run(send()) == b'ok'
    assert seen == [('POST', b'channel=crew%20one&channel=two', 'application/x-www-form-urlencoded',
                     b'title=caf%C3%A9&flag=True&part=a&part=b')]


def test_disabling_redirects_keeps_post_body_at_original_destination(upstream, app_config):
    seen = []

    async def receive(outbound):
        seen.append(outbound.url.host)
        return httpx.Response(307, headers={'location': 'https://other.invalid/new'})

    upstream(receive)

    async def send():
        client = AsyncHTTPClient()
        try:
            return await request.request_response2_async(
                client, 'https://relay.invalid/original', 'POST',
                json={'message': 'test'}, allow_redirects=False, verify=True,
            )
        finally:
            await client.aclose()

    response, error, details = asyncio.run(send())

    assert response.status_code == 307
    assert error is None
    assert details is None
    assert seen == ['relay.invalid']


@pytest.mark.parametrize('whitelist, expect_error', [(None, True), (404, False), ([404, 410], False)])
def test_status_errors_retain_response_and_respect_whitelist(upstream, app_config, monkeypatch,
                                                            whitelist, expect_error):
    monkeypatch.setattr(plexpy, 'VERBOSE', True)

    async def receive(outbound):
        return httpx.Response(404, json={'error': 'missing'})

    upstream(receive)

    async def send():
        client = AsyncHTTPClient()
        try:
            return await request.request_response2_async(
                client, 'http://upstream.invalid/path', whitelist_status_code=whitelist,
            )
        finally:
            await client.aclose()

    response, error, details = asyncio.run(send())

    assert response.json() == {'error': 'missing'}
    if expect_error:
        assert error == 'Request raised a HTTP error: [404] Not Found (local client error).'
        assert details == '{"error":"missing"}'
    else:
        assert error is None
        assert details is None


def test_full_background_budget_leaves_interactive_http_available(upstream, app_config):
    async def send():
        released = asyncio.Event()
        saturated = asyncio.Event()
        active = peak = 0

        async def receive(outbound):
            nonlocal active, peak
            if outbound.url.path == '/interactive':
                return httpx.Response(200, json={'answer': 'interactive'})

            active += 1
            peak = max(peak, active)
            if active == 2:
                saturated.set()
            try:
                await released.wait()
                return httpx.Response(200, json={'answer': 'background'})
            finally:
                active -= 1

        upstream(receive)
        background_client = AsyncHTTPClient(max_connections=2)
        interactive_client = AsyncHTTPClient(max_connections=2)
        background_url = 'http://upstream.invalid/background'
        interactive_url = 'http://upstream.invalid/interactive'
        background = [asyncio.create_task(request.request_json_async(background_client, background_url))
                      for _ in range(5)]
        try:
            await asyncio.wait_for(saturated.wait(), 2)
            assert await asyncio.wait_for(request.request_json_async(interactive_client, interactive_url), 2) == {
                'answer': 'interactive',
            }
            assert not any(task.done() for task in background)
            released.set()
            assert await asyncio.wait_for(asyncio.gather(*background), 2) == [{'answer': 'background'}] * 5
            assert peak == 2
        finally:
            released.set()
            await asyncio.gather(*background, return_exceptions=True)
            await background_client.aclose()
            await interactive_client.aclose()

    asyncio.run(send())


def test_timeout_is_reported_and_releases_the_slot(upstream, app_config):
    async def receive(outbound):
        if outbound.url.path == '/timeout':
            raise httpx.ReadTimeout('no data arrived')
        return httpx.Response(200, content=b'recovered')

    upstream(receive)

    async def send():
        client = AsyncHTTPClient(max_connections=1)
        try:
            assert await request.request_response2_async(client, 'http://upstream.invalid/timeout') == (
                None, 'Request to the remote host timed out.', None,
            )
            assert await asyncio.wait_for(
                request.request_content_async(client, 'http://upstream.invalid/next'), 2,
            ) == b'recovered'
        finally:
            await client.aclose()

    asyncio.run(send())


def test_full_outbound_queue_rejects_and_cancelled_waiter_makes_room(upstream, app_config):
    async def scenario():
        release = asyncio.Event()
        started = asyncio.Event()
        arrivals = []

        async def receive(outbound):
            path = outbound.url.path
            arrivals.append(path)
            if path == '/held':
                started.set()
                await release.wait()
            return httpx.Response(200, text=path)

        upstream(receive)
        client = AsyncHTTPClient(max_connections=1, max_pending=2)

        async def send(path):
            return await request.request_response2_async(client, 'http://upstream.invalid' + path)

        async def queue(path):
            ready = asyncio.Event()

            async def start():
                ready.set()
                return await send(path)

            pending = asyncio.create_task(start())
            await asyncio.wait_for(ready.wait(), 2)
            return pending

        running = asyncio.create_task(send('/held'))
        pending = [running]
        try:
            await asyncio.wait_for(started.wait(), 2)
            first, second = await queue('/cancelled'), await queue('/queued')
            pending.extend((first, second))
            for _ in range(10):
                rejected = await asyncio.wait_for(send('/overload'), 2)
                assert rejected == (None, 'Request to the remote host timed out.', None)

            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            replacement = await queue('/replacement')
            pending.append(replacement)
            assert not replacement.done()
            assert arrivals == ['/held']

            release.set()
            responses = await asyncio.wait_for(asyncio.gather(running, second, replacement), 2)
            assert [response.text for response, _, _ in responses] == ['/held', '/queued', '/replacement']
            assert arrivals == ['/held', '/queued', '/replacement']
        finally:
            release.set()
            await asyncio.gather(*pending, return_exceptions=True)
            await client.aclose()

    asyncio.run(scenario())
