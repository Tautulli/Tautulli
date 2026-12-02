import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from queue import Queue
import socket
import sqlite3
from threading import Event
from urllib.parse import parse_qs

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.triggers.date import DateTrigger
import httpx
import pytest

import plexpy
from plexpy import activity_pinger, background, config, pmsconnect, web_socket, webstart
from plexpy.background import BackgroundJobs
from tests.test_async_activity import _EPISODE, _SEASON, _SESSIONS, _SHOW
from tests.test_async_requests import upstream as upstream
from tests.test_web_server import _get, no_network as no_network


_PLEX_UPDATE_JOB = 'Check for Plex updates'


def test_cancelled_cross_loop_callbacks_hold_admission_until_dequeued(monkeypatch):
    monkeypatch.setattr(background, '_SUBMISSION_LIMIT', 2)
    entered = Event()
    release = Event()
    dequeued = Event()
    started = []
    jobs = BackgroundJobs()
    submit_callback = jobs._loop.call_soon_threadsafe
    submitted = []

    def observe_dispatch(*args, **kwargs):
        submitted.append(args[0])
        return submit_callback(*args, **kwargs)

    def pause_dispatch():
        entered.set()
        release.wait(5)

    async def run_job(label):
        started.append(label)
        return label

    try:
        # Hold the actual event loop before it can dequeue any submissions.
        jobs._loop.call_soon_threadsafe(pause_dispatch)
        assert entered.wait(2)
        monkeypatch.setattr(jobs._loop, 'call_soon_threadsafe', observe_dispatch)
        queued = [jobs.submit(run_job(label)) for label in ('first', 'second')]
        assert all(future.cancel() for future in queued)
        for _ in range(10):
            with pytest.raises(BlockingIOError):
                jobs.submit(run_job('overflow'))
        assert len(submitted) == 2

        jobs._loop.call_soon_threadsafe(dequeued.set)
        release.set()
        assert dequeued.wait(2)
        assert jobs.submit(run_job('recovery')).result(timeout=2) == 'recovery'
        assert started == ['recovery']
    finally:
        release.set()
        jobs.close()


def test_cancelled_shared_job_observer_does_not_receive_a_completion_callback(monkeypatch):
    entered = Event()
    released = Future()
    jobs = BackgroundJobs()

    async def run_job():
        entered.set()
        await asyncio.wrap_future(released)
        return 42

    async def scenario(job):
        running_loop = asyncio.get_running_loop()
        scheduled = []
        submit_callback = running_loop.call_soon_threadsafe

        def record_callback(*args, **kwargs):
            scheduled.append(args[0])
            return submit_callback(*args, **kwargs)

        observer = asyncio.create_task(job.wait())
        await asyncio.sleep(0)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer

        monkeypatch.setattr(running_loop, 'call_soon_threadsafe', record_callback)
        released.set_result(None)
        assert job.result(timeout=2) == 42
        # Wait for the background event loop to finish publishing the result.
        assert jobs.submit(asyncio.sleep(0)).result(timeout=2) is None
        assert scheduled == []

    try:
        job = jobs.submit(run_job(), key='shared')
        assert entered.wait(2)
        asyncio.run(scenario(job))
    finally:
        if not released.done():
            released.set_result(None)
        jobs.close()


def test_shared_job_observer_limit_recovers_when_a_caller_leaves(monkeypatch):
    monkeypatch.setattr(background, '_JOB_OBSERVER_LIMIT', 1)
    held = Future()
    jobs = BackgroundJobs()

    async def run_job():
        await asyncio.wrap_future(held)
        return 42

    async def scenario(job):
        current = asyncio.create_task(job.wait())
        await asyncio.sleep(0)
        with pytest.raises(BlockingIOError):
            await job.wait()

        current.cancel()
        with pytest.raises(asyncio.CancelledError):
            await current
        assert not job.done()
        replacement = asyncio.create_task(job.wait())
        await asyncio.sleep(0)
        held.set_result(None)
        assert await asyncio.wait_for(replacement, 2) == 42

    try:
        asyncio.run(scenario(jobs.submit(run_job(), key='shared')))
    finally:
        if not held.done():
            held.set_result(None)
        jobs.close()


def test_cancelled_running_job_holds_admission_during_async_cleanup(monkeypatch):
    monkeypatch.setattr(background, '_SUBMISSION_LIMIT', 1)
    entered = Event()
    cleaning = Event()
    released = Future()
    drained = Event()
    jobs = BackgroundJobs()

    async def run_job():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await asyncio.wrap_future(released)
            # The job's completion callback runs before the second loop turn.
            loop = asyncio.get_running_loop()
            loop.call_soon(loop.call_soon, drained.set)

    async def recovery():
        return 'recovered'

    try:
        future = jobs.submit(run_job())
        assert entered.wait(2)
        assert future.cancel()
        assert cleaning.wait(2)
        with pytest.raises(BlockingIOError):
            jobs.submit(recovery())

        released.set_result(None)
        assert drained.wait(2)
        assert jobs.submit(recovery()).result(timeout=2) == 'recovered'
    finally:
        if not released.done():
            released.set_result(None)
        jobs.close()


def test_cancelled_background_io_still_holds_its_backing_queue_slot(monkeypatch):
    release = Event()
    cancelled_work_ran = Event()
    submitted = []
    original_submit = ThreadPoolExecutor.submit

    def submit(pool, fn, *args, **kwargs):
        submitted.append(fn)
        return original_submit(pool, fn, *args, **kwargs)

    monkeypatch.setattr(ThreadPoolExecutor, 'submit', submit)
    jobs = BackgroundJobs()

    async def scenario():
        loop = asyncio.get_running_loop()
        held = [loop.run_in_executor(None, release.wait, 5) for _ in range(4)]
        queued = [loop.run_in_executor(None, cancelled_work_ran.set) for _ in range(4)]
        try:
            for future in queued:
                future.cancel()
            await asyncio.sleep(0)

            for _ in range(20):
                with pytest.raises(BlockingIOError):
                    loop.run_in_executor(None, cancelled_work_ran.set)
            assert len(submitted) == 8
        finally:
            release.set()
            await asyncio.gather(*held)

        # After the cancelled work items drain, all workers are reusable.
        assert await asyncio.wait_for(loop.run_in_executor(None, lambda: 'available'), 2) == 'available'
        assert not cancelled_work_ran.is_set()

    try:
        jobs.submit(scenario()).result(timeout=7)
    finally:
        release.set()
        jobs.close()


def test_distinct_legacy_jobs_share_one_bounded_submission_budget(monkeypatch):
    release = Event()
    processed = Event()
    first_finished = Event()
    completed = Event()
    submitted = []
    original_submit = ThreadPoolExecutor.submit

    def submit(pool, fn, *args, **kwargs):
        submitted.append(fn)
        return original_submit(pool, fn, *args, **kwargs)

    def observe_execution(event):
        if event.job_id == 'legacy-00':
            first_finished.set()
        elif event.job_id == 'recovery':
            completed.set()

    async def mark_submission_pass():
        processed.set()

    monkeypatch.setattr(ThreadPoolExecutor, 'submit', submit)
    jobs = BackgroundJobs()
    scheduler = jobs.scheduler
    trigger = DateTrigger(run_date=datetime.now(timezone.utc))
    for index in range(40):
        scheduler.add_job(release.wait, trigger, args=(5,), id=f'legacy-{index:02}', executor='legacy',
                          misfire_grace_time=None)
    scheduler.add_job(mark_submission_pass, trigger, id='marker', misfire_grace_time=None)
    scheduler.add_listener(observe_execution, EVENT_JOB_EXECUTED)

    try:
        scheduler.start()
        assert processed.wait(3), 'Scheduler did not process the submission burst'
        assert len(submitted) == 20
        release.set()
        assert first_finished.wait(3), 'An admitted job did not complete'
        scheduler.add_job(lambda: None, DateTrigger(), id='recovery', executor='legacy', misfire_grace_time=None)
        assert completed.wait(3), 'Legacy jobs did not resume after releasing the workers'
    finally:
        release.set()
        jobs.close()


@pytest.mark.parametrize('scheduled', [False, True], ids=['default-executor', 'legacy-scheduler'])
def test_shutdown_deadline_preserves_worker_owner_until_work_drains(scheduled):
    entered = Event()
    release = Event()
    finished = Event()

    def hold():
        entered.set()
        release.wait(5)
        finished.set()

    async def local_io():
        await asyncio.to_thread(hold)

    jobs = BackgroundJobs()
    try:
        if scheduled:
            jobs.scheduler.add_job(hold, DateTrigger(), executor='legacy', misfire_grace_time=None)
            jobs.scheduler.start()
        else:
            jobs.submit(local_io())
        assert entered.wait(2), 'Executor did not reach the operation'

        with pytest.raises(TimeoutError, match='Background jobs did not finish'):
            jobs.close(timeout=0.01)
        assert not finished.is_set()
    finally:
        release.set()
        jobs.close()
    assert finished.is_set()


@pytest.fixture
def scheduled_updates(app_config, monkeypatch):
    monkeypatch.setattr(plexpy, 'WS_CONNECTED', True)
    monkeypatch.setattr(plexpy, 'NOTIFY_QUEUE', Queue())
    app_config.PMS_IP = '127.0.0.1'
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.PMS_PLATFORM = 'Linux'
    app_config.PMS_UPDATE_CHANNEL = 'plex'
    app_config.MONITOR_PMS_UPDATES = 1
    app_config.WEBSOCKET_MONITOR_PING_PONG = 0

    jobs = BackgroundJobs()
    monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
    monkeypatch.setattr(plexpy, 'SCHED', jobs.scheduler)
    plexpy.initialize_scheduler()
    try:
        yield jobs
    finally:
        if jobs.scheduler.running:
            jobs.close()


@pytest.fixture
def live_web(app_config, monkeypatch):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    monkeypatch.setattr(plexpy, 'HTTP_PORT', port)
    monkeypatch.setattr(plexpy, 'PROG_DIR', str(Path(__file__).resolve().parent.parent))
    monkeypatch.setattr(plexpy, 'HTTP_ROOT', plexpy.HTTP_ROOT)
    monkeypatch.setattr(plexpy, 'AUTH_ENABLED', plexpy.AUTH_ENABLED)
    app_config.HTTP_HOST = '127.0.0.1'
    webstart.start()
    try:
        yield port
    finally:
        webstart.stop()


def test_stalled_scheduled_plex_jobs_leave_live_web_responsive(
        upstream, scheduled_updates, live_web):
    saturated = Event()
    exceeded = Event()
    all_released = Event()
    entered = active = 0

    async def receive(outbound):
        nonlocal entered, active
        if outbound.url.path == '/identity':
            return httpx.Response(200, content=b'<MediaContainer version="1.2.3"/>')
        if outbound.url.path == '/status/sessions':
            return httpx.Response(200, content=b'<MediaContainer size="0"/>')

        assert outbound.url.path == '/:/prefs'
        entered += 1
        active += 1
        if entered == 4:
            saturated.set()
        if entered > 4:
            exceeded.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1
            if active == 0:
                all_released.set()

    upstream(receive)
    now = datetime.now(timezone.utc)
    for index in range(4):
        plexpy.SCHED.add_job(activity_pinger.check_server_updates, DateTrigger(run_date=now),
                            id=f'additional-update-{index}', args=(scheduled_updates.plex_client,),
                            misfire_grace_time=None)
    plexpy.SCHED.modify_job(_PLEX_UPDATE_JOB, next_run_time=now)

    assert saturated.wait(5)
    assert not exceeded.wait(0.2)
    assert _get(live_web, '/status')[0] == 200
    response_status, body = _get(live_web, '/get_pms_sessions_json')
    assert response_status == 200
    assert json.loads(json.loads(body)) == {'MediaContainer': {'@size': '0'}}

    webstart.stop()
    assert not all_released.is_set()
    webstart.start()
    assert _get(live_web, '/get_pms_sessions_json')[0] == 200

    scheduled_updates.close()
    assert all_released.is_set()
    assert not exceeded.is_set()


def test_scheduled_plex_update_uses_native_requests_and_notifies(
        upstream, scheduled_updates, app_config):
    requests = []

    async def receive(outbound):
        requests.append((outbound.url.host, outbound.url.path, outbound.headers.get('X-Plex-Token')))
        if outbound.url.path == '/identity':
            return httpx.Response(200, content=b'<MediaContainer version="1.2.3"/>')
        if outbound.url.path == '/:/prefs':
            return httpx.Response(200, content=b'<MediaContainer><Setting id="ButlerUpdateChannel" value="8"/></MediaContainer>')

        assert parse_qs(outbound.url.query.decode()) == {'channel': ['plexpass']}
        return httpx.Response(200, json={
            'computer': {'Linux': {'name': 'Linux', 'version': '1.3.0',
                                   'releases': [{'distro': 'debian', 'build': 'amd64', 'url': 'https://plex.invalid/pkg'}]}},
            'nas': {},
        })

    upstream(receive)
    plexpy.SCHED.modify_job(_PLEX_UPDATE_JOB, next_run_time=datetime.now(timezone.utc))
    notice = plexpy.NOTIFY_QUEUE.get(timeout=5)

    assert notice['notify_action'] == 'on_pmsupdate'
    assert notice['pms_download_info']['update_available'] is True
    assert notice['pms_download_info']['version'] == '1.3.0'
    assert notice['pms_download_info']['download_url'] == 'https://plex.invalid/pkg'
    assert requests == [
        ('plex.invalid', '/identity', 'test-token'),
        ('plex.invalid', '/:/prefs', 'test-token'),
        ('plex.tv', '/api/downloads/5.json', 'test-token'),
    ]
    assert config.Config(app_config._config_file, is_import=True).PMS_VERSION == '1.2.3'


def test_reconnect_polls_keep_web_responsive_and_reconcile_playback(upstream, app_db, app_config,
                                                                 live_web, tmp_path, monkeypatch):
    app_config.PMS_IP = '127.0.0.1'
    app_config.PMS_URL = 'https://plex.invalid'
    app_config.PMS_TOKEN = 'test-token'
    app_config.CACHE_DIR = str(tmp_path)
    app_config.LOGGING_IGNORE_INTERVAL = 0
    app_db.action("INSERT INTO users (user_id, username, keep_history) VALUES (2, 'viewer', 1)")
    app_db.action("INSERT INTO library_sections (section_id, server_id, section_name, keep_history) "
                  "VALUES (1, '', 'TV Shows', 1)")
    monkeypatch.setattr(plexpy, 'WS_CONNECTED', False)
    monkeypatch.setattr(plexpy, 'NOTIFY_QUEUE', Queue())
    monkeypatch.setattr(pmsconnect, '_parent_metadata_cache', {})

    started = Event()
    second_check = Event()
    scheduled_done = Queue()
    handshakes = Queue()
    monkeypatch.setattr(web_socket, 'start', lambda jobs: handshakes.put_nowait(True))
    jobs = BackgroundJobs()
    release = asyncio.Event()
    session_requests = 0

    async def receive(outbound):
        nonlocal session_requests
        assert outbound.headers['X-Plex-Token'] == 'test-token'
        path = outbound.url.path
        if path == '/identity':
            return httpx.Response(200, content=b'<MediaContainer machineIdentifier="server-id" version="1.2.3"/>')
        if path == '/status/sessions':
            session_requests += 1
            if session_requests == 1:
                started.set()
                await release.wait()
                return httpx.Response(200, content=_SESSIONS)
            second_check.set()
            return httpx.Response(200, content=b'<MediaContainer size="0"/>')
        content = {
            '/library/metadata/101': _EPISODE,
            '/library/metadata/10': _SHOW,
            '/library/metadata/11': _SEASON,
        }[path]
        return httpx.Response(200, content=content)

    upstream(receive)
    monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
    monkeypatch.setattr(plexpy, 'SCHED', jobs.scheduler)
    reconnect_job = 'Check for server response'
    jobs.scheduler.add_listener(
        lambda event: scheduled_done.put_nowait(event) if event.job_id == reconnect_job else None,
        EVENT_JOB_EXECUTED | EVENT_JOB_ERROR,
    )

    async def concurrent_check():
        concurrent_started.set()
        await activity_pinger.connect_server(jobs, log=False)

    concurrent_started = Event()
    try:
        plexpy.initialize_scheduler()
        jobs.scheduler.modify_job(reconnect_job, next_run_time=datetime.now(timezone.utc))
        assert started.wait(4), 'The scheduled reconnect did not start a native Plex activity request'
        concurrent = jobs.submit(concurrent_check())
        assert concurrent_started.wait(2)
        assert _get(live_web, '/status')[0] == 200
        status, body = _get(live_web, '/get_server_identity')
        assert status == 200
        assert json.loads(body)['machine_identifier'] == 'server-id'
        assert not second_check.wait(0.15)
        assert handshakes.empty()

        def temporary_session_count():
            return plexpy.database.MonitorDatabase().select_single('SELECT COUNT(*) AS count FROM sessions')

        assert jobs.submit(jobs.run_database(temporary_session_count)).result(timeout=2) == {'count': 0}

        jobs._loop.call_soon_threadsafe(release.set)
        assert scheduled_done.get(timeout=5).exception is None
        concurrent.result(timeout=5)
        assert second_check.is_set()
        assert handshakes.qsize() == 2
        assert not (tmp_path / 'session_metadata' / 'metadata-sessionKey-45.json').exists()

        # Check persisted effects through a connection outside the queue.
        with sqlite3.connect(plexpy.DB_FILE) as connection:
            assert connection.execute('SELECT COUNT(*) FROM sessions').fetchone() == (0,)
            assert connection.execute('SELECT user_id, rating_key FROM session_history').fetchall() == [(2, 101)]
            assert connection.execute('SELECT title FROM session_history_metadata').fetchall() == [('The Signal',)]
        assert [plexpy.NOTIFY_QUEUE.get_nowait()['notify_action'] for _ in range(2)] == ['on_play', 'on_stop']
    finally:
        jobs._loop.call_soon_threadsafe(release.set)
        jobs.close()


def test_server_down_callback_awaits_plex_token_on_native_scheduler(upstream, scheduled_updates,
                                                               app_config, app_db, live_web, monkeypatch):
    app_config.WEBSOCKET_MONITOR_PING_PONG = 0
    app_config.NOTIFY_SERVER_CONNECTION_THRESHOLD = 5
    monkeypatch.setattr(plexpy, 'PLEX_SERVER_UP', True)
    monkeypatch.setattr(plexpy, 'PLEXTV_BAD_TOKEN', None)
    started = Event()
    release = asyncio.Event()
    jobs = scheduled_updates

    async def receive(outbound):
        assert outbound.url.host == 'plex.tv'
        assert outbound.url.path == '/api/v2/ping'
        assert outbound.headers['X-Plex-Token'] == 'test-token'
        started.set()
        await release.wait()
        return httpx.Response(401)

    upstream(receive)
    # A short disconnect cancels its own delayed alert on reconnect.
    web_socket.on_disconnect()
    assert jobs.scheduler.get_job('on_intdown') is not None
    web_socket.on_connect()
    assert jobs.scheduler.get_job('on_intdown') is None
    assert plexpy.NOTIFY_QUEUE.empty()

    app_config.NOTIFY_SERVER_CONNECTION_THRESHOLD = 0
    try:
        web_socket.on_disconnect()
        assert started.wait(4), 'The server-down callback did not use native Plex HTTP'
        assert _get(live_web, '/status')[0] == 200
        assert plexpy.NOTIFY_QUEUE.empty()
    finally:
        jobs._loop.call_soon_threadsafe(release.set)

    assert plexpy.NOTIFY_QUEUE.get(timeout=4) == {'notify_action': 'on_tokenexpired'}
    assert plexpy.NOTIFY_QUEUE.get(timeout=4) == {'notify_action': 'on_intdown'}
    assert plexpy.PLEXTV_BAD_TOKEN == 'test-token'


def test_reconnect_admission_failure_preserves_sessions_for_retry(app_db, app_config, tmp_path, monkeypatch):
    app_config.CACHE_DIR = str(tmp_path)
    app_db.action("INSERT INTO sessions (session_key, rating_key, state) VALUES (45, 101, 'playing')")
    listener_started = Event()

    async def busy(*args, **kwargs):
        raise BlockingIOError('local downstream pool is at capacity')

    monkeypatch.setattr(pmsconnect.PmsConnect, 'get_current_activity_async', busy)
    monkeypatch.setattr(web_socket, 'start', lambda jobs: listener_started.set())
    jobs = BackgroundJobs()
    try:
        jobs.submit(activity_pinger.connect_server(jobs)).result(timeout=4)
        assert listener_started.is_set()
        with sqlite3.connect(plexpy.DB_FILE) as connection:
            assert connection.execute('SELECT session_key, state FROM sessions').fetchall() == [(45, 'playing')]
    finally:
        jobs.close()
