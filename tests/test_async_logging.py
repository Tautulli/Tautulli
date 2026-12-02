import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
import json
import linecache
import logging
import os
from pathlib import Path
import socket
from threading import Event, get_ident
from urllib.parse import urlencode

import pytest
from apscheduler.events import EVENT_JOB_ERROR
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from python_multipart.multipart import MultipartParser

import plexpy
from plexpy import logger, webstart, webstate
from plexpy.webserve import WebInterface
from tests.test_web_server import _get, no_network
from tests.web_helpers import asgi_client, make_app


@pytest.fixture
def log_directory(app_config, monkeypatch, tmp_path):
    logger._stop_delivery()
    monkeypatch.setattr(logger, "initHooks", lambda: None)
    monkeypatch.setattr(plexpy, "DEV", False)
    monkeypatch.setattr(plexpy, "PROG_DIR", str(Path(__file__).resolve().parent.parent))
    logger.initLogger(log_dir=tmp_path, verbose=True)
    try:
        yield tmp_path
    finally:
        logger._stop_delivery()
        logger.initLogger()


def _hold_api_log(monkeypatch, text):
    started = Event()
    release = Event()
    emit = logger.handlers.RotatingFileHandler.emit

    def gated_emit(handler, record):
        if handler.baseFilename.endswith(logger.FILENAME_API) and text in record.getMessage():
            started.set()
            if not release.wait(10):
                raise AssertionError("The test did not release the log sink")
        emit(handler, record)

    monkeypatch.setattr(logger.handlers.RotatingFileHandler, "emit", gated_emit)
    return started, release


def test_stalled_api_file_log_does_not_pause_liveness(log_directory, app_config, monkeypatch):
    started, release = _hold_api_log(monkeypatch, "API called with kwargs")
    api_key = "log-test-key".ljust(32, "x")
    monkeypatch.setattr(logger, "_BLACKLIST_WORDS", {api_key})
    app_config.API_ENABLED = 1
    app_config.API_KEY = api_key
    app_config.LOG_BLACKLIST = 1
    app_config.HTTP_HOST = "127.0.0.1"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    monkeypatch.setattr(plexpy, "HTTP_PORT", port)

    webstart.start()
    try:
        with ThreadPoolExecutor(max_workers=1) as browser:
            query = urlencode({"cmd": "get_date_formats", "apikey": api_key})
            api = browser.submit(_get, port, f"/api/v2?{query}")
            try:
                assert started.wait(4), "The real API request never reached the file sink"
                code, body = _get(port, "/status")
                assert code == 200
                assert json.loads(body)["result"] == "success"
                assert api.result(timeout=2)[0] == 200
            finally:
                release.set()
    finally:
        webstart.stop()
        logger._stop_delivery()

    api_log = (log_directory / logger.FILENAME_API).read_text()
    assert "API called with kwargs" in api_log
    assert "*" * 16 in api_log
    assert api_key not in api_log
    assert "API called with kwargs" not in (log_directory / logger.FILENAME).read_text()


def test_saturated_log_queue_drops_excess_and_reconfiguration_drains_it(
        log_directory, monkeypatch, capsys):
    started, release = _hold_api_log(monkeypatch, "holding the writer")
    monkeypatch.setattr(logger, "_LOG_QUEUE_CAPACITY", 3)
    logger.start_async()
    logger.api_info("holding the writer")

    def log_burst():
        for number in range(8):
            logger.api_info("pending %d", number)

    with ThreadPoolExecutor(max_workers=1) as producer:
        try:
            assert started.wait(4), "The writer never reached the blocked sink"
            producer.submit(log_burst).result(timeout=2)
        finally:
            release.set()

    new_directory = log_directory / "after-reconfigure"
    new_directory.mkdir()
    logger.initLogger(log_dir=new_directory, verbose=False)
    logger.api_debug("filtered after reconfigure")
    logger.api_warning("survives shutdown")
    logger._stop_delivery()

    old_log = (log_directory / logger.FILENAME_API).read_text()
    assert [line.rsplit(" : ", 1)[1] for line in old_log.splitlines()] == [
        "holding the writer", "pending 0", "pending 1", "pending 2",
    ]
    new_log = (new_directory / logger.FILENAME_API).read_text()
    assert "survives shutdown" in new_log
    assert "filtered after reconfigure" not in new_log
    assert "Logging error" not in capsys.readouterr().err


def test_reconfigure_and_shutdown_return_when_saturated_sink_remains_blocked(
        log_directory, monkeypatch):
    started, release = _hold_api_log(monkeypatch, "holding the writer")
    monkeypatch.setattr(logger, "_LOG_QUEUE_CAPACITY", 1)
    monkeypatch.setattr(logger, "_LOG_CONTROL_TIMEOUT", 0.1)
    logger.start_async()
    logger.api_info("holding the writer")

    new_directory = log_directory / "after-reconfigure"
    new_directory.mkdir()
    with ThreadPoolExecutor(max_workers=1) as supervisor:
        try:
            assert started.wait(4), "The writer never reached the blocked sink"
            logger.api_info("accepted before shutdown")
            supervisor.submit(logger.initLogger, log_dir=new_directory).result(timeout=2)
            supervisor.submit(logger.shutdown).result(timeout=2)
            assert not (new_directory / logger.FILENAME_API).exists()
        finally:
            release.set()

    monkeypatch.setattr(logger, "_LOG_CONTROL_TIMEOUT", 2)
    assert logger._stop_delivery()
    assert "accepted before shutdown" in (log_directory / logger.FILENAME_API).read_text()
    assert (new_directory / logger.FILENAME_API).exists()


@contextmanager
def _managed_logs():
    logger.start_async()
    # pytest installs its own synchronous log handlers on the application logger.
    external = [handler for handler in logger.logger.handlers if handler is not logger._delivery]
    for handler in external:
        logger.logger.removeHandler(handler)
    try:
        yield
    finally:
        logger._stop_delivery()
        for handler in external:
            logger.logger.addHandler(handler)


@pytest.mark.parametrize('development', [False, True])
def test_exception_source_lookup_leaves_liveness_responsive(
    development, log_directory, app_config, monkeypatch,
):
    secret = 'private-test-credential'
    label = ContextVar('label', default='wrong request context')
    monkeypatch.setattr(logger, '_BLACKLIST_WORDS', {secret})
    app_config.LOG_BLACKLIST = 1
    if development:
        # Exercise browser traceback formatting independently of diagnostics.
        monkeypatch.setattr(logger, 'exception', lambda *args, **kwargs: None)

    class ContextError(RuntimeError):
        def __str__(self):
            return f'{label.get()} {secret}'

    source = log_directory / 'error_source.py'
    source.write_text('async def fail(self):\n    label.set("request diagnostic")\n    raise ContextError()\n')
    namespace = {'label': label, 'ContextError': ContextError}
    exec(compile(source.read_text(), str(source), 'exec'), namespace)
    monkeypatch.setattr(WebInterface, 'test_error', webstate.expose(namespace['fail']), raising=False)

    lookup, release = Event(), Event()
    origin = []
    original_stat = os.stat

    async def exercise():
        loop_thread = get_ident()

        def held_stat(path, *args, **kwargs):
            if path == str(source):
                origin.append(get_ident())
                lookup.set()
                if get_ident() != loop_thread:
                    assert release.wait(5), 'exception source lookup was never released'
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, 'stat', held_stat)
        app = make_app(app_config, monkeypatch, http_environment='development' if development else 'production')
        async with asgi_client(app) as browser:
            pending = asyncio.create_task(browser.get('/test_error'))
            try:
                assert await asyncio.to_thread(lookup.wait, 2), 'no cold traceback source lookup occurred'
                health = await asyncio.wait_for(browser.get('/status'), 2)
                assert health.json() == {'result': 'success', 'message': 'Ok'}
                if development:
                    assert not pending.done()
                else:
                    assert (await asyncio.wait_for(asyncio.shield(pending), 2)).status_code == 500
            finally:
                release.set()
                response = await pending

            assert response.status_code == 500
            if development:
                assert 'ContextError: request diagnostic' in response.json()['message']
                assert 'raise ContextError()' in response.json()['message']
            else:
                assert response.json()['message'] == 'The server encountered an unexpected condition.'

        assert origin and loop_thread not in origin

    linecache.cache.pop(str(source), None)
    with _managed_logs():
        asyncio.run(exercise())
    if not development:
        text = (log_directory / logger.FILENAME).read_text()
        assert 'ContextError: request diagnostic ' + 16 * '*' in text
        assert 'raise ContextError()' in text
        assert secret not in text


def test_bad_log_format_does_not_stop_delivery_or_expose_credentials(log_directory):
    with _managed_logs():
        logger.warning('bad format %d', 'private-value')
        logger.warning('delivery after a failed format')

    text = (log_directory / logger.FILENAME).read_text()
    assert 'delivery after a failed format' in text
    assert 'private-value' not in text


def test_runtime_dependency_diagnostics_use_the_managed_log_writer(log_directory, app_config, monkeypatch):
    secret = 'dependency-test-token'
    monkeypatch.setattr(logger, '_BLACKLIST_WORDS', {secret})
    app_config.LOG_BLACKLIST = 1
    emit = logger.handlers.RotatingFileHandler.emit
    diagnostic_threads = []
    direct = []

    def observe_output(handler, record):
        if record.name.startswith(('apscheduler.', 'python_multipart.')) and record.levelno >= logging.WARNING:
            diagnostic_threads.append(get_ident())
        emit(handler, record)

    class ObserveFallback(logging.Handler):
        def emit(self, record):
            if record.name.startswith(('apscheduler.', 'python_multipart.')) and record.levelno >= logging.WARNING:
                direct.append(get_ident())

    async def exercise():
        failure_reported = asyncio.Event()

        async def fail():
            raise RuntimeError(secret)

        scheduler = AsyncIOScheduler()
        scheduler.add_listener(lambda event: failure_reported.set(), EVENT_JOB_ERROR)
        scheduler.add_job(fail, trigger=DateTrigger())
        scheduler.start()
        try:
            await asyncio.wait_for(failure_reported.wait(), 2)
            MultipartParser(b'example').logger.warning('multipart diagnostic %s', secret)
        finally:
            scheduler.shutdown()
            await asyncio.sleep(0)

    monkeypatch.setattr(logger.handlers.RotatingFileHandler, 'emit', observe_output)
    sink = ObserveFallback()
    root_logger = logging.getLogger()
    root_logger.addHandler(sink)
    try:
        with _managed_logs():
            asyncio.run(exercise())
    finally:
        root_logger.removeHandler(sink)

    log = (log_directory / logger.FILENAME).read_text()
    assert 'RuntimeError: ' + 16 * '*' in log
    assert 'multipart diagnostic ' + 16 * '*' in log
    assert secret not in log
    assert direct == []
    assert len(diagnostic_threads) == 2 and get_ident() not in diagnostic_threads
