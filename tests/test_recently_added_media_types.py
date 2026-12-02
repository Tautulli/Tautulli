import asyncio
from urllib.parse import parse_qs, urlsplit
from xml.dom import minidom

import httpx
import pytest

from plexpy import pmsconnect
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app

# The Plex hub distinguishes personal videos with a separate filter.
HUB_TYPES = {('1', False): 'movie', ('2', False): 'show', ('8', False): 'artist', ('1', True): 'other_video'}
ADDED = {'movie': 4, 'show': 3, 'artist': 2, 'other_video': 1}


@pytest.fixture
def hub(app_config, monkeypatch):
    monkeypatch.setattr(pmsconnect.session, "get_session_user_id", lambda: None)

    def make_request(self, uri, output_format):
        url = urlsplit(uri)
        assert url.path == '/hubs/home/recentlyAdded'
        query = parse_qs(url.query)
        name = HUB_TYPES[(query['type'][0], query.get('personal') == ['1'])]
        return minidom.parseString('<MediaContainer size="1"><Video type="%s" title="%s" addedAt="%s"/></MediaContainer>'
                                   % (name, name, ADDED[name]))

    monkeypatch.setattr(pmsconnect.http_handler.HTTPHandler, "make_request", make_request)


def titles(media_type):
    result = pmsconnect.PmsConnect().get_recently_added_details(count='50', media_type=media_type)
    return sorted(item['title'] for item in result['recently_added'])


@pytest.mark.parametrize("media_type, expected", [
    ('movie', ['movie']),
    ('movie,show', ['movie', 'show']),
    ('show, other_video', ['other_video', 'show']),
    ('movie,bogus', ['movie']),
    ('', ['artist', 'movie', 'other_video', 'show']),
    ('all', ['artist', 'movie', 'other_video', 'show']),
])
def test_media_type_list_selects_hubs(hub, media_type, expected):
    assert titles(media_type) == expected


def test_media_type_list_merges_newest_first_then_cuts_to_count(hub):
    result = pmsconnect.PmsConnect().get_recently_added_details(count='2', media_type='artist,movie,show')
    assert [item['title'] for item in result['recently_added']] == ['movie', 'show']


def test_recently_added_web_routes_remain_available_during_a_stalled_hub(upstream, app_db, app_config, monkeypatch):
    app_config.PMS_URL = 'http://plex.invalid'
    app_config.PMS_TOKEN = 'recently-added-token'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    app = make_app(app_config, monkeypatch)

    async def scenario():
        home_started = asyncio.Event()
        release_home = asyncio.Event()
        seen = set()

        async def receive(outbound):
            assert outbound.headers['X-Plex-Token'] == 'recently-added-token'
            assert outbound.method == 'GET'
            query = outbound.url.params
            size = query['X-Plex-Container-Size']
            seen.add((outbound.url.path, query.get('type'), query['X-Plex-Container-Start'], size))
            if outbound.url.path == '/library/sections/4/recentlyAdded':
                title, rating_key, added = 'Library Arrival', '41', '10'
            else:
                assert outbound.url.path == '/hubs/home/recentlyAdded'
                if size == '9':
                    home_started.set()
                    await release_home.wait()
                    title, rating_key, added = 'Home Arrival', '42', '20'
                elif query['type'] == '8':
                    title, rating_key, added = 'First Requested', '43', '30'
                else:
                    title, rating_key, added = 'Latest Arrival', '44', '40'

            return httpx.Response(200, text=f'<MediaContainer size="1">'
                                            f'<Video type="movie" title="{title}" year="2025" ratingKey="{rating_key}"'
                                            f' addedAt="{added}" thumb="/library/metadata/{rating_key}/thumb"/>'
                                            f'</MediaContainer>')

        upstream(receive)
        async with asgi_client(app) as browser:
            home = asyncio.create_task(browser.get('/get_recently_added', params={'media_type': 'movie', 'count': '9'}))
            try:
                async with asyncio.timeout(3):
                    await home_started.wait()
                    library = await browser.get('/library_recently_added', params={'section_id': '4', 'limit': '7'})
                    api = await browser.get('/api/v2', headers={'X-Api-Key': app_config.API_KEY},
                                            params={'cmd': 'get_recently_added', 'type': 'artist,movie',
                                                    'start': '3', 'count': '1'})
                    status = await browser.get('/status')
                assert not home.done()
                assert library.status_code == 200 and 'Library Arrival' in library.text
                assert api.status_code == 200
                assert [item['title'] for item in api.json()['response']['data']['recently_added']] == ['Latest Arrival']
                assert status.json() == {'result': 'success', 'message': 'Ok'}
            finally:
                release_home.set()
                home_response = await asyncio.wait_for(home, 3)
            assert home_response.status_code == 200 and 'Home Arrival' in home_response.text

        assert seen == {
            ('/hubs/home/recentlyAdded', '1', '0', '9'),
            ('/library/sections/4/recentlyAdded', None, '0', '7'),
            ('/hubs/home/recentlyAdded', '8', '3', '1'),
            ('/hubs/home/recentlyAdded', '1', '3', '1'),
        }

    asyncio.run(scenario())
