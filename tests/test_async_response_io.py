import asyncio
import gzip
import json
from threading import Event
from xml.dom import minidom

import httpx
import pytest
from starlette.middleware.gzip import GZipResponder

from plexpy import api2, helpers, webapp, webstate
from plexpy.api2 import API2
from plexpy.webserve import WebInterface
from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


_TITLE = "Vidéothèque"


async def _receive_during_encoding(app, url, params, headers, entered, release):
    async with asgi_client(app) as browser:
        pending = asyncio.create_task(browser.get(url, params=params, headers=headers))
        try:
            assert await asyncio.to_thread(entered.wait, 2), "the response did not reach its encoder"
            status = await asyncio.wait_for(browser.get("/status"), 2)
            assert status.json() == {"result": "success", "message": "Ok"}
            assert not pending.done(), "status must complete while encoding is held"
        finally:
            release.set()
            result = await pending
        return result


@pytest.mark.parametrize("api", (False, True))
def test_blocked_json_encoding_leaves_liveness_responsive(api, app_config, monkeypatch):
    entered, release = Event(), Event()
    dumps = json.dumps

    def slow_dumps(value, *args, **kwargs):
        if isinstance(value, dict) and ("library" in value or "response" in value):
            entered.set()
            release.wait(3)
        return dumps(value, *args, **kwargs)

    @webstate.expose
    async def get_sample_library(self):
        return {"library": _TITLE}

    monkeypatch.setattr(webapp, "_SYNC_WORKERS", 1)
    monkeypatch.setattr(json, "dumps", slow_dumps)
    monkeypatch.setattr(WebInterface, "get_sample_library", get_sample_library, raising=False)
    monkeypatch.setattr(API2, "get_sample_library", get_sample_library, raising=False)
    monkeypatch.setattr(API2, "_api_valid_methods_cached", None)
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    app = make_app(app_config, monkeypatch)

    if api:
        result = asyncio.run(_receive_during_encoding(
            app, "/api/v2", {"cmd": "get_sample_library"}, {"X-Api-Key": app_config.API_KEY}, entered, release,
        ))
        assert result.json() == {"response": {"result": "success", "message": None, "data": {"library": _TITLE}}}
        assert result.headers["Content-Type"] == "application/json;charset=UTF-8"
    else:
        result = asyncio.run(_receive_during_encoding(app, "/get_sample_library", {}, {}, entered, release))
        assert result.json() == {"library": _TITLE}
        assert result.headers["Content-Type"] == "application/json"
    assert result.status_code == 200
    assert _TITLE.encode() in result.content


def test_blocked_api_xml_normalization_leaves_liveness_responsive(app_config, monkeypatch):
    entered, release = Event(), Event()
    xml_parse = api2.xmltodict.parse

    def slow_normalize(value, *args, **kwargs):
        if value == "<library><name>Vidéothèque</name></library>":
            entered.set()
            release.wait(3)
        return xml_parse(value, *args, **kwargs)

    async def get_sample_library(self):
        return "<library><name>Vidéothèque</name></library>"

    monkeypatch.setattr(webapp, "_SYNC_WORKERS", 1)
    monkeypatch.setattr(api2.xmltodict, "parse", slow_normalize)
    monkeypatch.setattr(API2, "get_sample_library", get_sample_library, raising=False)
    monkeypatch.setattr(API2, "_api_valid_methods_cached", None)
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    result = asyncio.run(_receive_during_encoding(
        make_app(app_config, monkeypatch), "/api/v2", {"cmd": "get_sample_library", "out_type": "xml"},
        {"X-Api-Key": app_config.API_KEY}, entered, release,
    ))
    assert result.status_code == 200
    assert result.headers["Content-Type"] == "application/xml;charset=UTF-8"
    assert minidom.parseString(result.content).getElementsByTagName("name")[0].firstChild.data == _TITLE


def test_blocked_large_gzip_compression_leaves_liveness_responsive(app_config, monkeypatch):
    entered, release = Event(), Event()
    compress = GZipResponder._compress_body
    payload = "library\n" * 20000

    def slow_compress(self, body, more_body):
        entered.set()
        release.wait(3)
        return compress(self, body, more_body)

    @webstate.expose
    async def get_sample_library(self):
        return payload

    monkeypatch.setattr(GZipResponder, "_compress_body", slow_compress)
    monkeypatch.setattr(WebInterface, "get_sample_library", get_sample_library, raising=False)
    result = asyncio.run(_receive_during_encoding(
        make_app(app_config, monkeypatch), "/get_sample_library", {}, {"Accept-Encoding": "gzip"}, entered, release,
    ))
    assert result.status_code == 200
    assert result.headers["Content-Encoding"] == "gzip"
    assert result.headers["Vary"] == "Accept-Encoding"
    assert result.text == payload


def test_blocked_plex_response_decode_leaves_liveness_responsive(app_config, monkeypatch, upstream):
    entered, release = Event(), Event()
    convert = helpers.convert_xml_to_json

    def slow_convert(content):
        entered.set()
        release.wait(3)
        return convert(content)

    async def respond(outbound):
        assert outbound.url.path == "/status/sessions"
        return httpx.Response(200, content=b'<MediaContainer size="1"/>')

    upstream(respond)
    monkeypatch.setattr(helpers, "convert_xml_to_json", slow_convert)
    app_config.PMS_URL = "https://plex.invalid"
    app_config.PMS_TOKEN = "test-token"
    result = asyncio.run(_receive_during_encoding(
        make_app(app_config, monkeypatch), "/get_pms_sessions_json", {}, {}, entered, release,
    ))
    assert result.status_code == 200
    assert json.loads(result.json()) == {"MediaContainer": {"@size": "1"}}


@pytest.mark.parametrize(("accept_encoding", "compressed"), (
    ("gzip, deflate, br", True),
    ("gzip;q=0", False),
    ("br, not-gzip", False),
    ("gzip;q=0.2, IDENTITY;Q=1", False),
    ("gzip, identity", False),
    ("GZip;q=0.8, identity;q=0.2", True),
    ("x-GZIP", True),
))
def test_gzip_negotiation_on_the_response_wire(app_config, monkeypatch, accept_encoding, compressed):
    payload = "library\n" * 100

    @webstate.expose
    async def get_sample_library(self):
        return payload

    monkeypatch.setattr(WebInterface, "get_sample_library", get_sample_library, raising=False)
    app = make_app(app_config, monkeypatch)

    async def get_response():
        async with asgi_client(app) as browser:
            async with browser.stream("GET", "/get_sample_library", headers={"Accept-Encoding": accept_encoding}) as result:
                assert result.status_code == 200
                assert result.headers.get("Content-Encoding") == ("gzip" if compressed else None)
                assert result.headers["Vary"] == "Accept-Encoding"
                body = b"".join([chunk async for chunk in result.aiter_raw()])
        return gzip.decompress(body) if compressed else body

    assert asyncio.run(get_response()) == payload.encode()
