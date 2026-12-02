"""Request-local state shared by web handlers and the ASGI dispatcher."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from http.cookies import SimpleCookie
from inspect import iscoroutinefunction, unwrap
from os import stat
from os.path import basename
from stat import S_ISREG
from types import SimpleNamespace
from urllib.parse import quote

from anyio import CapacityLimiter, to_thread
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as HTTPError
from starlette.responses import FileResponse, Response

from plexpy.executor import WorkAdmission, WorkerBusy


class RequestWorkers:
    def __init__(self, workers, pending):
        self.limiter = CapacityLimiter(workers)
        self.admission = WorkAdmission(workers + pending)

    async def run(self, func, /, *args, **kwargs):
        with self.admission.admit():
            return await to_thread.run_sync(partial(func, *args, **kwargs), limiter=self.limiter)


class HTTPRedirect(Exception):
    def __init__(self, location):
        self.location = location


class NotFound(HTTPError):
    def __init__(self):
        super().__init__(404)


@dataclass
class RequestState:
    path_info: str = '/'
    method: str = 'GET'
    headers: Headers = field(default_factory=Headers)
    cookie: SimpleCookie = field(default_factory=SimpleCookie)
    peer: str = ''
    remote: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(ip=''))
    base: str = ''
    show_tracebacks: bool = False
    uri: str = '/'
    login: dict | None = None
    auth_require: list | None = None
    session: object = None
    plex_client: object = None
    interactive_plex_client: object = None
    integration_client: object = None
    database_work: object = None
    artwork: object = None
    artwork_placeholders: dict | None = None
    file_overload_response: Response | None = None
    started_at: float | None = None
    wait_for_disconnect: object = None
    workers: object = None
    external_workers: object = None
    temporary_files: object = None
    cleanup: list = field(default_factory=list)


@dataclass
class ResponseState:
    headers: MutableHeaders = field(default_factory=MutableHeaders)
    cookie: SimpleCookie = field(default_factory=SimpleCookie)
    status: int = 200


class _Local:
    def __init__(self, name):
        self._var = ContextVar(name)

    def __getattr__(self, name):
        return getattr(self._var.get(), name)

    def __setattr__(self, name, value):
        if name == '_var':
            super().__setattr__(name, value)
        else:
            setattr(self._var.get(), name, value)


request = _Local('web_request')
response = _Local('web_response')


@contextmanager
def request_context(state):
    request_token = request._var.set(state)
    response_token = response._var.set(ResponseState())
    try:
        yield
    finally:
        response._var.reset(response_token)
        request._var.reset(request_token)


def current_login():
    state = request._var.get(None)
    return state.login if state else None


def expose(handler):
    handler.exposed = True
    return handler


def json_out(handler):
    handler.json_out = True
    return handler


def post_only(handler):
    handler.post_only = True
    return handler


def external_io(handler):
    """Keep synchronous network workflows off the local-work limiter."""
    handler.external_io = True
    return handler


def database_read(handler):
    """Mark a synchronous handler whose I/O consists of SQLite reads."""
    handler.database_read = True
    return handler


async def run_blocking(func, *args, **kwargs):
    """Run local synchronous work with the current request context."""
    workers = request.workers
    if workers is None:
        return await to_thread.run_sync(partial(func, *args, **kwargs))
    return await workers.run(func, *args, **kwargs)


async def run_external(func, /, *args, **kwargs):
    """Run a legacy integration away from local work."""
    workers = request.external_workers
    if workers is None:
        return await to_thread.run_sync(partial(func, *args, **kwargs))
    return await workers.run(func, *args, **kwargs)


async def invoke(handler, *args, **kwargs):
    if iscoroutinefunction(unwrap(handler)):
        return await handler(*args, **kwargs)

    if getattr(handler, 'database_read', False):
        return await request.database_work.run(handler, *args, **kwargs)
    if getattr(handler, 'external_io', False):
        return await run_external(handler, *args, **kwargs)
    return await run_blocking(handler, *args, **kwargs)


def on_response_close(func, *args, **kwargs):
    cleanup = partial(func, *args, **kwargs)
    slots = request.temporary_files
    if slots is None:
        request.cleanup.append(cleanup)
        return

    # This runs in the worker that created the temporary file. Keep
    # ownership through the response and delete immediately on overload.
    if not slots.acquire(blocking=False):
        cleanup()
        raise WorkerBusy('Too many temporary file downloads')

    def release_file():
        try:
            cleanup()
        finally:
            slots.release()

    request.cleanup.append(release_file)


def serve_file(path, content_type=None):
    try:
        stat_result = stat(path)
    except (OSError, ValueError) as exc:
        raise NotFound() from exc
    if not S_ISREG(stat_result.st_mode):
        raise NotFound()
    return FileResponse(path, media_type=content_type, stat_result=stat_result)


def serve_download(path, name=None):
    result = serve_file(path, 'application/x-download')
    result.headers['Content-Disposition'] = _attachment(name or basename(path))
    return result


def serve_bytes(data, content_type, name):
    return Response(data, media_type=content_type, headers={'Content-Disposition': _attachment(name)})


def _attachment(name):
    encoded = quote(name, safe='')
    if encoded != name:
        return "attachment; filename*=UTF-8''" + encoded
    return 'attachment; filename="' + name + '"'
