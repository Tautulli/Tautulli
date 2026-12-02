"""Call web and API entry points without opening sockets."""

import asyncio
from http import HTTPStatus
from pathlib import Path

import httpx

import plexpy
from plexpy import webapp


def make_app(app_config, monkeypatch, **options):
    monkeypatch.setattr(plexpy, "PROG_DIR", str(Path(plexpy.__file__).resolve().parent.parent))
    monkeypatch.setattr(plexpy, "HTTP_ROOT", plexpy.HTTP_ROOT)
    monkeypatch.setattr(plexpy, "AUTH_ENABLED", plexpy.AUTH_ENABLED)
    defaults = {
        "http_proxy": bool(app_config.HTTP_PROXY),
        "http_root": app_config.HTTP_ROOT,
        "http_username": app_config.HTTP_USERNAME,
        "http_password": app_config.HTTP_PASSWORD,
        "http_basic_auth": app_config.HTTP_BASIC_AUTH,
    }
    return webapp.create_app(defaults | options)


async def send(app, method, path, *, peer="127.0.0.1", **kwargs):
    transport = httpx.ASGITransport(app=app, client=(peer, 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        return await client.request(method, path, **kwargs)


def request(app, method, path, query=""):
    if query:
        path += "?" + query
    response = asyncio.run(send(app, method, path))
    status = response.status_code
    return f"{status} {HTTPStatus(status).phrase}", response.content


def run_api(api, **kwargs):
    return asyncio.run(api._api_run(**kwargs))
