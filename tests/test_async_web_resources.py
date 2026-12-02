import asyncio
from threading import Event, get_ident

import anyio
import pytest
from starlette import formparsers
from starlette.middleware.gzip import GZipResponder
from starlette.responses import Response

from plexpy import webapp, webstate
from plexpy.webserve import WebInterface
from tests.web_helpers import asgi_client, make_app


def test_interrupted_multipart_upload_closes_rolled_file_before_releasing_admission(app_config, monkeypatch):
    monkeypatch.setattr(webapp, '_FORM_WORK_LIMIT', 1)
    monkeypatch.setattr(formparsers.MultiPartParser, 'spool_max_size', 64)
    close_started, release_close = Event(), Event()
    files = []

    @webstate.expose
    def submit(self, text='uploaded'):
        if webstate.request.method == 'GET':
            return webstate.request.session.ensure_token()
        return text

    monkeypatch.setattr(WebInterface, 'submit', submit, raising=False)
    original_spool = formparsers.SpooledTemporaryFile

    async def scenario():
        loop_thread = get_ident()
        awaiting_body = asyncio.Event()

        class HeldSpool(original_spool):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                files.append(self)

            def close(self):
                assert get_ident() != loop_thread
                assert self._rolled
                close_started.set()
                assert release_close.wait(5), 'the upload close was never released'
                super().close()

        monkeypatch.setattr(formparsers, 'SpooledTemporaryFile', HeldSpool)

        async def interrupted_body():
            yield (b'--test\r\nContent-Disposition: form-data; name="file"; filename="data"\r\n\r\n'
                   + b'x' * 1024)
            awaiting_body.set()
            await asyncio.Future()

        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            token = (await browser.get('/submit')).text
            accepted = {'X-CSRF-Token': token}
            uploading = asyncio.create_task(browser.post(
                '/submit', content=interrupted_body(),
                headers=accepted | {'Content-Type': 'multipart/form-data; boundary=test'},
            ))
            try:
                await asyncio.wait_for(awaiting_body.wait(), 2)
                uploading.cancel()
                assert await asyncio.to_thread(close_started.wait, 2)
                uploading.cancel()
                async with asyncio.timeout(2):
                    excess = await browser.post('/submit', data={'text': 'queued'}, headers=accepted)
                    health = await browser.get('/status')
                assert excess.status_code == 503
                assert health.json() == {'result': 'success', 'message': 'Ok'}
                assert not files[0].closed
            finally:
                release_close.set()
                with pytest.raises(asyncio.CancelledError):
                    await uploading

            assert files[0].closed
            recovered = await browser.post('/submit', data={'text': 'ready'}, headers=accepted)
            assert recovered.text == 'ready'

    asyncio.run(scenario())


def test_cancelled_file_open_finishes_cleanup_before_releasing_admission(app_config, tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, '_FILE_WORK_LIMIT', 1)
    path = tmp_path / 'download.bin'
    path.write_bytes(b'file bytes')
    original_open = anyio.open_file
    opened_files = []

    @webstate.expose
    def download(self):
        return webstate.serve_file(path)

    monkeypatch.setattr(WebInterface, 'download', download, raising=False)

    async def scenario():
        opened, release = asyncio.Event(), asyncio.Event()

        async def held_open(*args, **kwargs):
            file = await original_open(*args, **kwargs)
            opened_files.append(file)
            opened.set()
            await release.wait()
            return file

        monkeypatch.setattr(anyio, 'open_file', held_open)
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            loading = asyncio.create_task(browser.get('/download'))
            try:
                await asyncio.wait_for(opened.wait(), 2)
                loading.cancel()
                await asyncio.sleep(0)
                loading.cancel()
                async with asyncio.timeout(2):
                    excess = await browser.get('/download')
                    health = await browser.get('/status')
                assert excess.status_code == 503
                assert health.json() == {'result': 'success', 'message': 'Ok'}
                assert not opened_files[0].wrapped.closed
            finally:
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await loading

            assert opened_files[0].wrapped.closed
            recovered = await browser.get('/download')
            assert recovered.content == b'file bytes'
            assert all(file.wrapped.closed for file in opened_files)

    asyncio.run(scenario())


def test_compression_overload_is_reported_before_a_response_starts(app_config, monkeypatch):
    monkeypatch.setattr(webapp, '_COMPRESSION_WORK_LIMIT', 1)
    payload = b'x' * (256 * 1024)
    compressing, release = Event(), Event()
    original_compress = GZipResponder._compress_body

    @webstate.expose
    async def large_response(self):
        return Response(payload, media_type='text/plain')

    def held_compression(self, body, more_body):
        if body == payload:
            compressing.set()
            assert release.wait(5), 'compression was never released'
        return original_compress(self, body, more_body)

    monkeypatch.setattr(WebInterface, 'large_response', large_response, raising=False)
    monkeypatch.setattr(GZipResponder, '_compress_body', held_compression)

    async def scenario():
        async with asgi_client(make_app(app_config, monkeypatch)) as browser:
            first = asyncio.create_task(browser.get('/large_response'))
            try:
                assert await asyncio.to_thread(compressing.wait, 2)
                async with asyncio.timeout(2):
                    excess = await browser.get('/large_response')
                    identity = await browser.get('/large_response', headers={'Accept-Encoding': 'identity'})
                    health = await browser.get('/status')
                assert excess.status_code == 503
                assert 'Content-Encoding' not in excess.headers
                assert identity.content == payload
                assert health.json() == {'result': 'success', 'message': 'Ok'}
            finally:
                release.set()
                completed = await first

            assert completed.headers['Content-Encoding'] == 'gzip'
            assert completed.content == payload
            recovered = await browser.get('/large_response')
            assert recovered.headers['Content-Encoding'] == 'gzip'
            assert recovered.content == payload

    asyncio.run(scenario())
