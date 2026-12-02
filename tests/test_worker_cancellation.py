import asyncio
from threading import Event

from anyio import to_thread
import pytest
from starlette.responses import Response

from plexpy import database, webapp, webstate
from plexpy.executor import BoundedThreadPool
from plexpy.webserve import WebInterface
from tests.web_helpers import asgi_client, make_app


@pytest.mark.parametrize('workload', ['web', 'integration', 'default'])
def test_raw_asyncio_cancellation_does_not_release_running_worker(workload):
    async def scenario():
        loop = asyncio.get_running_loop()
        occupied = asyncio.Event()
        another_waiting = asyncio.Event()
        release = Event()
        workers = webstate.RequestWorkers(1, 1)
        state = webstate.RequestState(workers=workers, external_workers=workers)

        def held_operation():
            loop.call_soon_threadsafe(occupied.set)
            return release.wait(5)

        @webstate.external_io
        def legacy_operation(operation):
            return operation()

        def run(operation):
            if workload == 'integration':
                return webstate.invoke(legacy_operation, operation)
            if workload == 'web':
                return webstate.run_blocking(operation)
            return to_thread.run_sync(operation)

        async def next_request():
            another_waiting.set()
            return await run(lambda: release.is_set())

        if workload == 'default':
            to_thread.current_default_thread_limiter().total_tokens = 1

        with webstate.request_context(state):
            first = asyncio.create_task(run(held_operation))
            second = None
            try:
                await asyncio.wait_for(occupied.wait(), 2)
                first.cancel()
                await asyncio.sleep(0)
                first.cancel()
                second = asyncio.create_task(next_request())
                await asyncio.wait_for(another_waiting.wait(), 2)
                assert not first.done()
                assert not second.done()

                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(first, 2)
                assert await asyncio.wait_for(second, 2) is True
            finally:
                release.set()
                if second is not None:
                    await asyncio.gather(first, second, return_exceptions=True)
                else:
                    await asyncio.gather(first, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize('workload', ['local', 'integration', 'database'])
def test_saturated_downstream_queue_declines_excess_work_without_delaying_liveness(
    workload, app_config, monkeypatch,
):
    monkeypatch.setattr(webapp, '_SYNC_WORKERS', 1)
    monkeypatch.setattr(webapp, '_PENDING_SYNC_OPERATIONS', 1)
    monkeypatch.setattr(database, '_INTERACTIVE_WORKERS', 1)
    monkeypatch.setattr(database, '_PENDING_OPERATIONS', 1)
    entered, release = Event(), Event()
    operations = []

    @webstate.expose
    def held_route(self, name):
        operations.append(name)
        if name == 'first':
            entered.set()
            assert release.wait(5), 'downstream worker was never released'
        return b'complete'

    if workload == 'integration':
        held_route = webstate.external_io(held_route)
    elif workload == 'database':
        held_route = webstate.database_read(held_route)
    monkeypatch.setattr(WebInterface, 'held_route', held_route, raising=False)

    async def scenario():
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            async def run(name):
                return await browser.get('/held_route', params={'name': name})

            first = asyncio.create_task(run('first'))
            pending = []
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                cancelled_waiter = asyncio.create_task(run('cancelled waiter'))
                pending.append(cancelled_waiter)
                await asyncio.sleep(0)

                async with asyncio.timeout(2):
                    health, excess = await asyncio.gather(browser.get('/status'), run('excess'))
                assert health.json() == {'result': 'success', 'message': 'Ok'}
                assert excess.status_code == 503
                assert excess.headers['Cache-Control'] == 'no-store'

                cancelled_waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled_waiter
                replacement = asyncio.create_task(run('replacement'))
                pending.append(replacement)
                await asyncio.sleep(0)

                first.cancel()
                await asyncio.sleep(0)
                first.cancel()
                another_excess = await asyncio.wait_for(run('another excess'), 2)
                assert another_excess.status_code == 503
                assert operations == ['first']

                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await first
                result = await asyncio.wait_for(replacement, 2)
                assert result.content == b'complete'
                assert (await run('recovered')).status_code == 200
                assert operations == ['first', 'replacement', 'recovered']
            finally:
                release.set()
                await asyncio.gather(first, *pending, return_exceptions=True)

    asyncio.run(scenario())


def test_executor_keeps_cancelled_backing_item_in_its_admission_budget():
    entered, release = Event(), Event()
    executed = []

    def hold():
        entered.set()
        assert release.wait(5), 'executor worker was never released'

    async def scenario():
        loop = asyncio.get_running_loop()
        pool = BoundedThreadPool(max_workers=1, thread_name_prefix='test')
        loop.set_default_executor(pool)
        running = loop.run_in_executor(None, hold)
        try:
            assert await to_thread.run_sync(entered.wait, 2)
            abandoned = loop.run_in_executor(None, executed.append, 'abandoned')
            abandoned.cancel()
            await asyncio.sleep(0)

            for _ in range(250):
                with pytest.raises(BlockingIOError):
                    loop.run_in_executor(None, executed.append, 'excess')
            # Inspect the backing executor independently of running callables.
            assert pool._work_queue.qsize() == 1
        finally:
            release.set()
            await running

    asyncio.run(scenario())
    assert executed == []


def test_temporary_download_overflow_cleans_its_file_before_reply(app_config, tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, '_TEMPORARY_FILE_LIMIT', 1)

    async def scenario():
        streaming = asyncio.Event()

        class HeldDownload(Response):
            async def __call__(self, scope, receive, send):
                streaming.set()
                await asyncio.Future()

        @webstate.expose
        def download(self, name):
            path = tmp_path / name
            path.write_bytes(b'download')
            webstate.on_response_close(path.unlink)
            if name == 'first':
                return HeldDownload(b'download')
            return webstate.serve_file(path)

        monkeypatch.setattr(WebInterface, 'download', download, raising=False)
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            first = asyncio.create_task(browser.get('/download', params={'name': 'first'}))
            try:
                await asyncio.wait_for(streaming.wait(), 2)
                overload = await asyncio.wait_for(browser.get('/download', params={'name': 'overflow'}), 2)
                assert overload.status_code == 503
                assert [path.name for path in tmp_path.iterdir()] == ['first']
            finally:
                first.cancel()
                await asyncio.sleep(0)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first

            assert list(tmp_path.iterdir()) == []
            recovered = await browser.get('/download', params={'name': 'recovered'})
            assert recovered.content == b'download'
            assert list(tmp_path.iterdir()) == []

    asyncio.run(scenario())
