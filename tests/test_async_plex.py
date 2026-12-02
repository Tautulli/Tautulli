import asyncio
import json

import httpx

from plexpy.async_http import AsyncHTTPClient
from plexpy.http_handler import HTTPHandler
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


def test_one_handler_preserves_token_body_and_response_options_across_concurrent_calls(upstream, app_config):
    async def scenario():
        anonymous_started = asyncio.Event()
        release_anonymous = asyncio.Event()
        received = {}

        async def receive(outbound):
            received[outbound.url.path] = (
                outbound.method, outbound.headers.get('X-Plex-Token'),
                outbound.headers.get('X-Request-Mode'), await outbound.aread(),
            )
            if outbound.url.path == '/anonymous':
                anonymous_started.set()
                await release_anonymous.wait()
                return httpx.Response(201, headers={'Content-Type': 'text/plain'}, content=b'created')
            return httpx.Response(200, content=b'<MediaContainer size="1"/>')

        upstream(receive)
        handler = HTTPHandler('https://plex.invalid', headers={'x-plex-token': 'private-token', 'X-Plex-Language': None})
        client = AsyncHTTPClient()
        anonymous = asyncio.create_task(handler.make_request_async(
            client, '/anonymous', no_token=True, headers={'X-Request-Mode': 'test'}, data={'title': 'new item'},
            request_type='POST', output_format='text', return_type=True,
        ))
        try:
            await asyncio.wait_for(anonymous_started.wait(), 2)
            result = await asyncio.wait_for(handler.make_request_async(
                client, '/identified', output_format='json', callback=json.loads,
            ), 2)
            assert result == {'MediaContainer': {'@size': '1'}}
            assert not anonymous.done()
            release_anonymous.set()
            assert await asyncio.wait_for(anonymous, 2) == ('created', 'text/plain')
        finally:
            release_anonymous.set()
            await asyncio.gather(anonymous, return_exceptions=True)
            await client.aclose()

        assert received == {
            '/anonymous': ('POST', None, 'test', b'title=new+item'),
            '/identified': ('GET', 'private-token', None, b''),
        }

    asyncio.run(scenario())


def test_multiple_origins_keep_concurrent_delivery_and_first_result(upstream, app_config):
    async def scenario():
        slower_started = asyncio.Event()
        faster_replied = asyncio.Event()
        release_slower = asyncio.Event()
        delivered = []

        async def receive(outbound):
            if outbound.url.host == 'slow.invalid':
                slower_started.set()
                await release_slower.wait()
            else:
                await slower_started.wait()
                faster_replied.set()
            delivered.append(outbound.url.host)
            return httpx.Response(200, text=outbound.url.host)

        upstream(receive)
        handler = HTTPHandler(['https://slow.invalid', 'https://fast.invalid'])
        client = AsyncHTTPClient(max_connections=2)
        pending = asyncio.create_task(handler.make_request_async(client, '/sync', request_type='PUT'))
        try:
            await asyncio.wait_for(faster_replied.wait(), 2)
            assert not pending.done()
            release_slower.set()
            assert await asyncio.wait_for(pending, 2) == b'fast.invalid'
        finally:
            release_slower.set()
            await asyncio.gather(pending, return_exceptions=True)
            await client.aclose()

        assert delivered == ['fast.invalid', 'slow.invalid']

    asyncio.run(scenario())


def test_plex_rejects_errors_unless_the_caller_requests_the_error_response(upstream, app_config):
    async def receive(outbound):
        return httpx.Response(401, text='Unauthorized')

    upstream(receive)

    async def send():
        handler = HTTPHandler('https://plex.invalid', silent=True)
        client = AsyncHTTPClient()
        try:
            assert await handler.make_request_async(client, '/status', return_response=True) is None
            result = await handler.make_request_async(
                client, '/status', return_response=True, raise_errors=False,
            )
            assert result.status_code == 401
            assert result.content == b'Unauthorized'
        finally:
            await client.aclose()

    asyncio.run(send())


def test_native_plex_read_routes_preserve_public_responses(upstream, app_config, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'plex-token'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    seen = []

    async def receive(outbound):
        seen.append((outbound.url.host, outbound.url.path, outbound.headers.get('X-Plex-Token')))
        if outbound.url.path == '/identity':
            return httpx.Response(200, content=b'<MediaContainer machineIdentifier="media-server" version="1.2.3"/>')
        if outbound.url.path == '/api/users':
            return httpx.Response(200, content=b'<MediaContainer size="3"/>')
        return httpx.Response(200, content=b'<MediaContainer size="1"/>')

    upstream(receive)
    app = make_app(app_config, monkeypatch)
    async def scenario():
        async with asgi_client(app) as browser:
            sessions = await browser.get('/get_pms_sessions_json')
            assert sessions.status_code == 200
            assert json.loads(sessions.json()) == {'MediaContainer': {'@size': '1'}}

            friends = await browser.get('/get_friends_list')
            assert friends.status_code == 200
            assert json.loads(friends.json()) == {'MediaContainer': {'@size': '3'}}

            identity = await browser.get('/api/v2', params={'cmd': 'get_server_identity'},
                                         headers={'X-Api-Key': 'a' * 32})
            assert identity.status_code == 200
            assert identity.json()['response']['data'] == {'machine_identifier': 'media-server', 'version': '1.2.3'}

    asyncio.run(scenario())

    assert seen == [
        ('plex.invalid', '/status/sessions', 'plex-token'),
        ('plex.tv', '/api/users', 'plex-token'),
        ('plex.invalid', '/identity', 'plex-token'),
    ]


def test_full_plex_read_budget_leaves_artwork_and_local_routes_available(upstream, app_config, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'plex-token'
    app_config.CACHE_IMAGES = 0
    app = make_app(app_config, monkeypatch)

    async def scenario():
        saturated = asyncio.Event()
        release = asyncio.Event()
        active = peak = 0

        async def receive(outbound):
            nonlocal active, peak
            if outbound.url.path == '/photo/:/transcode':
                return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=b'artwork')

            assert outbound.url.path == '/status/sessions'
            active += 1
            peak = max(peak, active)
            if active == 25:
                saturated.set()
            try:
                await release.wait()
                return httpx.Response(200, content=b'<MediaContainer size="1"/>')
            finally:
                active -= 1

        upstream(receive)
        async with asgi_client(app) as browser:
            pending = [asyncio.create_task(browser.get('/get_pms_sessions_json')) for _ in range(26)]
            try:
                await asyncio.wait_for(saturated.wait(), 5)
                async with asyncio.timeout(3):
                    artwork, status = await asyncio.gather(
                        browser.get('/pms_image_proxy', params={'img': '/library/metadata/1/thumb'}),
                        browser.get('/status'),
                    )
                assert artwork.status_code == 200
                assert artwork.content == b'artwork'
                assert status.json() == {'result': 'success', 'message': 'Ok'}
                assert not any(task.done() for task in pending)
                release.set()
                responses = await asyncio.wait_for(asyncio.gather(*pending), 5)
                assert all(json.loads(response.json()) == {'MediaContainer': {'@size': '1'}} for response in responses)
                assert peak == 25
            finally:
                release.set()
                await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(scenario())
