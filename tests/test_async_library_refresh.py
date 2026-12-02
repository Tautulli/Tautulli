import asyncio
from concurrent.futures import Future
from datetime import datetime, timezone
import json
from threading import Event

from apscheduler.events import EVENT_JOB_EXECUTED
import httpx
import pytest

import plexpy
from plexpy import libraries, webauth
from tests.test_async_requests import upstream as upstream
from tests.test_background_jobs import live_web as live_web, scheduled_updates as scheduled_updates
from tests.test_web_server import _get, no_network as no_network
from tests.web_helpers import asgi_client, make_app


def _library_response(outbound, *, token='test-token'):
    assert outbound.method == 'GET'
    assert outbound.headers['X-Plex-Token'] == token
    if outbound.url.path == '/library/sections':
        return httpx.Response(200, content=b'<MediaContainer size="1"><Directory key="4" type="show" '
                                          b'title="Test Shows" agent="tv-agent"/></MediaContainer>')

    assert outbound.url.path == '/library/sections/4/all'
    assert outbound.url.params['X-Plex-Container-Start'] == '0'
    assert outbound.url.params['X-Plex-Container-Size'] == '1'
    totals = {'2': 3, '3': 5, '4': 12}
    total = totals[outbound.url.params['type']]
    return httpx.Response(200, text=f'<MediaContainer size="1" totalSize="{total}"/>')


def test_scheduled_and_manual_library_refreshes_share_a_scan(
        upstream, app_db, app_config, scheduled_updates, live_web):
    app_config.PMS_IDENTIFIER = 'server'
    app_db.action("INSERT INTO library_sections (server_id, section_id, section_name, is_active) "
                  "VALUES ('server', 8, 'Retired', 1)")
    started = Event()
    scheduled_completed = Event()
    release = Future()
    pending = []
    entered = 0

    async def receive(outbound):
        nonlocal entered
        if outbound.url.path == '/status/sessions':
            return httpx.Response(200, content=b'<MediaContainer size="0"/>')
        if outbound.url.path == '/library/sections':
            entered += 1
            started.set()
            await asyncio.wrap_future(release)
        return _library_response(outbound)

    upstream(receive)
    job_id = 'Refresh libraries list'

    def record_completion(event):
        if event.job_id == job_id and event.retval is True:
            scheduled_completed.set()

    plexpy.SCHED.add_listener(record_completion, EVENT_JOB_EXECUTED)
    plexpy.SCHED.modify_job(job_id, next_run_time=datetime.now(timezone.utc))
    try:
        pending = [libraries.submit_refresh() for _ in range(4)]
        assert started.wait(3)

        async def cancel_one_waiter():
            waiter = asyncio.create_task(libraries.wait_for_refresh())
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter

        asyncio.run(cancel_one_waiter())
        assert _get(live_web, '/status')[0] == 200
        status, body = _get(live_web, '/get_pms_sessions_json')
        assert status == 200
        assert json.loads(json.loads(body)) == {'MediaContainer': {'@size': '0'}}
        assert app_db.select_single("SELECT * FROM library_sections WHERE section_id = 4") == {}
    finally:
        release.set_result(None)
        assert all(future.result(timeout=5) is True for future in pending)

    assert scheduled_completed.wait(3)
    assert entered == 1
    assert app_db.select("SELECT section_id, count, parent_count, child_count, is_active "
                         "FROM library_sections WHERE server_id = 'server' ORDER BY section_id") == [
        {'section_id': 4, 'count': 3, 'parent_count': 5, 'child_count': 12, 'is_active': 1},
        {'section_id': 8, 'count': None, 'parent_count': None, 'child_count': None, 'is_active': 0},
    ]


def test_library_refresh_does_not_share_obsolete_plex_credentials_or_publish_old_results(
        upstream, app_db, app_config, scheduled_updates):
    app_config.PMS_IDENTIFIER = 'server'
    entered = Event()
    release = Future()
    observed = []

    async def receive(outbound):
        token = outbound.headers['X-Plex-Token']
        if outbound.url.path == '/library/sections':
            observed.append((outbound.url.host, token))
            if token == 'test-token':
                entered.set()
                await asyncio.wrap_future(release)
        return _library_response(outbound, token=token)

    upstream(receive)
    obsolete = libraries.submit_refresh()
    try:
        assert entered.wait(3)
        app_config.PMS_URL = 'https://changed.invalid'
        app_config.PMS_TOKEN = 'replacement-token'
        current = libraries.submit_refresh()
        assert current.result(timeout=3) is True
    finally:
        release.set_result(None)

    assert obsolete.result(timeout=3) is False
    assert observed == [('plex.invalid', 'test-token'), ('changed.invalid', 'replacement-token')]
    assert app_db.select_single("SELECT count FROM library_sections WHERE section_id = 4") == {'count': 3}


def test_library_refresh_checks_the_target_again_before_writing_home_cards(
        upstream, app_db, app_config, scheduled_updates, monkeypatch):
    app_config.PMS_IDENTIFIER = 'server'
    app_config.HOME_LIBRARY_CARDS = []
    about_to_write = Event()
    release = Event()
    finish = libraries._finish_library_refresh

    def hold_before_write(*args, **kwargs):
        about_to_write.set()
        assert release.wait(5)
        return finish(*args, **kwargs)

    async def receive(outbound):
        return _library_response(outbound)

    upstream(receive)
    monkeypatch.setattr(libraries, '_finish_library_refresh', hold_before_write)
    scan = libraries.submit_refresh()
    try:
        assert about_to_write.wait(3)
        assert app_db.select_single("SELECT count FROM library_sections WHERE section_id = 4") == {'count': 3}
        app_config.PMS_IDENTIFIER = 'replacement'
    finally:
        release.set()

    assert scan.result(timeout=3) is False
    assert app_config.HOME_LIBRARY_CARDS == []


def test_manual_refresh_and_full_library_list_keep_their_http_contracts(
        upstream, app_db, app_config, scheduled_updates, monkeypatch):
    app_config.PMS_IDENTIFIER = 'server'
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    monkeypatch.setattr(webauth, 'check_csrf_token', lambda: None)
    app = make_app(app_config, monkeypatch)

    async def receive(outbound):
        return _library_response(outbound)

    upstream(receive)

    async def scenario():
        async with asgi_client(app) as browser:
            response = await browser.get('/api/v2', headers={'X-Api-Key': app_config.API_KEY},
                                         params={'cmd': 'get_libraries'})
            assert response.status_code == 200
            assert response.json()['response']['data'] == [
                {'section_id': '4', 'section_type': 'show', 'section_name': 'Test Shows', 'agent': 'tv-agent',
                 'thumb': '', 'art': '', 'count': '3', 'parent_count': '5', 'child_count': '12', 'is_active': 1},
            ]

            response = await browser.post('/refresh_libraries_list')
            assert response.status_code == 200
            assert response.json() == {'result': 'success', 'message': 'Libraries list refreshed.'}

            response = await browser.get('/api/v2', headers={'X-Api-Key': app_config.API_KEY},
                                         params={'cmd': 'refresh_libraries_list'})
            assert response.status_code == 200
            assert response.json()['response']['data'] is True

    asyncio.run(scenario())

    assert app_db.select_single("SELECT count FROM library_sections WHERE section_id = 4") == {'count': 3}
