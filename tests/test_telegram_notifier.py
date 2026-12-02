import asyncio
from email import policy
from email.parser import BytesParser
from urllib.parse import parse_qs

import httpx
import pytest

from plexpy import database, notifiers
from plexpy.async_http import AsyncHTTPClient
from tests.test_async_requests import upstream as upstream


@pytest.fixture
def deliver(upstream, app_config):
    app_config.PMS_URL = 'http://plex.invalid:32400'
    app_config.PMS_TOKEN = 'plex-poster-token'

    def run(body='Body', response_codes=None, *, incl_poster=True):
        sent = []
        response_codes = response_codes or {}

        async def receive(outbound):
            if outbound.url.host == 'plex.invalid':
                assert outbound.url.path == '/photo/:/transcode'
                assert outbound.headers['X-Plex-Token'] == 'plex-poster-token'
                return httpx.Response(200, content=b'poster', headers={'Content-Type': 'image/png'})

            assert outbound.url.host == 'api.telegram.org'
            assert outbound.method == 'POST'
            endpoint = outbound.url.path.rsplit('/', 1)[-1]
            content = await outbound.aread()
            if endpoint == 'sendPhoto':
                header = f"Content-Type: {outbound.headers['Content-Type']}".encode()
                message = BytesParser(policy=policy.default).parsebytes(header + b'\r\n\r\n' + content)
                parts = {part.get_param('name', header='Content-Disposition'): part for part in message.iter_parts()}
                image = parts.pop('photo')
                assert image.get_filename() == 'poster_17.png'
                assert image.get_content_type() == 'image/png'
                assert image.get_payload(decode=True) == b'poster'
                fields = {key: part.get_payload(decode=True).decode() for key, part in parts.items()}
            else:
                fields = {key: value[0] for key, value in parse_qs(content.decode()).items()}
            sent.append((endpoint, fields))
            return httpx.Response(response_codes.get(endpoint, 200))

        upstream(receive)

        async def send():
            client = AsyncHTTPClient()
            work = database.DatabaseWork()
            try:
                agent = notifiers.TELEGRAM(config={'bot_token': 'telegram-test-token', 'chat_id': '123/456',
                                                   'incl_poster': int(incl_poster), 'html_support': 1})
                return await agent.notify(
                    client, work.run, subject='Café', body=body,
                    parameters={'media_type': 'movie', 'rating_key': '17', 'poster_thumb': '/library/metadata/17/thumb'},
                )
            finally:
                await work.aclose()
                await client.aclose()

        return asyncio.run(send()), sent

    return run


@pytest.mark.parametrize('status_code', [200, 503])
def test_poster_with_caption_returns_the_photo_result(deliver, status_code):
    result, sent = deliver(response_codes={'sendPhoto': status_code})

    assert result is (status_code == 200)
    assert sent == [('sendPhoto', {'chat_id': '123', 'message_thread_id': '456', 'parse_mode': 'HTML',
                                   'caption': 'Café\r\nBody'})]


@pytest.mark.parametrize('status_code', [200, 503])
def test_poster_with_long_text_returns_the_message_result(deliver, status_code):
    body = 'x' * 1100
    result, sent = deliver(body, {'sendPhoto': 503, 'sendMessage': status_code})

    assert result is (status_code == 200)
    assert sent == [
        ('sendPhoto', {'chat_id': '123', 'message_thread_id': '456', 'parse_mode': 'HTML',
                       'disable_notification': 'True'}),
        ('sendMessage', {'chat_id': '123', 'message_thread_id': '456', 'parse_mode': 'HTML',
                         'text': 'Café\r\n' + body}),
    ]


@pytest.mark.parametrize('status_code', [200, 503])
def test_no_poster_returns_the_message_result(deliver, status_code):
    result, sent = deliver(response_codes={'sendMessage': status_code}, incl_poster=False)

    assert result is (status_code == 200)
    assert sent == [('sendMessage', {'chat_id': '123', 'message_thread_id': '456', 'parse_mode': 'HTML',
                                      'text': 'Café\r\nBody'})]
