import asyncio
import json
import time
from threading import Event, get_ident
from urllib.parse import parse_qs

import httpx

from plexpy import newsletter_handler, newsletters
from plexpy.background import BackgroundJobs
from plexpy.notification_handler import NotificationQueue
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


def test_background_delivery_does_not_hold_newsletter_preview(upstream, app_db, app_config, monkeypatch, tmp_path):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'newsletter-token'
    app_config.HTTP_HOST = '127.0.0.1'
    app_config.NEWSLETTER_DIR = str(tmp_path / 'newsletters')
    app_config.NEWSLETTER_INLINE_STYLES = 1
    app_db.action(
        "INSERT INTO library_sections (server_id, section_id, section_name, section_type, agent) "
        "VALUES ('server', 1, 'Archive Films', 'movie', 'tv.plex.agents.movie')"
    )
    newsletter_id = newsletters.add_newsletter_config(agent_id=0)
    app_db.action(
        "UPDATE newsletters SET subject = 'Weekly {movie_count}', newsletter_config = ? WHERE id = ?",
        [json.dumps({'incl_libraries': ['1'], 'save_only': 1}), newsletter_id],
    )
    monkeypatch.setattr(newsletter_handler, 'NEWSLETTER_QUEUE', NotificationQueue(maxsize=1))
    app = make_app(app_config, monkeypatch)

    background_started = Event()
    release_background = Event()
    browser_thread = get_ident()
    added_at = int(time.time()) - 3600
    first_page = [
        f'<Video ratingKey="{key}" type="movie" librarySectionID="2" title="Other" addedAt="{added_at}"/>'
        for key in range(10)
    ]
    second_page = [f'<Video ratingKey="11" type="movie" librarySectionID="1" '
                   f'title="The Crossing" addedAt="{added_at}"/>']

    async def fetch(request):
        assert request.headers['X-Plex-Token'] == 'newsletter-token'
        assert request.url.path == '/hubs/home/recentlyAdded'
        assert request.url.params['X-Plex-Container-Size'] == '10'
        offset = request.url.params['X-Plex-Container-Start']
        if get_ident() != browser_thread and offset == '0':
            background_started.set()
            while not release_background.is_set():
                await asyncio.sleep(.01)
        items = {'0': first_page, '10': second_page}[offset]
        return httpx.Response(200, content=f'<MediaContainer size="{len(items)}">{"".join(items)}</MediaContainer>')

    async def preview():
        async with asgi_client(app) as browser:
            async with asyncio.timeout(2):
                health, response = await asyncio.gather(browser.get('/status'), browser.get(
                    '/real_newsletter', params={'newsletter_id': newsletter_id, 'preview': 'true', 'raw': 'true'}
                ))
            assert health.status_code == 200
            assert response.status_code == 200
            return response.json()

    upstream(fetch)
    jobs = BackgroundJobs()
    try:
        newsletter_handler.start_jobs(jobs)
        assert newsletter_handler.add_newsletter_each(newsletter_id=newsletter_id, notify_action='on_cron')
        try:
            assert background_started.wait(3)
            response = asyncio.run(preview())
            assert response['parameters']['newsletter_libraries'] == 'Archive Films'
            assert response['parameters']['movie_count'] == 1
            movie, = response['data']['recently_added']['movie']
            assert movie['title'] == 'The Crossing'
            assert app_db.select('SELECT success FROM newsletter_log') == []
        finally:
            release_background.set()
        deadline = time.monotonic() + 3
        while not (row := app_db.select_single('SELECT subject_text, filename FROM newsletter_log WHERE success = 1')):
            assert time.monotonic() < deadline
            time.sleep(.01)

        assert row['subject_text'] == 'Weekly 1'
        assert 'The Crossing' in (tmp_path / 'newsletters' / row['filename']).read_text()
    finally:
        jobs.close()


def test_hosted_newsletter_images_use_native_http_and_reuse_the_saved_url(
    upstream, app_db, app_config, monkeypatch
):
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'newsletter-token'
    app_config.HTTP_HOST = '127.0.0.1'
    app_config.IMGUR_CLIENT_ID = 'imgur-id'
    app_config.NOTIFY_UPLOAD_POSTERS = 1
    app_db.action(
        "INSERT INTO library_sections (server_id, section_id, section_name, section_type, agent) "
        "VALUES ('server', 1, 'Films', 'movie', 'tv.plex.agents.movie')"
    )
    newsletter_id = newsletters.add_newsletter_config(agent_id=0)
    app_db.action("UPDATE newsletters SET newsletter_config = ? WHERE id = ?",
                  [json.dumps({'incl_libraries': ['1']}), newsletter_id])
    app = make_app(app_config, monkeypatch)
    added_at = int(time.time()) - 3600
    movies = (
        '<MediaContainer size="1"><Video ratingKey="11" type="movie" librarySectionID="1" title="Café" '
        f'addedAt="{added_at}" thumb="/library/metadata/11/thumb"/></MediaContainer>'
    )
    transcode_started = asyncio.Event()
    release_transcode = asyncio.Event()
    transcodes = []
    uploads = []

    async def fetch(request):
        if request.url.host == 'plex.invalid':
            assert request.headers['X-Plex-Token'] == 'newsletter-token'
            if request.url.path == '/hubs/home/recentlyAdded':
                return httpx.Response(200, content=movies.encode())
            assert request.url.path == '/photo/:/transcode'
            is_thumb = '/thumb/' in request.url.params['url']
            transcodes.append(is_thumb)
            if is_thumb:
                transcode_started.set()
                await release_transcode.wait()
            return httpx.Response(200, content=b'thumb' if is_thumb else b'art',
                                  headers={'Content-Type': 'image/png'})

        assert str(request.url) == 'https://api.imgur.com/3/image'
        assert request.method == 'POST'
        assert request.headers['Authorization'] == 'Client-ID imgur-id'
        assert 'X-Plex-Token' not in request.headers
        assert request.headers['Content-Type'] == 'application/x-www-form-urlencoded'
        fields = parse_qs((await request.aread()).decode())
        assert fields['title'] == ['Café']
        assert fields['name'] == ['11.png']
        uploads.append(fields['image'][0])
        if fields['image'] == ['dGh1bWI=']:
            return httpx.Response(200, json={'data': {'link': 'http://i.imgur.com/poster.png', 'deletehash': 'delete'}})
        return httpx.Response(503)

    async def scenario():
        upstream(fetch)
        async with asgi_client(app) as browser:
            params = {'newsletter_id': newsletter_id, 'raw': 'true'}
            pending = asyncio.create_task(browser.get('/real_newsletter', params=params))
            try:
                await asyncio.wait_for(transcode_started.wait(), 2)
                health = await asyncio.wait_for(browser.get('/status'), 2)
                assert health.status_code == 200
                assert not pending.done()
            finally:
                release_transcode.set()
                first = await asyncio.wait_for(pending, 2)
            second = await asyncio.wait_for(browser.get('/real_newsletter', params=params), 2)

        for response in (first, second):
            assert response.status_code == 200
            movie, = response.json()['data']['recently_added']['movie']
            assert movie['thumb_url'] == 'https://i.imgur.com/poster.png'
            assert movie['poster_url'] == movie['thumb_url']
            assert movie['art_url'] == ''

    asyncio.run(scenario())
    assert transcodes == [True, False, False]
    assert uploads == ['dGh1bWI=', 'YXJ0', 'YXJ0']
    assert app_db.select('SELECT imgur_url, delete_hash FROM imgur_lookup') == [
        {'imgur_url': 'https://i.imgur.com/poster.png', 'delete_hash': 'delete'}
    ]
