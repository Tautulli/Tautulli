"""Settings and delivery share the bounded asynchronous HTTP transport."""

import asyncio
import json
import sqlite3

import httpx
import pytest

import plexpy
from plexpy import notifiers
from plexpy.async_http import AsyncHTTPClient
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


def test_device_settings_can_wait_while_api_delivery_and_status_complete(app_db, app_config, monkeypatch, upstream):
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    join_id = notifiers.add_notifier_config(notifiers.AGENT_IDS['join'])
    assert notifiers.set_notifier_config(join_id, join_api_key='join-test', join_device_names='saved')
    push_id = notifiers.add_notifier_config(notifiers.AGENT_IDS['pushbullet'])
    assert notifiers.set_notifier_config(push_id, pushbullet_api_key='push-test', pushbullet_device_id='active',
                                         pushbullet_channel_tag='ignored')
    app = make_app(app_config, monkeypatch)

    async def scenario():
        waiting = asyncio.Event()
        release = asyncio.Event()
        sent = []

        async def receive(outbound):
            path = outbound.url.path
            if path.endswith('/listDevices'):
                assert outbound.method == 'GET'
                assert outbound.url.params['apikey'] == 'join-test'
                waiting.set()
                await release.wait()
                return httpx.Response(200, json={'success': True, 'records': [{'deviceName': 'Living Room'}]})
            if path == '/v2/devices':
                assert outbound.method == 'GET'
                assert outbound.headers['Access-Token'] == 'push-test'
                return httpx.Response(200, json={'devices': [
                    {'iden': 'active', 'nickname': 'Study Pushbullet', 'active': True},
                    {'iden': 'old', 'nickname': 'Retired Pushbullet', 'active': False},
                ]})
            if path.endswith('/sendPush'):
                assert outbound.method == 'POST'
                sent.append(dict(outbound.url.params))
                return httpx.Response(200, json={'success': True})
            assert path == '/v2/pushes'
            assert outbound.headers['Access-Token'] == 'push-test'
            sent.append(json.loads(await outbound.aread()))
            return httpx.Response(200, json={'iden': 'delivery'})

        upstream(receive)
        keys = {'X-Api-Key': app_config.API_KEY}
        async with asgi_client(app) as web:
            join_settings = asyncio.create_task(web.get(
                '/api/v2', headers=keys, params={'cmd': 'get_notifier_config', 'notifier_id': join_id}))
            try:
                await asyncio.wait_for(waiting.wait(), 3)
                async with asyncio.timeout(3):
                    assert (await web.get('/status')).json()['result'] == 'success'
                    modal = await web.get('/get_notifier_config_modal', params={'notifier_id': push_id})
                    assert modal.status_code == 200
                    assert 'Study Pushbullet' in modal.text
                    assert 'Retired Pushbullet' not in modal.text
                    for identifier in (join_id, push_id):
                        result = await web.get('/api/v2', headers=keys, params={
                            'cmd': 'notify', 'notifier_id': identifier, 'subject': 'Hello', 'body': 'Useful note',
                        })
                        assert result.json()['response']['result'] == 'success'
            finally:
                release.set()
                response = await join_settings

        fields = response.json()['response']['data']['config_options']
        devices = next(field for field in fields if field['name'] == 'join_device_names')['select_options']
        assert devices == {'': '', 'saved': 'saved', 'Living Room': 'Living Room'}
        assert sent == [
            {'apikey': 'join-test', 'deviceNames': 'saved', 'text': 'Useful note', 'title': 'Hello'},
            {'type': 'note', 'body': 'Useful note', 'title': 'Hello', 'device_iden': 'active'},
        ]

    asyncio.run(scenario())
    with sqlite3.connect(plexpy.DB_FILE) as db:
        assert db.execute('SELECT notifier_id, success FROM notify_log ORDER BY id').fetchall() == [
            (join_id, 1), (push_id, 1),
        ]


@pytest.mark.parametrize('upload_status', [204, 503])
def test_pushbullet_upload_keeps_media_and_account_token_on_separate_origins(upstream, app_config, upload_status):
    app_config.PMS_URL = 'http://plex.invalid:32400'
    app_config.PMS_TOKEN = 'plex-test'
    sent = []

    async def scenario():
        async def receive(outbound):
            host, path = outbound.url.host, outbound.url.path
            body = await outbound.aread()
            sent.append((host, path))
            if host == 'plex.invalid':
                assert outbound.headers['X-Plex-Token'] == 'plex-test'
                return httpx.Response(200, headers={'Content-Type': 'image/png'}, content=b'poster bytestream')
            if host == 'upload.invalid':
                assert 'Access-Token' not in outbound.headers
                assert 'multipart/form-data' in outbound.headers['Content-Type']
                assert b'poster bytestream' in body
                return httpx.Response(upload_status)
            assert outbound.headers['Access-Token'] == 'push-test'
            if path == '/v2/upload-request':
                assert json.loads(body)['file_type'] == 'image/png'
                return httpx.Response(200, json={
                    'upload_url': 'https://upload.invalid/blob', 'file_url': 'https://cdn.invalid/poster',
                    'file_name': 'poster.png', 'file_type': 'image/png', 'data': {'discarded': 'field'},
                })
            assert path == '/v2/pushes'
            expected = {'type': 'note', 'body': 'Hello', 'title': 'Poster', 'channel_tag': 'news'}
            if upload_status == 204:
                expected.update(type='file', file_url='https://cdn.invalid/poster',
                                file_name='poster.png', file_type='image/png')
            assert json.loads(body) == expected
            return httpx.Response(200)

        upstream(receive)
        client = AsyncHTTPClient()
        try:
            async def run_database(func, *args):
                return await asyncio.to_thread(func, *args)

            agent = notifiers.PUSHBULLET(config={'api_key': 'push-test', 'channel_tag': 'news', 'incl_poster': 1})
            assert await agent.notify(client, run_database, subject='Poster', body='Hello', parameters={
                'media_type': 'movie', 'rating_key': '42', 'poster_thumb': '/library/metadata/42/thumb', 'title': 'Poster',
            })
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert sent == [('plex.invalid', '/photo/:/transcode'), ('api.pushbullet.com', '/v2/upload-request'),
                    ('upload.invalid', '/blob'), ('api.pushbullet.com', '/v2/pushes')]


@pytest.mark.parametrize('kind', ['plex', 'xbmc'])
def test_media_center_uses_host_version_to_choose_authenticated_notification(
        app_db, app_config, monkeypatch, upstream, kind):
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    notifier_id = notifiers.add_notifier_config(notifiers.AGENT_IDS[kind])
    assert notifiers.set_notifier_config(notifier_id, **{
        f'{kind}_hosts': ' https://old.invalid, https://new.invalid ',
        f'{kind}_username': 'test',
        f'{kind}_password': 'pass',
        f'{kind}_display_time': 2,
        f'{kind}_image': 'https://image.invalid/poster.png',
    })
    app = make_app(app_config, monkeypatch)
    seen = []

    async def scenario():
        async def receive(outbound):
            host, path = outbound.url.host, outbound.url.path
            assert outbound.headers['Authorization'] == 'Basic dGVzdDpwYXNz'
            if path == '/jsonrpc':
                assert outbound.method == 'POST'
                call, = json.loads(await outbound.aread())
                seen.append((host, call['method']))
                if call['method'] == 'Application.GetProperties':
                    assert call['params'] == {'properties': ['version']}
                    return httpx.Response(200, json=[{'result': {'version': {'major': 11 if host == 'old.invalid' else 12}}}])
                assert host == 'new.invalid' and call['method'] == 'GUI.ShowNotification'
                assert call['params'] == {'title': 'Movie', 'message': 'Ready', 'displaytime': 2000,
                                          'image': 'https://image.invalid/poster.png'}
                return httpx.Response(200, json=[{'result': 'OK'}])

            seen.append((host, path))
            assert host == 'old.invalid' and path == '/xbmcCmds/xbmcHttp/'
            assert outbound.method == 'GET'
            assert dict(outbound.url.params) == {
                'command': 'ExecBuiltIn', 'parameter': 'Notification(Movie,Ready,2000)',
            }
            return httpx.Response(200, content=b'OK')

        upstream(receive)
        async with asgi_client(app) as web:
            result = await web.get('/api/v2', headers={'X-Api-Key': app_config.API_KEY}, params={
                'cmd': 'notify', 'notifier_id': notifier_id, 'subject': 'Movie', 'body': 'Ready',
            })
            assert result.json()['response']['result'] == 'success'

    asyncio.run(scenario())
    assert seen == [('old.invalid', 'Application.GetProperties'), ('old.invalid', '/xbmcCmds/xbmcHttp/'),
                    ('new.invalid', 'Application.GetProperties'), ('new.invalid', 'GUI.ShowNotification')]
    with sqlite3.connect(plexpy.DB_FILE) as db:
        assert db.execute('SELECT success FROM notify_log WHERE notifier_id = ?', [notifier_id]).fetchone() == (1,)
