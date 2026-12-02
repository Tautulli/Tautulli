import asyncio

import httpx

from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


RESOURCES = b"""
<MediaContainer size="2">
  <Device clientIdentifier="local-id" name="Home" presence="1" owned="1" provides="server"
          publicAddressMatches="1" httpsRequired="0">
    <Connection address="10.1.0.5" port="32400" uri="https://lan.plex.direct:32400" local="1"/>
    <Connection address="203.0.113.5" port="32400" uri="https://wan.plex.direct:32400" local="0"/>
  </Device>
  <Device clientIdentifier="remote-id" name="Remote" presence="1" owned="1" provides="server"
          publicAddressMatches="0" httpsRequired="1">
    <Connection address="10.1.0.6" port="32400" uri="https://remote-lan.plex.direct:32400" local="1"/>
    <Connection address="203.0.113.6" port="32400" uri="https://remote-wan.plex.direct:32400" local="0"/>
  </Device>
</MediaContainer>
"""


def test_stalled_discovery_leaves_other_routes_responsive(app_config, monkeypatch, upstream):
    app_config.PMS_TOKEN = 'test-plex-token'
    app = make_app(app_config, monkeypatch)

    async def scenario():
        resources_requested = asyncio.Event()
        release_resources = asyncio.Event()

        async def receive(request):
            if request.url.path == '/identity':
                assert request.url.host == '127.0.0.1'
                assert 'X-Plex-Token' not in request.headers
                return httpx.Response(200, content=b'<MediaContainer machineIdentifier="local-id"/>')

            assert request.url.host == 'plex.tv'
            assert request.headers['X-Plex-Token'] == 'test-plex-token'
            if request.url.path == '/api/resources':
                assert request.url.params['includeHttps'] == '1'
                resources_requested.set()
                await release_resources.wait()
                return httpx.Response(200, content=RESOURCES)

            assert request.url.path == '/api/downloads/5.json'
            assert request.url.params['channel'] == 'plexpass'
            return httpx.Response(200, json={'computer': {}})

        upstream(receive)
        async with asgi_client(app) as client:
            pending = asyncio.create_task(client.get('/discover', params={'all_servers': 'false'}))
            try:
                await asyncio.wait_for(resources_requested.wait(), 3)
                status, downloads = await asyncio.wait_for(asyncio.gather(
                    client.get('/status'),
                    client.get('/get_pms_downloads', params={'update_channel': 'beta'}),
                ), 3)
                assert status.json() == {'result': 'success', 'message': 'Ok'}
                assert downloads.json() == {'computer': {}}
                assert not pending.done()
            finally:
                release_resources.set()
            response = await asyncio.wait_for(pending, 3)

        assert response.status_code == 200
        assert [(server['clientIdentifier'], server['ip']) for server in response.json()] == [
            ('local-id', '10.1.0.5'),
            ('local-id', '127.0.0.1'),
            ('remote-id', '203.0.113.6'),
        ]

    asyncio.run(scenario())


def test_server_resource_read_selects_the_matching_connection_without_saving(app_config, monkeypatch, upstream):
    app_config.PMS_TOKEN = 'test-plex-token'
    app_config.PMS_IDENTIFIER = 'local-id'
    app_config.PMS_IP = '203.0.113.5'
    app_config.PMS_PORT = 32400
    app_config.PMS_SSL = 1
    app_config.PMS_URL_MANUAL = 0
    app_config.PMS_URL = ''
    app = make_app(app_config, monkeypatch)

    async def receive(request):
        assert request.headers['X-Plex-Token'] == 'test-plex-token'
        if request.url.path == '/api/resources':
            return httpx.Response(200, content=RESOURCES)
        assert request.url.path == '/users/account'
        return httpx.Response(200, content=b'<user><subscription active="1"/></user>')

    upstream(receive)

    async def scenario():
        async with asgi_client(app) as client:
            return await client.get('/get_server_resources')

    response = asyncio.run(scenario())
    assert response.status_code == 200
    resources = response.json()
    assert resources['pms_identifier'] == 'local-id'
    assert resources['pms_url'] == 'https://wan.plex.direct:32400'
    assert resources['pms_is_remote'] == 1
    assert resources['pms_plexpass'] == 1
    assert app_config.PMS_URL == ''
