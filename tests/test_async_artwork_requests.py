"""Uncached artwork waits independently of the UI and liveness routes."""

import asyncio
from ipaddress import ip_address
import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn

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
        release = asyncio.Event()
        arrived = asyncio.Queue()
        warm_image = "/library/metadata/1/thumb"
        upstream_hits = []

        async def serve_plex(reader, writer):
            try:
                request = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
                path = urlsplit(request.split(" ", 2)[1])
                image = urlsplit(parse_qs(path.query)["url"][0]).path
                upstream_hits.append((path.path, image))
                if image != warm_image:
                    arrived.put_nowait(image)
                    await release.wait()
                body = image.encode("ascii")
                headers = (f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
                           f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n")
                writer.write(headers.encode("ascii") + body)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        with listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_config=None, access_log=False))
            upstream = await asyncio.start_server(serve_plex, "127.0.0.1", 0)
            async with upstream:
                app_config.PMS_URL = f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}"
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
                        route = "/pms_image_proxy"
                        warm = await browser.get(route, params={"img": warm_image})
                        assert warm.status_code == 200
                        assert warm.content == warm_image.encode("ascii")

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
                            admitted = {await asyncio.wait_for(arrived.get(), 5) for _ in range(25)}
                            assert len(admitted) == 25
                            with pytest.raises(TimeoutError):
                                await asyncio.wait_for(arrived.get(), 0.25)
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
                            assert upstream_hits.count(("/photo/:/transcode", warm_image)) == 1
                        finally:
                            release.set()
                            received = await asyncio.gather(*pending, return_exceptions=True)
                        assert [response.status_code for response in received] == [200] * len(images)
                        assert [response.content for response in received] == [image.encode("ascii") for image in images]
                finally:
                    server.should_exit = True
                    await serving

    asyncio.run(scenario())
