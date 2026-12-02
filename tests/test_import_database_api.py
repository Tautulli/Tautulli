import asyncio
from contextlib import closing
import sqlite3
from threading import Event, current_thread

import pytest

import plexpy
from plexpy import activity_processor, database
from plexpy.background import BackgroundJobs
from tests.web_helpers import asgi_client, make_app


@pytest.fixture
def database_jobs(app_config, tmp_path, monkeypatch):
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    cache = tmp_path / 'cache'
    cache.mkdir()
    app_config.CACHE_DIR = str(cache)

    jobs = BackgroundJobs()
    monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
    try:
        yield jobs, cache
    finally:
        jobs.close()


def _make_source(app_db, tmp_path):
    app_db.action('CREATE TABLE import_probe (id INTEGER PRIMARY KEY AUTOINCREMENT, marker TEXT)')
    app_db.action("INSERT INTO import_probe (marker) VALUES ('before')")
    source = tmp_path / 'external.db'
    with closing(sqlite3.connect(source)) as connection:
        app_db.connection.backup(connection)
        connection.execute("UPDATE version_info SET value = 'v2.16.0' WHERE key = 'version'")
        connection.execute("UPDATE import_probe SET marker = 'imported'")
        connection.commit()
    return source


def _marker(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute('SELECT marker FROM import_probe').fetchone()[0]


def test_invalid_api_import_validates_and_removes_its_staging(app_config, database_jobs, tmp_path, monkeypatch):
    _, cache = database_jobs
    source = tmp_path / 'not_a_database.db'
    source.write_text('this is not a sqlite file')

    async def scenario():
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            answer = await browser.post('/api/v2', data={
                'cmd': 'import_database', 'apikey': app_config.API_KEY,
                'database_path': str(source), 'method': 'merge',
            })
        response = answer.json()['response']
        assert response['result'] == 'error'
        assert response['message'] == 'Invalid database specified'

    asyncio.run(scenario())
    assert list(cache.iterdir()) == []


def test_cancelled_api_import_keeps_its_stage_until_validation_stops(
    app_config, app_db, database_jobs, tmp_path, monkeypatch,
):
    jobs, cache = database_jobs
    source = _make_source(app_db, tmp_path)
    entered, release = Event(), Event()

    def validate(database=None):
        assert current_thread().name.startswith('SQLite request')
        entered.set()
        assert release.wait(5), 'the request validation was never released'
        assert _marker(database) == 'imported'
        return 'success'

    def unexpected_import(*args, **kwargs):
        pytest.fail('cancelled validation must not submit an import')

    monkeypatch.setattr(database, 'validate_database', validate)
    monkeypatch.setattr(jobs, 'submit_database_job', unexpected_import)

    async def scenario():
        params = {'cmd': 'import_database', 'apikey': app_config.API_KEY,
                  'database_path': str(source), 'method': 'overwrite'}
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            request = asyncio.create_task(browser.post('/api/v2', data=params))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                request.cancel()
                await asyncio.sleep(0)
                request.cancel()
                assert not request.done()
                assert len(list(cache.glob('*.import.db'))) == 1
            finally:
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await request

    asyncio.run(scenario())
    assert list(cache.iterdir()) == []
    assert _marker(app_db.filename) == 'before'


def test_api_import_owns_its_stage_until_commit_and_rejects_same_filename(
    app_config, app_db, database_jobs, tmp_path, monkeypatch,
):
    jobs, cache = database_jobs
    source = _make_source(app_db, tmp_path)
    backup_calls = []
    entered, release = Event(), Event()
    original_copy = database._copy_imported_rows

    def gated_copy(db, method):
        assert current_thread().name.startswith('SQLite background')
        assert database.IS_IMPORTING
        assert method == 'overwrite'
        entered.set()
        assert release.wait(5), 'the running import was never released'
        original_copy(db, method)

    monkeypatch.setattr(database, '_copy_imported_rows', gated_copy)
    monkeypatch.setattr(database, 'make_backup', lambda: backup_calls.append(True) or True)

    async def scenario():
        params = {'cmd': 'import_database', 'apikey': app_config.API_KEY,
                  'method': 'overwrite', 'backup': 'true', 'table_name': 'stale'}
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            try:
                result = await asyncio.wait_for(browser.post(
                    '/api/v2', data=params | {'database_path': str(source)},
                ), 2)
                assert result.json()['response']['result'] == 'success'
                assert await asyncio.to_thread(entered.wait, 2)
                stage, = cache.glob('*.import.db')

                repeated = await browser.post('/api/v2', data=params, files={
                    'database_file': (source.name, source.read_bytes(), 'application/octet-stream'),
                })
                assert repeated.json()['response']['result'] == 'error'
                assert 'could not accept' in repeated.json()['response']['message']
                assert list(cache.glob('*.import.db')) == [stage]
                assert _marker(stage) == 'imported'
                assert _marker(app_db.filename) == 'before'
                assert (await browser.get('/status')).status_code == 200

                with pytest.raises(TimeoutError, match='Background jobs did not finish'):
                    await asyncio.to_thread(jobs.close, timeout=0.01)
                assert database.IS_IMPORTING
                assert stage.exists()
            finally:
                release.set()
                await asyncio.to_thread(jobs.close)

    asyncio.run(scenario())
    assert _marker(app_db.filename) == 'imported'
    assert _marker(source) == 'imported'
    assert backup_calls == [True]
    assert list(cache.iterdir()) == []
    assert not database.IS_IMPORTING


def test_failed_api_import_rolls_back_and_can_retry_on_the_same_worker(
    app_config, app_db, database_jobs, tmp_path, monkeypatch,
):
    jobs, cache = database_jobs
    source = _make_source(app_db, tmp_path)
    submitted = []
    threads = []
    original_submit = jobs.submit_database_job
    original_copy = database._copy_imported_rows

    def submit(*args, **kwargs):
        future = original_submit(*args, **kwargs)
        submitted.append(future)
        return future

    def fail_once(db, method):
        threads.append(current_thread())
        original_copy(db, method)
        if len(threads) == 1:
            raise OSError('simulated import failure before commit')

    monkeypatch.setattr(jobs, 'submit_database_job', submit)
    monkeypatch.setattr(database, '_copy_imported_rows', fail_once)

    async def scenario():
        params = {'cmd': 'import_database', 'apikey': app_config.API_KEY,
                  'database_path': str(source), 'method': 'overwrite'}
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            first = await browser.post('/api/v2', data=params)
            assert first.json()['response']['result'] == 'success'
            with pytest.raises(OSError, match='simulated import failure'):
                await asyncio.wait_for(submitted[0].wait(), 2)
            assert _marker(app_db.filename) == 'before'
            assert not database.IS_IMPORTING
            assert list(cache.iterdir()) == []

            retry = await browser.post('/api/v2', data=params)
            assert retry.json()['response']['result'] == 'success'
            await asyncio.wait_for(submitted[1].wait(), 2)

    asyncio.run(scenario())
    assert len(threads) == 2 and threads[0] is threads[1]
    assert _marker(app_db.filename) == 'imported'
    assert list(cache.iterdir()) == []


def test_api_regroup_is_admitted_while_sqlite_is_busy_and_drains_on_shutdown(
    app_config, app_db, database_jobs, monkeypatch,
):
    jobs, _ = database_jobs
    blocked, release = Event(), Event()
    app_db.action('CREATE TABLE maintenance_probe (name TEXT)')

    def hold():
        blocked.set()
        assert release.wait(5), 'the background database worker was never released'

    def regroup():
        assert current_thread().name.startswith('SQLite background')
        database.MonitorDatabase().action("INSERT INTO maintenance_probe VALUES ('regrouped')")

    monkeypatch.setattr(activity_processor, 'regroup_history', regroup)

    async def scenario():
        jobs.submit(jobs.run_database(hold))
        assert await asyncio.to_thread(blocked.wait, 2)
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            params = {'cmd': 'regroup_history', 'apikey': app_config.API_KEY}
            try:
                accepted = await asyncio.wait_for(browser.post('/api/v2', data=params), 2)
                assert 'Regrouping play history started.' in accepted.json()['response']['message']
                repeated = await browser.post('/api/v2', data=params)
                assert repeated.json()['response']['result'] == 'error'
                assert app_db.select('SELECT name FROM maintenance_probe') == []
                with pytest.raises(TimeoutError, match='Background jobs did not finish'):
                    await asyncio.to_thread(jobs.close, timeout=0.01)
            finally:
                release.set()
                await asyncio.to_thread(jobs.close)

    asyncio.run(scenario())
    assert app_db.select('SELECT name FROM maintenance_probe') == [{'name': 'regrouped'}]
