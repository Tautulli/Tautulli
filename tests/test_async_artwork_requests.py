"""Uncached artwork waits independently of the UI and liveness routes."""

import asyncio
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
import socket
from threading import Event
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from starlette.responses import FileResponse

from plexpy import webapp, webserve
from plexpy.artwork import ArtworkQueueFull, ArtworkRequests
from tests.web_helpers import make_app


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    connect = socket.socket.connect

    def connect_local(sock, address):
        if socket.AF_INET == sock.family and ip_address(address[0]).is_loopback:
            return connect(sock, address)
        raise RuntimeError("Only loopback connections are allowed")

    monkeypatch.setattr(socket.socket, "connect", connect_local)
    monkeypatch.setenv("no_proxy", "127.0.0.1")


@asynccontextmanager
async def artwork_server(app, config, serve_plex):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_config=None, access_log=False))
        upstream = await asyncio.start_server(serve_plex, "127.0.0.1", 0)
        async with upstream:
            config.PMS_URL = f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}"
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        if serving.done():
                            await serving
                            raise AssertionError("Uvicorn exited before serving")
                        await asyncio.sleep(0.01)

                address = f"http://127.0.0.1:{listener.getsockname()[1]}"
                async with httpx.AsyncClient(base_url=address, timeout=10, trust_env=False) as browser:
                    yield browser
            finally:
                server.should_exit = True
                await serving


class PausedPlex:
    def __init__(self, *, immediate=()):
        self.arrived = asyncio.Queue()
        self.disconnected = asyncio.Queue()
        self.release = asyncio.Event()
        self.immediate = immediate

    async def serve(self, reader, writer):
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
            path = urlsplit(request.split(" ", 2)[1])
            assert path.path == "/photo/:/transcode"
            image = urlsplit(parse_qs(path.query)["url"][0]).path
            self.arrived.put_nowait(image)
            if image not in self.immediate:
                release = asyncio.create_task(self.release.wait())
                peer_read = asyncio.create_task(reader.read(1))
                try:
                    await asyncio.wait((release, peer_read), return_when=asyncio.FIRST_COMPLETED)
                    if peer_read.done() and not peer_read.result():
                        self.disconnected.put_nowait(image)
                        return
                finally:
                    release.cancel()
                    peer_read.cancel()
                    await asyncio.gather(release, peer_read, return_exceptions=True)

            body = image.encode("ascii")
            headers = (f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
                       f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n")
            writer.write(headers.encode("ascii") + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def next_image(self):
        return await asyncio.wait_for(self.arrived.get(), 5)


def test_paused_plex_artwork_does_not_block_other_requests(app_config, app_db, tmp_path, monkeypatch):
    app_config.CACHE_DIR = str(tmp_path)
    app_config.CACHE_IMAGES = 1
    app_config.PMS_TIMEOUT = 15
    app_config.PMS_TOKEN = "test-plex-token"
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    app_db.upsert("image_hash_lookup", {"img_hash": "newsletter-image"},
                  {"img": "/library/metadata/2/thumb"})
    app_db.upsert("image_hash_lookup", {"img_hash": "hash-image"},
                  {"img": "/library/metadata/3/thumb"})
    app = make_app(app_config, monkeypatch)

    async def scenario():
        warm_image = "/library/metadata/1/thumb"
        upstream = PausedPlex(immediate=(warm_image,))
        async with artwork_server(app, app_config, upstream.serve) as browser:
            route = "/pms_image_proxy"
            warm = await browser.get(route, params={"img": warm_image})
            assert warm.status_code == 200
            assert warm.content == warm_image.encode("ascii")
            assert await upstream.next_image() == warm_image

            # Admit a burst larger than both the outbound and local-work
            # budgets while withholding every cold upstream response.
            images = [f"/library/metadata/{item}/thumb" for item in range(2, 31)]
            requests = [
                browser.get("/newsletter/image/newsletter-image"),
                browser.get("/image/hash-image"),
                browser.get("/api/v2", params={"cmd": "pms_image_proxy", "img": images[2],
                                               "apikey": app_config.API_KEY}),
                *(browser.get(route, params={"img": image}) for image in images[3:]),
            ]
            pending = [asyncio.create_task(request) for request in requests]
            try:
                admitted = {await upstream.next_image() for _ in range(25)}
                assert len(admitted) == 25
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(upstream.arrived.get(), 0.25)
                assert not any(req.done() for req in pending)

                async with asyncio.timeout(3):
                    status, date_formats, cached = await asyncio.gather(
                        browser.get("/status"),
                        browser.get("/get_date_formats"),
                        browser.get(route, params={"img": warm_image}),
                    )
                assert status.json() == {"result": "success", "message": "Ok"}
                assert date_formats.status_code == 200 and "date_format" in date_formats.json()
                assert cached.content == warm.content
                assert cached.headers["content-type"] == "image/png"
                assert upstream.arrived.empty()
            finally:
                upstream.release.set()
                received = await asyncio.gather(*pending, return_exceptions=True)
            assert {await upstream.next_image() for _ in range(len(images) - len(admitted))} == set(images) - admitted
            assert upstream.arrived.empty()
            assert [response.status_code for response in received] == [200] * len(images)
            assert [response.content for response in received] == [image.encode("ascii") for image in images]

    asyncio.run(scenario())


def test_artwork_waiters_share_a_fetch_until_the_last_socket_closes(app_config, monkeypatch):
    app_config.CACHE_IMAGES = 0
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    # A duplicate may join an existing transcode even when the distinct-fetch queue is full.
    monkeypatch.setattr(ArtworkRequests, "_LIMIT", 1)
    app = make_app(app_config, monkeypatch)

    async def scenario():
        upstream = PausedPlex()
        image = "/library/metadata/17/thumb"
        next_image = "/library/metadata/18/thumb"
        artwork = {"img": image, "fallback": "poster"}

        async with artwork_server(app, app_config, upstream.serve) as browser:
            api_params = dict(artwork, apikey=app_config.API_KEY, cmd="pms_image_proxy")
            first = asyncio.create_task(browser.get("/api/v2", params=api_params))
            assert await upstream.next_image() == image
            second = asyncio.create_task(browser.get("/pms_image_proxy", params=artwork))
            # Both HTTP requests stay pending while Plex withholds the shared bytes.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(second), 0.25)
            assert upstream.arrived.empty()

            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(upstream.disconnected.get(), 0.25)

            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            assert await asyncio.wait_for(upstream.disconnected.get(), 3) == image

            # Plex now sees new work, so the cancelled fetch released downstream admission.
            upstream.release.set()
            response = await browser.get("/pms_image_proxy", params={"img": next_image})
            assert await upstream.next_image() == next_image
            assert response.content == next_image.encode("ascii")

    asyncio.run(scenario())


def test_full_artwork_queue_serves_cached_refresh_and_uncacheable_placeholder(app_config, tmp_path, monkeypatch):
    app_config.CACHE_IMAGES = 1
    app_config.CACHE_DIR = str(tmp_path)
    monkeypatch.setattr(ArtworkRequests, "_LIMIT", 1)
    monkeypatch.setattr(webapp, '_FILE_WORK_LIMIT', 1)
    original_send = FileResponse._handle_simple
    app = make_app(app_config, monkeypatch)

    async def scenario():
        serving_cache = asyncio.Event()
        release_cache = asyncio.Event()

        async def hold_cache(response, *args):
            if Path(response.path).parent == tmp_path / 'images':
                serving_cache.set()
                await release_cache.wait()
            return await original_send(response, *args)

        monkeypatch.setattr(FileResponse, '_handle_simple', hold_cache)
        warm_image = "/library/metadata/11/thumb"
        blocked_image = "/library/metadata/12/thumb"
        upstream = PausedPlex(immediate=(warm_image,))
        path = "/pms_image_proxy"
        async with artwork_server(app, app_config, upstream.serve) as browser:
            cached = await browser.get(path, params={"img": warm_image})
            assert cached.content == warm_image.encode("ascii")
            assert await upstream.next_image() == warm_image

            blocked = asyncio.create_task(browser.get(path, params={"img": blocked_image}))
            refresh = None
            try:
                assert await upstream.next_image() == blocked_image
                refresh = asyncio.create_task(browser.get(path, params={"img": warm_image, "refresh": 1}))
                await asyncio.wait_for(serving_cache.wait(), 3)
                async with asyncio.timeout(3):
                    placeholder = await browser.get(path, params={"img": "/library/metadata/13/thumb"})
                    another = await browser.get(path, params={"img": warm_image, "refresh": 1})
                    assert (await browser.get('/status')).status_code == 200
                assert not refresh.done()
                assert placeholder.status_code == 200
                assert placeholder.headers["content-type"] == "image/png"
                assert placeholder.content.startswith(b"\x89PNG\r\n\x1a\n")
                assert "no-store" in placeholder.headers["cache-control"]
                assert another.status_code == 200
                assert another.content == placeholder.content
                assert "no-store" in another.headers["cache-control"]
                assert upstream.arrived.empty()
            finally:
                release_cache.set()
                upstream.release.set()
                await blocked
                if refresh:
                    refreshed = await refresh

            assert refreshed.content == cached.content
            assert "no-store" in refreshed.headers["cache-control"]

    asyncio.run(scenario())


@pytest.mark.parametrize(('workers', 'check_limit'), [(2, 1), (1, 2)])
def test_stalled_stale_cache_serves_placeholders_without_resubmitting_stat(
        app_config, tmp_path, monkeypatch, workers, check_limit):
    app_config.CACHE_IMAGES = 1
    app_config.CACHE_DIR = str(tmp_path)
    monkeypatch.setattr(ArtworkRequests, '_LIMIT', 1)
    monkeypatch.setattr(ArtworkRequests, '_CACHE_CHECK_LIMIT', check_limit)
    monkeypatch.setattr(webapp, '_SYNC_WORKERS', workers)
    monkeypatch.setattr(webapp, '_PENDING_SYNC_OPERATIONS', 0)

    entered, release, finished = Event(), Event(), Event()
    checks = []
    serve_file = webserve.serve_file

    def slow_cache_stat(path, content_type):
        if Path(path).parent == tmp_path / 'images':
            checks.append(path)
            entered.set()
            try:
                assert release.wait(5), 'test did not release the cache worker'
            finally:
                finished.set()
        return serve_file(path, content_type)

    async def scenario():
        warm = '/library/metadata/11/thumb'
        cold = '/library/metadata/12/thumb'
        upstream = PausedPlex(immediate=(warm,))
        path = '/pms_image_proxy'
        app = make_app(app_config, monkeypatch)
        async with artwork_server(app, app_config, upstream.serve) as browser:
            assert (await browser.get(path, params={'img': warm})).content == warm.encode('ascii')
            assert await upstream.next_image() == warm
            blocked = asyncio.create_task(browser.get(path, params={'img': cold}))
            try:
                assert await upstream.next_image() == cold
                monkeypatch.setattr(webserve, 'serve_file', slow_cache_stat)
                params = {'img': warm, 'refresh': 1}
                async with asyncio.timeout(2):
                    first = asyncio.create_task(browser.get(path, params=params))
                    assert await asyncio.to_thread(entered.wait, 1)
                    for response in (await first, await browser.get(path, params=params)):
                        assert response.status_code == 200
                        assert response.content.startswith(b'\x89PNG\r\n\x1a\n')
                        assert 'no-store' in response.headers['cache-control']
                    assert (await browser.get('/status')).status_code == 200
                assert len(checks) == 1
                assert not finished.is_set()
            finally:
                release.set()
                upstream.release.set()
                await blocked
            assert await asyncio.to_thread(finished.wait, 1)
            assert (await browser.get(path, params={'img': warm})).content == warm.encode('ascii')

    asyncio.run(scenario())


def test_queued_artwork_deadline_includes_time_waiting_for_connection(app_config, monkeypatch):
    app_config.CACHE_IMAGES = 0
    app_config.PMS_TIMEOUT = 15
    app = make_app(app_config, monkeypatch)

    async def scenario():
        upstream = PausedPlex()
        path = "/pms_image_proxy"
        async with artwork_server(app, app_config, upstream.serve) as browser:
            images = [f"/library/metadata/{item}/thumb" for item in range(1, 26)]
            pending = [asyncio.create_task(browser.get(path, params={"img": img})) for img in images]
            try:
                assert {await upstream.next_image() for _ in images} == set(images)
                app_config.PMS_TIMEOUT = 1
                async with asyncio.timeout(3):
                    expired = await browser.get(path, params={"img": "/library/metadata/26/thumb",
                                                               "fallback": "poster"})
                assert expired.status_code == 200
                assert expired.content.startswith(b"\x89PNG\r\n\x1a\n")
                assert "no-store" in expired.headers["cache-control"]
                assert upstream.arrived.empty()
            finally:
                upstream.release.set()
                results = await asyncio.gather(*pending, return_exceptions=True)
            assert {result.content.decode("ascii") for result in results} == set(images)
            assert upstream.arrived.empty()

    asyncio.run(scenario())



def test_same_artwork_has_bounded_waiters_and_reuses_capacity_after_disconnect(monkeypatch):
    monkeypatch.setattr(ArtworkRequests, '_WAITER_LIMIT', 2)

    async def scenario():
        artwork = ArtworkRequests()
        release = asyncio.Event()
        watchers = asyncio.Queue()
        starts = []

        async def fetch():
            starts.append('shared')
            await release.wait()
            return b'poster'

        async def watch():
            watchers.put_nowait(None)
            await asyncio.Future()

        async def image():
            return await artwork.fetch('image', fetch, deadline=asyncio.get_running_loop().time() + 5,
                                       wait_for_disconnect=watch)

        try:
            async with asyncio.TaskGroup() as requests:
                first = requests.create_task(image())
                second = requests.create_task(image())
                await asyncio.wait_for(watchers.get(), 2)
                await asyncio.wait_for(watchers.get(), 2)
                try:
                    with pytest.raises(ArtworkQueueFull):
                        await asyncio.wait_for(image(), 0.5)
                    assert watchers.empty()
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    replacement = requests.create_task(image())
                    await asyncio.wait_for(watchers.get(), 2)
                finally:
                    release.set()
                assert await second == await replacement == b'poster'
            assert starts == ['shared']
        finally:
            await artwork.aclose()

    asyncio.run(scenario())
