import asyncio
import json

import httpx
import pytest

from plexpy import pmsconnect, webserve
from tests.test_async_activity import _SEASON, _SHOW
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


_MOVIE = b"""<MediaContainer size="1" librarySectionID="2" librarySectionTitle="Movies">
  <Video ratingKey="80" type="movie" title="The Crossing" year="2008"/>
</MediaContainer>"""
_CHILDREN = b"""<MediaContainer size="1" viewGroup="season" librarySectionID="1" title2="Station">
  <Directory ratingKey="11" type="season" title="Season 1" index="1"/>
</MediaContainer>"""
_SEARCH = b"""<MediaContainer size="2">
  <Hub size="1" type="movie"><Video ratingKey="80"/></Hub>
  <Hub size="1" type="show"><Directory ratingKey="10"/></Hub>
</MediaContainer>"""


def test_slow_metadata_does_not_hold_interactive_children_or_liveness(upstream, app_config, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    monkeypatch.setattr(webserve, 'TEMPLATE_LOOKUP', None)
    app = make_app(app_config, monkeypatch)

    async def scenario():
        metadata_waiting = asyncio.Event()
        release_metadata = asyncio.Event()

        async def fetch(request):
            assert request.headers['X-Plex-Token'] == 'test-token'
            if request.url.path == '/library/metadata/80':
                assert request.url.params['includeMarkers'] == '1'
                metadata_waiting.set()
                await release_metadata.wait()
                return httpx.Response(200, content=_MOVIE)
            assert request.url.path == '/library/metadata/10/children'
            return httpx.Response(200, content=_CHILDREN)

        upstream(fetch)
        async with asgi_client(app) as browser:
            headers = {'X-Api-Key': 'a' * 32}
            pending = asyncio.create_task(browser.get(
                '/api/v2', params={'cmd': 'get_metadata', 'rating_key': '80'}, headers=headers
            ))
            try:
                await asyncio.wait_for(metadata_waiting.wait(), 3)
                async with asyncio.timeout(2):
                    children, page, health = await asyncio.gather(
                        browser.get('/api/v2', params={'cmd': 'get_children_metadata', 'rating_key': '10'},
                                    headers=headers),
                        browser.get('/get_item_children', params={'rating_key': '10', 'media_type': 'show'}),
                        browser.get('/status'),
                    )
                assert not pending.done()
                assert health.status_code == 200
                assert page.status_code == 200 and 'Season 1' in page.text
                result = children.json()['response']['data']
                assert result['children_count'] == 1
                child, = result['children_list']
                assert (child['rating_key'], child['title']) == ('11', 'Season 1')
            finally:
                release_metadata.set()
                metadata = await asyncio.wait_for(pending, 3)

            assert metadata.status_code == 200
            result = metadata.json()['response']['data']
            assert (result['rating_key'], result['title'], result['year']) == ('80', 'The Crossing', '2008')

    asyncio.run(scenario())


def test_search_keeps_movie_and_expanded_season_results(upstream, app_config, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    monkeypatch.setattr(pmsconnect, '_parent_metadata_cache', {})
    app = make_app(app_config, monkeypatch)

    async def fetch(request):
        assert request.headers['X-Plex-Token'] == 'test-token'
        if request.url.path == '/hubs/search':
            assert request.url.params['query'] == 'The Signal'
            assert request.url.params['limit'] == '2'
            return httpx.Response(200, content=_SEARCH)
        return httpx.Response(200, content={
            '/library/metadata/10': _SHOW,
            '/library/metadata/10/children': _CHILDREN,
            '/library/metadata/11': _SEASON,
            '/library/metadata/80': _MOVIE,
        }[request.url.path])

    async def scenario():
        upstream(fetch)
        async with asgi_client(app) as browser:
            response = await browser.get('/api/v2', params={'cmd': 'search', 'query': 'The Signal', 'limit': '2'},
                                         headers={'X-Api-Key': 'a' * 32})
        assert response.status_code == 200
        result = response.json()['response']['data']
        assert result['results_count'] == 3
        assert {kind: [item['title'] for item in items] for kind, items in result['results_list'].items() if items} == {
            'movie': ['The Crossing'], 'show': ['Station'], 'season': ['Season 1']
        }

    asyncio.run(scenario())


@pytest.fixture
def movie_library_app(app_db, app_config, tmp_path, monkeypatch):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.PMS_IDENTIFIER = 'server'
    app_config.CACHE_DIR = str(tmp_path)
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    app_db.action("INSERT INTO library_sections (server_id, section_id, section_name, section_type) "
                  "VALUES ('server', 2, 'Movies', 'movie')")
    return make_app(app_config, monkeypatch)


def test_library_media_info_awaits_pages_and_reuses_complete_cache(upstream, movie_library_app, tmp_path):
    async def scenario():
        second_page_waiting = asyncio.Event()
        release_second_page = asyncio.Event()
        starts = []

        async def fetch(request):
            assert request.url.path == '/library/sections/2/all'
            start = int(request.url.params['X-Plex-Container-Start'])
            assert request.url.params['X-Plex-Container-Size'] == '100'
            starts.append(start)
            if start == 100:
                second_page_waiting.set()
                await release_second_page.wait()
            items = [
                f'<Video ratingKey="{key}" type="movie" title="Movie {key:03d}"/>'
                for key in range(start + 1, min(start + 100, 101) + 1)
            ]
            xml = f'<MediaContainer size="{len(items)}" totalSize="101">{"".join(items)}</MediaContainer>'
            return httpx.Response(200, content=xml)

        upstream(fetch)
        async with asgi_client(movie_library_app) as browser:
            params = {'cmd': 'get_library_media_info', 'section_id': '2', 'length': '150', 'order_dir': 'asc'}
            headers = {'X-Api-Key': 'a' * 32}
            pending = asyncio.create_task(browser.get('/api/v2', params=params, headers=headers))
            try:
                await asyncio.wait_for(second_page_waiting.wait(), 3)
                async with asyncio.timeout(2):
                    health = await browser.get('/status')
                assert health.status_code == 200
                assert not pending.done()
            finally:
                release_second_page.set()
                cold = await asyncio.wait_for(pending, 3)

            warm = await browser.get('/api/v2', params=params, headers=headers)

        assert starts == [0, 100]
        assert cold.status_code == warm.status_code == 200
        cold_table = cold.json()['response']['data']
        warm_table = warm.json()['response']['data']
        cache = json.loads((tmp_path / 'media_info_2.json').read_text())
        assert cold_table['recordsTotal'] == warm_table['recordsTotal'] == len(cache['rows']) == 101
        assert warm_table['last_refreshed'] == cache['last_refreshed']
        assert [row['rating_key'] for row in cold_table['data']] == [str(key) for key in range(1, 102)]
        assert warm_table['data'] == cold_table['data']

    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ('repeat', 'deadline'))
def test_incomplete_library_scan_does_not_publish_a_partial_cache(
        upstream, movie_library_app, tmp_path, monkeypatch, failure):
    if failure == 'deadline':
        monkeypatch.setattr(pmsconnect, '_LIBRARY_SCAN_TIMEOUT', 1)

    async def scenario():
        cancelled = asyncio.Event()
        starts = []
        page = (b'<MediaContainer size="1" totalSize="500">'
                b'<Video ratingKey="1" type="movie" title="One"/></MediaContainer>')

        async def fetch(request):
            assert request.url.path == '/library/sections/2/all'
            start = int(request.url.params['X-Plex-Container-Start'])
            starts.append(start)
            if start == 1 and failure == 'deadline':
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return httpx.Response(200, content=page)

        upstream(fetch)
        async with asgi_client(movie_library_app) as browser:
            async with asyncio.timeout(5):
                response = await browser.get(
                    '/api/v2', params={'cmd': 'get_library_media_info', 'section_id': '2'},
                    headers={'X-Api-Key': 'a' * 32}
                )

        assert response.status_code == 200
        assert response.json()['response']['data']['data'] == []
        assert starts == [0, 1]
        assert not (tmp_path / 'media_info_2.json').exists()
        if failure == 'deadline':
            assert cancelled.is_set()

    asyncio.run(scenario())
