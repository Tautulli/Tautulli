"""Call web and API entry points without opening sockets."""

import asyncio
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

import httpx

import plexpy
from plexpy import database, webapp, webstate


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


@asynccontextmanager
async def asgi_client(app, peer="127.0.0.1"):
    async with app.router.lifespan_context(app) as state:
        async def dispatch(scope, receive, send):
            await app({**scope, "state": state.copy()}, receive, send)

        transport = httpx.ASGITransport(app=dispatch, client=(peer, 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            yield client


async def send(app, method, path, *, peer="127.0.0.1", **kwargs):
    async with asgi_client(app, peer) as client:
        return await client.request(method, path, **kwargs)


def request(app, method, path, query=""):
    if query:
        path += "?" + query
    response = asyncio.run(send(app, method, path))
    status = response.status_code
    return f"{status} {HTTPStatus(status).phrase}", response.content


def run_web(awaitable):
    async def run():
        previous = webstate.request.database_work
        work = database.DatabaseWork()
        webstate.request.database_work = work
        try:
            return await awaitable
        finally:
            webstate.request.database_work = previous
            await work.aclose()

    return asyncio.run(run())


def run_api(api, **kwargs):
    return run_web(api._api_run(**kwargs))
