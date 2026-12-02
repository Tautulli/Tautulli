"""The image proxy swaps a whole image into its cache.

A request serving a cached image reads the file size for Content-Length,
then reads the bytes. A file written in place could grow in between.
"""

import asyncio
import errno
import os
from pathlib import Path

import pytest

from plexpy import pmsconnect
from plexpy import webserve
from plexpy.api2 import API2
from tests.web_helpers import run_api, run_web

TEMPLATES = Path(__file__).resolve().parent.parent / "data/interfaces/default"
OLD = b"old image"
NEW = b"new image, longer than the old one"


@pytest.fixture
def cache(app_config, tmp_path, monkeypatch):
    app_config.CACHE_DIR = str(tmp_path)
    app_config.CACHE_IMAGES = 1

    async def get_image(self, client, **kwargs):
        return NEW, "image/png"

    monkeypatch.setattr(pmsconnect.PmsConnect, "get_image_async", get_image)
    return tmp_path / "images"


async def fetch(*, clip=False):
    # refresh skips the cached file and fetches the image again
    return await webserve.WebInterface().real_pms_image_proxy(img="/library/metadata/1/thumb/2", refresh=True, clip=clip)


def cached_file(cache):
    run_web(fetch())
    (path,) = cache.iterdir()
    path.write_bytes(OLD)
    return path


def test_cached_image_stays_whole_while_the_new_one_is_written(cache, monkeypatch):
    path = cached_file(cache)
    real_temporary_file = webserve.tempfile.NamedTemporaryFile
    seen = []

    def observing_tempfile(*args, **kwargs):
        temp = real_temporary_file(*args, **kwargs)
        seen.append(path.read_bytes())
        return temp

    monkeypatch.setattr(webserve.tempfile, "NamedTemporaryFile", observing_tempfile)

    assert run_web(fetch()) == NEW
    assert seen == [OLD]
    assert path.read_bytes() == NEW
    assert list(cache.iterdir()) == [path]


def test_concurrent_fetches_write_separate_temp_files(cache, monkeypatch):
    async def fetch_concurrently():
        arrived = 0
        both_fetching = asyncio.Event()

        async def get_image(self, client, **kwargs):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                both_fetching.set()
            await asyncio.wait_for(both_fetching.wait(), timeout=5)
            return NEW, "image/png"

        monkeypatch.setattr(pmsconnect.PmsConnect, "get_image_async", get_image)
        # Clip and normal transcodes are separate upstream requests but share a cache path.
        return await asyncio.gather(fetch(), fetch(clip=True))

    real_temporary_file = webserve.tempfile.NamedTemporaryFile
    written = []

    def observing_tempfile(*args, **kwargs):
        temp = real_temporary_file(*args, **kwargs)
        written.append(temp.name)
        return temp

    monkeypatch.setattr(webserve.tempfile, "NamedTemporaryFile", observing_tempfile)
    results = run_web(fetch_concurrently())

    assert results == [NEW, NEW]
    assert len(set(written)) == 2
    # os.replace cannot move a file across filesystems
    assert {os.path.dirname(file) for file in written} == {str(cache)}
    (path,) = cache.iterdir()
    assert path.read_bytes() == NEW


@pytest.mark.parametrize("error", [PermissionError("in use"), OSError(errno.EIO, "I/O error")])
def test_a_failed_swap_still_returns_the_image(cache, monkeypatch, error):
    # Windows refuses to replace a file another request has open
    path = cached_file(cache)

    def locked(src, dst):
        raise error

    monkeypatch.setattr(os, "replace", locked)

    assert run_web(fetch()) == NEW
    assert path.read_bytes() == OLD
    assert list(cache.iterdir()) == [path]


@pytest.mark.parametrize("img_format, content_type", [("jpg", "image/jpeg"), ("png", "image/png")])
def test_cached_image_is_served_with_its_content_type(cache, monkeypatch, img_format, content_type):
    served = []
    monkeypatch.setattr(webserve, "serve_file", lambda **kwargs: served.append(kwargs))

    run_web(webserve.WebInterface().real_pms_image_proxy(img="/library/metadata/1/thumb/2", img_format=img_format))

    (kwargs,) = served
    assert kwargs["path"].endswith("." + img_format)
    assert kwargs["content_type"] == content_type


@pytest.mark.parametrize("refresh, image", [("false", OLD), ("0", OLD), ("1", NEW), ("True", NEW)])
def test_refresh_false_serves_the_cached_image(cache, app_config, monkeypatch, refresh, image):
    monkeypatch.setattr(webserve, "serve_file", lambda path, content_type: Path(path).read_bytes())
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32

    cached_file(cache)
    assert run_api(API2(), apikey=app_config.API_KEY, cmd="pms_image_proxy",
                   img="/library/metadata/1/thumb/2", refresh=refresh) == image
    cached_file(cache)
    assert run_web(webserve.WebInterface().pms_image_proxy(img="/library/metadata/1/thumb/2",
                                                              refresh=refresh)) == image


@pytest.mark.parametrize("template, call", [
    # The fallback gives Live TV items their art
    ("info.html", "page('pms_image_proxy', data['art'], data['rating_key'], 1920, 1080, "
                  "img_format='jpg', fallback=fallback)"),
    ("library.html", "page('pms_image_proxy', data['library_art'], None, 1920, 1080, img_format='jpg')"),
])
def test_page_requests_the_background_art_as_jpg(template, call):
    lines = (TEMPLATES / template).read_text(encoding="utf-8").splitlines()
    (art,) = [line for line in lines if 'class="art-face"' in line]
    assert call in art


@pytest.fixture
def fetched(app_config, tmp_path, monkeypatch):
    app_config.CACHE_DIR = str(tmp_path)
    app_config.CACHE_IMAGES = 0
    calls = []

    async def get_image(self, client, **kwargs):
        calls.append(kwargs["img"])
        return NEW, "image/png"

    monkeypatch.setattr(pmsconnect.PmsConnect, "get_image_async", get_image)
    return calls


@pytest.mark.parametrize("img", [
    "@otherhost/a/b/c",
    "/library/metadata/../..",
    "library/metadata/1/thumb/2",
    "/..",
    "/library/metadata/../x/thumb",
    "/library/metadata/1/thumb/..",
    "/library/sections/1/refresh",
    "/foo/library/metadata/1/thumb",
    "/library/metadata/%2e%2e/%2e%2e",
    "/library/metadata/%252e%252e/x",
    "/library/metadatax/1/thumb",
    "/playlistsx/1/composite/2",
    "/:/resourcesx/a.png",
    "/library/partsx/1/indexes",
])
def test_bad_image_path_is_not_fetched(fetched, img):
    assert run_web(webserve.WebInterface().real_pms_image_proxy(img=img)) is None
    assert fetched == []


@pytest.mark.parametrize("img, sent", [
    # the proxy keeps only the first parts of a metadata path
    ("/library/metadata/1/thumb/2", "/library/metadata/1/thumb"),
    ("/:/resources/show-fallback.png", "/:/resources/show-fallback.png"),
    ("/:/resources/a..b.png", "/:/resources/a..b.png"),
    ("/library/collections/1/composite/2", "/library/collections/1/composite/2"),
    ("/library/parts/1/indexes/sd/1000", "/library/parts/1/indexes"),
    ("/playlists/1/composite/2", "/playlists/1/composite/2"),
])
def test_good_image_path_is_fetched(fetched, img, sent):
    assert run_web(webserve.WebInterface().real_pms_image_proxy(img=img)) == NEW
    assert fetched == [sent]
