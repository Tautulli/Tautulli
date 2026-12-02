import asyncio
import json
import re

import httpx
import jwt

from plexpy import config, session, webauth
from plexpy.session import get_session_user_id
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


def test_synced_playlists_keep_user_filter_and_device_token(upstream, app_db, app_config, monkeypatch):
    app_config.PMS_IDENTIFIER = 'server'
    app_config.PMS_URL = 'https://pms.invalid'
    app_config.PMS_TOKEN = 'admin-plex'
    app_config.HTTP_PASSWORD = 'configured'
    app_config.JWT_SECRET = 's' * 32
    monkeypatch.setattr(session, 'get_session_user_id', get_session_user_id)
    app_db.action(
        'INSERT INTO users (user_id, username, allow_guest, server_token) VALUES (?, ?, ?, ?), (?, ?, ?, ?)',
        [2, 'Alice', 1, 'alice-plex', 3, 'Bob', 1, 'bob-plex'],
    )
    tokens = {
        group: jwt.encode({'user_group': group, 'user_id': user_id, 'user': user},
                          app_config.JWT_SECRET, algorithm=webauth.JWT_ALGORITHM)
        for group, user_id, user in [('admin', 1, 'owner'), ('guest', 2, 'Alice')]
    }
    for token in tokens.values():
        app_db.action('INSERT INTO user_login (jwt_token) VALUES (?)', [token])

    sync_list = b"""
    <MediaContainer>
      <SyncList clientIdentifier="alice-client">
        <Device name="Alice's phone" userID="2"/>
        <SyncItems>
          <SyncItem id="111" title="Alice's playlist">
            <Location uri="playlist://device/playlists/com.plexapp.playlists/123"/>
            <Status state="complete" itemsCount="1" itemsDownloadedCount="1"/>
            <MediaSettings/>
          </SyncItem>
        </SyncItems>
      </SyncList>
      <SyncList clientIdentifier="bob-client">
        <Device name="Bob's phone" userID="3"/>
        <SyncItems>
          <SyncItem id="222" title="Bob's movie">
            <Location uri="library://section/metadata/456"/>
            <Status state="complete" itemsCount="1" itemsDownloadedCount="1"/>
            <MediaSettings/>
          </SyncItem>
        </SyncItems>
      </SyncList>
    </MediaContainer>
    """
    playlist_offsets = []

    async def receive(outbound):
        if outbound.url.path == '/servers/server/sync_lists':
            assert outbound.headers['X-Plex-Token'] == 'admin-plex'
            return httpx.Response(200, content=sync_list)
        assert outbound.url.path == '/playlists'
        assert outbound.headers['X-Plex-Token'] == 'alice-plex'
        offset = outbound.headers['X-Plex-Container-Start']
        playlist_offsets.append(offset)
        if offset == '0':
            return httpx.Response(200, content=b'<MediaContainer totalSize="101"><Playlist guid="other"/></MediaContainer>')
        assert offset == '100'
        return httpx.Response(
            200, content=b'<MediaContainer totalSize="101"><Playlist guid="com.plexapp.playlists/123" ratingKey="789"/></MediaContainer>'
        )

    upstream(receive)
    app = make_app(app_config, monkeypatch)
    cookie_name = webauth.jwt_cookie_name()

    async def scenario():
        async with asgi_client(app) as browser:
            admin, guest = await asyncio.gather(
                browser.get('/get_sync', headers={'Cookie': f'{cookie_name}={tokens["admin"]}'}),
                browser.get('/get_sync', params={'user_id': '3'},
                            headers={'Cookie': f'{cookie_name}={tokens["guest"]}'}),
            )
        assert admin.status_code == guest.status_code == 200
        assert [(row['user_id'], row['rating_key']) for row in admin.json()['data']] == [('2', '789'), ('3', '456')]
        assert [(row['user_id'], row['rating_key']) for row in guest.json()['data']] == [('2', '789')]

    asyncio.run(scenario())
    assert sorted(playlist_offsets) == ['0', '0', '100', '100']


def test_sync_deletion_and_transcode_queue_keep_public_shapes(upstream, app_config, monkeypatch):
    app_config.PMS_TOKEN = 'admin-plex'
    app_config.PMS_URL = 'https://pms.invalid'
    seen = []

    async def receive(outbound):
        seen.append((outbound.method, outbound.url.host, outbound.url.path, outbound.headers['X-Plex-Token']))
        if outbound.method == 'DELETE':
            return httpx.Response(204)
        return httpx.Response(200, content=b'<MediaContainer size="0"/>')

    upstream(receive)
    app = make_app(app_config, monkeypatch)

    async def scenario():
        async with asgi_client(app) as browser:
            welcome = await browser.get('/welcome')
            headers = {'X-CSRF-Token': re.search(r'<meta name="csrf-token" content="([^"]+)">', welcome.text)[1]}
            missing = await browser.post('/delete_sync_rows', headers=headers)
            deleted = await browser.post('/delete_sync_rows', headers=headers,
                                         data={'client_id': 'phone', 'sync_id': '111'})
            queue = await browser.get('/get_sync_transcode_queue')

        assert missing.status_code == deleted.status_code == queue.status_code == 200
        assert missing.json() == {'result': 'error', 'message': 'Missing client ID and sync ID.'}
        assert deleted.json() == {'result': 'success', 'message': 'Synced item deleted successfully.'}
        assert json.loads(queue.json()) == {'MediaContainer': {'@size': '0'}}

    asyncio.run(scenario())
    assert seen == [
        ('DELETE', 'plex.tv', '/devices/phone/sync_items/111', 'admin-plex'),
        ('GET', 'pms.invalid', '/sync/transcodeQueue', 'admin-plex'),
    ]


def test_manual_plex_update_yields_and_persists_current_version(upstream, app_config, monkeypatch):
    app_config.PMS_URL = 'https://pms.invalid'
    app_config.PMS_TOKEN = 'admin-plex'
    app_config.PMS_VERSION = '9.0.0'
    app_config.PMS_PLATFORM = 'Linux'
    app_config.PMS_UPDATE_CHANNEL = 'plex'
    app_config.PMS_UPDATE_DISTRO = 'debian'
    app_config.PMS_UPDATE_DISTRO_BUILD = 'amd64'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    app = make_app(app_config, monkeypatch)

    async def scenario():
        identity_pending = asyncio.Event()
        release_identity = asyncio.Event()
        seen = []

        async def receive(outbound):
            seen.append((outbound.url.host, outbound.url.path))
            assert outbound.headers['X-Plex-Token'] == 'admin-plex'
            if outbound.url.path == '/identity':
                identity_pending.set()
                await release_identity.wait()
                return httpx.Response(200, content=b'<MediaContainer version="1.2.3"/>')
            if outbound.url.path == '/:/prefs':
                return httpx.Response(200, content=b'<MediaContainer><Setting id="ButlerUpdateChannel" value="8"/></MediaContainer>')
            assert outbound.url.path == '/api/downloads/5.json'
            assert outbound.url.params['channel'] == 'plexpass'
            return httpx.Response(200, json={'computer': {'Linux': {
                'version': '1.3.0',
                'releases': [
                    {'distro': 'debian', 'build': 'arm64', 'url': 'https://downloads.invalid/arm'},
                    {'distro': 'debian', 'build': 'amd64', 'url': 'https://downloads.invalid/amd'},
                ],
            }}})

        upstream(receive)
        async with asgi_client(app) as browser:
            checking = asyncio.create_task(browser.get(
                '/api/v2', params={'cmd': 'get_pms_update'}, headers={'X-Api-Key': app_config.API_KEY},
            ))
            try:
                await asyncio.wait_for(identity_pending.wait(), 3)
                status = await asyncio.wait_for(browser.get('/status'), 3)
                assert status.status_code == 200
                assert not checking.done()
            finally:
                release_identity.set()
                result = await asyncio.wait_for(checking, 3)

        assert result.status_code == 200
        update = result.json()['response']['data']
        assert update['update_available'] is True
        assert update['version'] == '1.3.0'
        assert update['download_url'] == 'https://downloads.invalid/amd'
        assert seen == [('pms.invalid', '/identity'), ('pms.invalid', '/:/prefs'),
                        ('plex.tv', '/api/downloads/5.json')]

    asyncio.run(scenario())
    assert config.Config(app_config._config_file).PMS_VERSION == '1.2.3'


def test_plex_geoip_keeps_web_and_api_response_shapes(upstream, app_config, monkeypatch):
    app_config.PMS_TOKEN = 'admin-plex'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    lookups = []

    async def receive(outbound):
        assert outbound.url.host == 'plex.tv'
        assert outbound.url.path == '/api/v2/geoip'
        assert outbound.headers['X-Plex-Token'] == 'admin-plex'
        address = outbound.url.params['ip_address']
        lookups.append(address)
        if address == '192.0.2.2':
            return httpx.Response(503)
        return httpx.Response(200, content=b'<location city="Example" code="GB" coordinates="51.5,-0.1"/>')

    upstream(receive)
    app = make_app(app_config, monkeypatch)

    async def scenario():
        async with asgi_client(app) as browser:
            web = await browser.get('/get_geoip_lookup', params={'ip_address': '2001:db8::1'})
            invalid = await browser.get('/get_geoip_lookup', params={'ip_address': 'broken'})
            unavailable = await browser.get(
                '/api/v2', params={'cmd': 'get_geoip_lookup', 'ip_address': '192.0.2.2'},
                headers={'X-Api-Key': app_config.API_KEY},
            )
        assert web.status_code == invalid.status_code == 200
        assert web.json() == {
            'result': 'success', 'data': {
                'city': 'Example', 'code': 'GB', 'latitude': 51.5, 'longitude': -0.1, 'accuracy': None,
                'continent': None, 'country': None, 'postal_code': None, 'region': None, 'timezone': None,
            },
        }
        assert invalid.json() == {'result': 'error', 'message': 'Invalid IP address provided: broken'}
        assert unavailable.json()['response'] == {
            'result': 'error', 'message': 'Failed to lookup GeoIP info for address: 192.0.2.2',
            'data': {'error': 'Failed to lookup GeoIP info for address: 192.0.2.2'},
        }

    asyncio.run(scenario())
    assert lookups == ['2001:db8::1', '192.0.2.2']
