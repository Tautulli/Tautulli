import asyncio
import json

import httpx
import pytest

from plexpy import notifiers
from plexpy.async_http import AsyncHTTPClient
from plexpy.database import DatabaseWork
from tests.test_async_requests import upstream


@pytest.mark.parametrize('upload_status', [200, 413, None])
def test_groupme_posts_the_native_poster_then_the_message(upstream, app_config, upload_status):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'fixture-plex'
    attempts = []

    async def receive(outbound):
        attempts.append(outbound.url.host)
        if outbound.url.host == 'plex.invalid':
            assert outbound.headers['X-Plex-Token'] == 'fixture-plex'
            assert outbound.url.path == '/photo/:/transcode'
            return httpx.Response(200, content=b'plex poster', headers={'Content-Type': 'image/png'})
        if outbound.url.host == 'image.groupme.com':
            assert outbound.url.path == '/pictures'
            assert outbound.headers['X-Access-Token'] == 'fixture-groupme'
            assert outbound.headers['Content-Type'] == 'image/png'
            assert await outbound.aread() == b'plex poster'
            if upload_status is None:
                raise httpx.ConnectError('Fixture upload failed', request=outbound)
            return httpx.Response(upload_status, json={'payload': {'picture_url': 'https://image.groupme.com/1'}})

        assert outbound.url.host == 'api.groupme.com'
        assert outbound.url.path == '/v3/bots/post'
        expected = {'bot_id': 'fixture-bot', 'text': 'Subject\r\nBody'}
        if upload_status == 200:
            expected['attachments'] = [{'type': 'image', 'url': 'https://image.groupme.com/1'}]
        assert json.loads(await outbound.aread()) == expected
        return httpx.Response(202)

    upstream(receive)

    async def send():
        client = AsyncHTTPClient()
        work = DatabaseWork()
        agent = notifiers.GROUPME(config={'bot_id': 'fixture-bot', 'access_token': 'fixture-groupme',
                                         'incl_subject': 1, 'incl_poster': 1})
        try:
            return await agent.notify(client, work.run, subject='Subject', body='Body',
                                      parameters={'poster_thumb': '/library/metadata/4/thumb', 'rating_key': 4})
        finally:
            await client.aclose()
            await work.aclose()

    if upload_status is None:
        with pytest.raises(ConnectionError):
            asyncio.run(send())
        assert attempts == ['plex.invalid', 'image.groupme.com']
    else:
        assert asyncio.run(send()) is True
        assert attempts == ['plex.invalid', 'image.groupme.com', 'api.groupme.com']
