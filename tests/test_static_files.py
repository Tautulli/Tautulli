"""Serve static files through the ASGI request boundary."""

import asyncio
import inspect
import os
import time

import pytest

import plexpy
from plexpy import webserve
from tests.web_helpers import make_app, send


def test_a_large_static_file_is_served_without_a_wait(app_config, monkeypatch):
    # The asset exceeds the old server cache's size limit even when compressed.
    app = make_app(app_config, monkeypatch)

    for _ in range(3):
        start = time.monotonic()
        result = asyncio.run(send(app, "GET", "/js/ace/ace.js"))

        assert result.status_code == 200
        assert len(result.content) > 100000
        assert time.monotonic() - start < 2


@pytest.mark.parametrize("path", [
    "/css/tautulli.css", "/favicon.ico", "/fonts/bootstrap3/glyphicons-halflings-regular.woff",
    "/images/logo.png", "/js/script.js",
])
def test_static_files_keep_the_browser_cache(app_config, monkeypatch, path):
    app = make_app(app_config, monkeypatch)
    result = asyncio.run(send(app, "GET", path))

    assert result.status_code == 200
    assert result.headers["Cache-Control"] == "max-age=2592000"


IMAGE_ROUTES = {
    "image": lambda *path: webserve.WebInterface().image(*path),
    "newsletter": lambda *path: webserve.WebInterface().newsletter_auth("image", *path),
}


@pytest.fixture(params=sorted(IMAGE_ROUTES))
def image_route(request, monkeypatch):
    monkeypatch.setattr(plexpy, "PROG_DIR", os.path.dirname(os.path.dirname(plexpy.__file__)))
    def invoke(*path):
        result = IMAGE_ROUTES[request.param](*path)
        return asyncio.run(result) if inspect.isawaitable(result) else result

    return invoke


def test_image_routes_serve_a_file_in_the_images_folder(image_route):
    with open(os.path.join(plexpy.PROG_DIR, "data/interfaces/default/images/logo.png"), "rb") as f:
        with open(image_route("images", "logo.png").path, "rb") as response_file:
            assert response_file.read() == f.read()


@pytest.mark.parametrize("path", [("..", "base.html"), ("..", "..", "..", "..", "plexpy", "__init__.py")])
def test_image_routes_refuse_a_file_outside_the_images_folder(image_route, path):
    assert image_route("images", *path) is None


def test_dynamic_image_honors_last_modified(app_config, monkeypatch):
    app = make_app(app_config, monkeypatch)
    path = "/image/images/logo.png"
    original = asyncio.run(send(app, "GET", path))
    unchanged = asyncio.run(send(app, "GET", path, headers={"If-Modified-Since": original.headers["Last-Modified"]}))

    assert original.status_code == 200
    assert unchanged.status_code == 304
    assert unchanged.content == b""
