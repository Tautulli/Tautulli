import asyncio
from datetime import datetime, timezone
from queue import Queue
from threading import Event

from apscheduler.triggers.date import DateTrigger
import httpx
import pytest

import plexpy
from plexpy import versioncheck
from plexpy.background import BackgroundJobs
from tests.test_async_requests import upstream as upstream
from tests.test_web_server import _get, no_network as no_network
from tests.test_background_jobs import live_web as live_web
from tests.web_helpers import make_app, send


_GITHUB_UPDATE_JOB = 'Check GitHub for updates'


@pytest.fixture
def github_updates(app_config, monkeypatch, tmp_path):
    app_config.CACHE_DIR = str(tmp_path)
    app_config.GIT_USER = 'example'
    app_config.GIT_REPO = 'tautulli'
    app_config.GIT_BRANCH = 'nightly'
    app_config.GIT_TOKEN = 'test-token'
    app_config.CHECK_GITHUB = 1
    app_config.PLEXPY_AUTO_UPDATE = 0
    for name, value in (
        ('CURRENT_VERSION', 'old'), ('LATEST_VERSION', 'old'), ('LATEST_RELEASE', None),
        ('UPDATE_AVAILABLE', False), ('COMMITS_BEHIND', 0), ('WIN_SYS_TRAY_ICON', None),
        ('MAC_SYS_TRAY_ICON', None), ('SIGNAL', None), ('NOTIFY_QUEUE', Queue()),
        ('DOCKER', False), ('SNAP', False), ('FLATPAK', False), ('FROZEN', False),
    ):
        monkeypatch.setattr(plexpy, name, value)
    monkeypatch.setattr(plexpy.common, 'BRANCH', 'nightly')

    jobs = BackgroundJobs()
    monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
    monkeypatch.setattr(plexpy, 'SCHED', jobs.scheduler)
    plexpy.initialize_scheduler()
    try:
        yield jobs
    finally:
        jobs.close()


def test_pending_github_jobs_do_not_use_interactive_capacity(upstream, github_updates, live_web):
    saturated = Event()
    exceeded = Event()
    background_released = Event()
    background_started = background_active = 0

    async def receive(outbound):
        nonlocal background_started, background_active
        assert outbound.url.host == 'api.github.com'
        if outbound.url.path.endswith('/commits/nightly'):
            assert outbound.headers['Authorization'] == 'token test-token'
            background_started += 1
            if background_started <= 2:
                background_active += 1
                if background_active == 2:
                    saturated.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    background_active -= 1
                    if not background_active:
                        background_released.set()

            exceeded.set()
            return httpx.Response(200, json={'sha': 'old'})
        raise AssertionError(f'Unexpected GitHub path {outbound.url.path}')

    upstream(receive)
    now = datetime.now(timezone.utc)
    plexpy.SCHED.modify_job(_GITHUB_UPDATE_JOB, next_run_time=now)
    plexpy.SCHED.add_job(versioncheck.check_update, DateTrigger(run_date=now),
                        args=(github_updates.github_client,), misfire_grace_time=None)
    assert saturated.wait(5)
    queued = github_updates.submit(versioncheck.check_update(github_updates.github_client))
    assert not exceeded.wait(0.2)

    assert _get(live_web, '/status')[0] == 200
    status, body = _get(live_web, '/update_check')
    assert status == 200 and b'Tautulli is up to date.' in body
    assert not queued.done()
    assert not background_released.is_set()


def test_scheduled_github_notification_and_supervisor_update_signal(upstream, github_updates, app_config):
    app_config.PLEXPY_AUTO_UPDATE = 1
    seen = []

    async def receive(outbound):
        path = outbound.url.path
        seen.append((path, outbound.headers.get('Authorization')))
        if path.endswith('/commits/nightly'):
            return httpx.Response(200, json={'sha': 'new'})
        if path.endswith('/compare/old...new'):
            return httpx.Response(200, json={'ahead_by': 2})
        assert path.endswith('/releases')
        return httpx.Response(200, json=[{'tag_name': 'v9.0.0-nightly', 'target_commitish': 'new'}])

    upstream(receive)
    version = github_updates.submit(versioncheck.check_update(
        github_updates.github_client, scheduler=True, notify=True,
    )).result(timeout=5)
    notice = plexpy.NOTIFY_QUEUE.get(timeout=5)

    assert seen == [
        ('/repos/example/tautulli/commits/nightly', 'token test-token'),
        ('/repos/example/tautulli/compare/old...new', 'token test-token'),
        ('/repos/example/tautulli/releases', None),
    ]
    assert version.available == 'commit'
    assert notice == {
        'notify_action': 'on_plexpyupdate',
        'plexpy_download_info': {'tag_name': 'v9.0.0-nightly', 'target_commitish': 'new'},
        'plexpy_update_commit': 'new',
        'plexpy_update_behind': 2,
    }
    assert plexpy.SIGNAL == 'update'


def test_web_update_status_and_startup_cache_agree(upstream, github_updates, app_config, monkeypatch):
    app = make_app(app_config, monkeypatch)
    seen = []

    async def receive(outbound):
        path = outbound.url.path
        seen.append(path)
        if path.endswith('/commits/nightly'):
            return httpx.Response(200, json={'sha': 'new'})
        if path.endswith('/compare/old...new'):
            return httpx.Response(200, json={'ahead_by': 2})
        assert path.endswith('/releases')
        return httpx.Response(200, json=[{'tag_name': 'v9.0.0-nightly'}])

    upstream(receive)
    result = asyncio.run(send(app, 'GET', '/update_check')).json()
    assert result['update'] is True
    assert result['current_version'] == 'old'
    assert result['latest_version'] == 'new'
    assert result['commits_behind'] == 2

    github_updates.submit(plexpy._check_startup_updates(github_updates.github_client)).result(timeout=5)
    assert len(seen) == 3
    assert plexpy.LATEST_RELEASE == 'v9.0.0-nightly'
