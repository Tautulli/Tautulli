import asyncio
from contextlib import closing, suppress
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

import plexpy
from plexpy import exporter
from plexpy.background import BackgroundJobs
from tests.test_background_jobs import live_web as live_web
from tests.test_web_server import no_network as no_network


@pytest.mark.parametrize('outcome', ['complete', 'timeout', 'cancel', 'oversize'])
def test_export_streaming_publication_and_cleanup(outcome, app_config, app_db, live_web, monkeypatch, tmp_path):
    # Export preparation uses the model interface. The artwork and public web
    # requests use real loopback HTTP connections.
    root = tmp_path / 'exports'
    app_config.EXPORT_DIR = str(root)
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    monkeypatch.setattr(exporter, '_RESOURCE_LIMIT', 32 * 1024)
    if outcome == 'timeout':
        monkeypatch.setattr(exporter, '_RESOURCE_TIMEOUT', 1)

    initial = b'a' * (16 * 1024)
    final = b'final chunk' if outcome == 'complete' else b'b' * (20 * 1024)

    async def scenario():
        release = asyncio.Event()
        connected = asyncio.Event()
        disconnected = asyncio.Event()

        async def receive(reader, writer):
            try:
                request = await reader.readuntil(b'\r\n\r\n')
                assert request.split()[1] == b'/resource?X-Plex-Token=token'
                writer.write(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n')
                writer.write(f'{len(initial):x}\r\n'.encode() + initial + b'\r\n')
                await writer.drain()
                connected.set()
                if outcome in ('cancel', 'timeout'):
                    assert await reader.read() == b''
                    return
                await release.wait()
                writer.write(f'{len(final):x}\r\n'.encode() + final + b'\r\n0\r\n\r\n')
                await writer.drain()
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()
                disconnected.set()

        def persisted(export_id):
            with closing(sqlite3.connect(app_db.filename)) as db:
                return db.execute('SELECT complete, file_size FROM exports WHERE id=?', (export_id,)).fetchone()

        async def wait_for(check):
            async with asyncio.timeout(4):
                while not (result := check()):
                    await asyncio.sleep(0.01)
                return result

        def staged_bytes():
            for path in root.rglob('*.tmp'):
                with suppress(FileNotFoundError):
                    return path.stat().st_size
            return 0

        async with await asyncio.start_server(receive, '127.0.0.1', 0) as server:
            upstream = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
            item = SimpleNamespace(type='movie', title='Film', ratingKey=413, librarySectionID=12,
                                   thumbUrl=upstream + '/resource?X-Plex-Token=token')
            monkeypatch.setattr(exporter, 'Plex', lambda **_: SimpleNamespace(get_item=lambda _: item))
            jobs = BackgroundJobs()
            monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
            try:
                async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{live_web}', timeout=4) as web:
                    response = await web.get('/api/v2', params={
                        'apikey': app_config.API_KEY, 'cmd': 'export_metadata', 'rating_key': '413',
                        'file_format': 'json', 'metadata_level': '0', 'media_info_level': '0', 'thumb_level': '9',
                    })
                    assert response.status_code == 200, response.text
                    export_id = response.json()['response']['data']['export_id']
                    await asyncio.wait_for(connected.wait(), 3)

                    # A buffering client writes nothing until the server sends
                    # EOF. An early publisher exposes the final filename here.
                    assert await wait_for(staged_bytes) == len(initial)
                    assert not list(root.rglob('*.jpg'))
                    assert persisted(export_id) == (0, 0)
                    assert (await web.get('/status')).status_code == 200
                    assert await asyncio.wait_for(jobs.submit(asyncio.sleep(0, result='ready')).wait(), 2) == 'ready'

                    if outcome == 'cancel':
                        await asyncio.to_thread(jobs.close)
                    else:
                        release.set()
                    await asyncio.wait_for(disconnected.wait(), 3)
                    complete, size = await wait_for(
                        lambda: row if (row := persisted(export_id)) and row[0] else None)
                assert not list(root.rglob('*.tmp'))
                if outcome == 'complete':
                    (artwork,) = root.rglob('*.jpg')
                    (metadata,) = root.rglob('*.json')
                    assert artwork.name == 'Film [413].thumb.jpg'
                    assert artwork.read_bytes() == initial + final
                    assert json.loads(metadata.read_bytes()) == [{
                        'thumbFile': str(artwork.relative_to(metadata.parent)),
                    }]
                    assert (complete, size) == (1, artwork.stat().st_size + metadata.stat().st_size)
                else:
                    assert (complete, size) == (-1, 0)
                    assert not list(root.rglob('*.jpg'))
                    assert not list(root.rglob('*.json'))
            finally:
                release.set()
                await asyncio.to_thread(jobs.close)

    asyncio.run(scenario())
