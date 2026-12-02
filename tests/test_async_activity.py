import asyncio
import json

import httpx

from plexpy import pmsconnect, session, webauth, webserve
from plexpy.session import get_session_user_id
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


_SESSIONS = b"""<MediaContainer size="1"><Video ratingKey="101" sessionKey="45" type="episode"
    title="The Signal" viewOffset="1000" librarySectionID="1">
    <Media id="1" duration="10000" container="mkv" videoResolution="1080"><Part id="2"/></Media>
    <User id="2" title="viewer"/><Player title="Plex Web" state="playing" local="1"/>
    <Session id="test-session" bandwidth="2000" location="lan"/>
</Video></MediaContainer>"""
_EPISODE = b"""<MediaContainer size="1" librarySectionID="1" librarySectionTitle="TV Shows">
    <Video ratingKey="101" parentRatingKey="11" grandparentRatingKey="10" type="episode"
           title="The Signal" parentTitle="Season 1" grandparentTitle="Station" duration="10000">
        <Media id="1" container="mkv" videoResolution="1080"><Part id="2"/></Media>
    </Video>
</MediaContainer>"""
_SHOW = b"""<MediaContainer size="1" librarySectionID="1" librarySectionTitle="TV Shows">
    <Directory ratingKey="10" type="show" title="Station" studio="Archive Studios"/>
</MediaContainer>"""
_SEASON = b"""<MediaContainer size="1" librarySectionID="1" librarySectionTitle="TV Shows">
    <Directory ratingKey="11" type="season" title="Season 1"/>
</MediaContainer>"""


def test_dashboard_and_api_await_cold_activity_metadata(upstream, app_db, app_config, tmp_path, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.CACHE_DIR = str(tmp_path)
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    app_db.action("INSERT INTO users (user_id, username, friendly_name) VALUES (2, 'viewer', 'Viewer')")
    monkeypatch.setattr(webserve, '_activity_cache', {})
    monkeypatch.setattr(webserve, 'TEMPLATE_LOOKUP', None)
    monkeypatch.setattr(pmsconnect, '_parent_metadata_cache', {})
    app = make_app(app_config, monkeypatch)

    async def scenario():
        requested = []
        waiting_for_show = asyncio.Event()
        release_show = asyncio.Event()

        async def fetch(request):
            assert request.headers['X-Plex-Token'] == 'test-token'
            path = request.url.path
            requested.append(path)
            if path == '/status/sessions':
                return httpx.Response(200, content=_SESSIONS)
            assert request.url.params['includeMarkers'] == '1'
            if path == '/library/metadata/101':
                return httpx.Response(200, content=_EPISODE)
            if path == '/library/metadata/10':
                waiting_for_show.set()
                await release_show.wait()
                return httpx.Response(200, content=_SHOW)
            assert path == '/library/metadata/11'
            return httpx.Response(200, content=_SEASON)

        upstream(fetch)
        async with asgi_client(app) as browser:
            pending = asyncio.create_task(browser.get('/get_current_activity_instance', params={'session_key': '45'}))
            try:
                await asyncio.wait_for(waiting_for_show.wait(), 3)
                assert not pending.done()
                async with asyncio.timeout(2):
                    status, formats = await asyncio.gather(browser.get('/status'), browser.get('/get_date_formats'))
                assert status.status_code == 200
                assert 'date_format' in formats.json()
            finally:
                release_show.set()
                dashboard = await asyncio.wait_for(pending, 3)

            assert dashboard.status_code == 200
            assert 'The Signal' in dashboard.text
            card = await browser.get('/get_current_activity_instance', params={'session_key': '45'})
            assert card.status_code == 200
            assert 'The Signal' in card.text

            # The API uses the same activity cache as the dashboard. Its output
            # retains the metadata merge and the original stream totals.
            api = await browser.get('/api/v2', params={'cmd': 'get_activity'}, headers={'X-Api-Key': 'a' * 32})
            assert api.status_code == 200
            result = api.json()['response']['data']
            assert result['stream_count'] == '1'
            assert result['stream_count_direct_play'] == 1
            assert result['total_bandwidth'] == 2000
            session, = result['sessions']
            assert session['friendly_name'] == 'Viewer'
            assert session['studio'] == 'Archive Studios'
            assert requested == [
                '/status/sessions', '/library/metadata/101', '/library/metadata/10', '/library/metadata/11'
            ]

    asyncio.run(scenario())
    cache = tmp_path / 'session_metadata' / 'metadata-sessionKey-45.json'
    assert json.loads(cache.read_text())['title'] == 'The Signal'


def test_live_activity_merges_dvr_guide_and_provider_metadata(upstream, app_db, app_config, tmp_path, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.CACHE_DIR = str(tmp_path)
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    app_db.action("INSERT INTO users (user_id, username) VALUES (2, 'viewer')")
    monkeypatch.setattr(webserve, '_activity_cache', {})
    app = make_app(app_config, monkeypatch)
    documents = {
        ('plex.invalid', '/status/sessions'): _SESSIONS.replace(b'type="episode"', b'type="movie"'),
        ('plex.invalid', '/library/metadata/101'): b"""<MediaContainer size="1">
            <Video ratingKey="101" type="movie" title="Live Broadcast" guid="plex://movie/broadcast" live="1">
                <Media id="1"><Part id="2"/></Media>
            </Video>
        </MediaContainer>""",
        ('plex.invalid', '/livetv/dvrs'): b'<MediaContainer size="1"><Dvr epgIdentifier="guide"/></MediaContainer>',
        ('plex.invalid', '/guide/metadata/plex://movie/broadcast'): b"""<MediaContainer size="1">
            <Video type="movie" title="Live Broadcast" guid="plex://movie/guide-title" live="1">
                <Media beginsAt="1712340000" channelTitle="Channel Eight"><Part/></Media>
            </Video>
        </MediaContainer>""",
        ('metadata.provider.plex.tv', '/library/metadata/guide-title'): b"""<MediaContainer size="1">
            <Video ratingKey="guide-title" type="movie" title="Broadcast"
                   summary="Provider description" originallyAvailableAt="2024-04-05"/>
        </MediaContainer>""",
    }
    requested = []

    async def fetch(request):
        assert request.headers['X-Plex-Token'] == 'test-token'
        address = (request.url.host, request.url.path)
        requested.append(address)
        return httpx.Response(200, content=documents[address])

    async def scenario():
        upstream(fetch)
        async with asgi_client(app) as browser:
            api = await browser.get('/api/v2', params={'cmd': 'get_activity'}, headers={'X-Api-Key': 'a' * 32})
            assert api.status_code == 200
            session, = api.json()['response']['data']['sessions']
            assert session['title'] == 'Live Broadcast'
            assert session['summary'] == 'Provider description'
            assert session['channel_title'] == 'Channel Eight'

    asyncio.run(scenario())
    assert sorted(requested) == sorted(documents)


def test_unknown_user_is_refreshed_through_native_plex_tv(upstream, app_db, app_config, tmp_path, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_IDENTIFIER = 'media-server'
    app_config.PMS_TOKEN = 'test-token'
    app_config.CACHE_DIR = str(tmp_path)
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    monkeypatch.setattr(webserve, '_activity_cache', {})
    app = make_app(app_config, monkeypatch)
    seen = []
    profiles = {
        '/users/account': b'<user id="1" username="owner" authToken="owned-token"/>',
        '/api/users': b'<MediaContainer><User id="2" username="viewer" title="Viewer"/></MediaContainer>',
        '/api/servers/media-server/shared_servers': b"""<MediaContainer>
            <SharedServer userID="2" accessToken="shared-token"><Section key="1" shared="1"/></SharedServer>
        </MediaContainer>""",
    }
    session_data = _SESSIONS.replace(b'ratingKey="101"', b'ratingKey="channel-a"')

    async def fetch(request):
        if request.url.host == 'plex.invalid':
            assert request.url.path == '/status/sessions'
            return httpx.Response(200, content=session_data)
        assert request.url.host == 'plex.tv'
        seen.append(request.url.path)
        return httpx.Response(200, content=profiles[request.url.path])

    async def scenario():
        upstream(fetch)
        async with asgi_client(app) as browser:
            api = await browser.get('/api/v2', params={'cmd': 'get_activity'}, headers={'X-Api-Key': 'a' * 32})
            assert api.status_code == 200
            session, = api.json()['response']['data']['sessions']
            assert session['username'] == 'viewer'

    asyncio.run(scenario())
    assert sorted(seen) == sorted(profiles)
    assert app_db.select_single("SELECT username, server_token FROM users WHERE user_id = 2") == {
        'username': 'viewer', 'server_token': 'shared-token',
    }


def test_guest_activity_masks_other_viewers_and_unshared_library(upstream, app_db, app_config, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.HTTP_PASSWORD = 'test-password'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    app_db.action("INSERT INTO users (user_id, username, shared_libraries, filter_all, filter_movies, "
                  "filter_tv, filter_music, filter_photos) VALUES (3, 'guest', '2', '', '', '', '', '')")
    app_db.action("INSERT INTO users (user_id, username) VALUES (2, 'viewer')")
    monkeypatch.setattr(webserve, '_activity_cache', {})
    monkeypatch.setattr(session, 'get_session_user_id', get_session_user_id)
    monkeypatch.setattr(webauth, 'check_jwt_token',
                        lambda: {'user_id': 3, 'user': 'guest', 'user_group': 'guest', 'exp': None})
    app = make_app(app_config, monkeypatch)
    session_data = _SESSIONS.replace(b'ratingKey="101"', b'ratingKey="channel-a"')
    requests = []

    async def fetch(request):
        assert request.url.path == '/status/sessions'
        requests.append(request.url.path)
        return httpx.Response(200, content=session_data)

    async def scenario():
        upstream(fetch)
        async with asgi_client(app) as browser:
            guest = await browser.get('/get_activity')
            assert guest.status_code == 200
            hidden, = guest.json()['sessions']
            assert hidden['title'] == 'Plex Media'
            assert hidden['user'] == 'Plex User'
            assert hidden['ip_address'] == 'N/A'

            # The guest's masked result cannot populate the administrator's cache.
            admin = await browser.get('/api/v2', params={'cmd': 'get_activity'}, headers={'X-Api-Key': 'a' * 32})
            assert admin.status_code == 200
            visible, = admin.json()['response']['data']['sessions']
            assert visible['title'] == 'The Signal'
            assert visible['user'] == 'viewer'

    asyncio.run(scenario())
    assert len(requests) == 2
