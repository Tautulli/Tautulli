"""ASGI adapter for Tautulli's web handlers."""

from asyncio import create_task, get_running_loop
from base64 import b64decode
from binascii import Error as Base64Error
from collections import OrderedDict
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from functools import lru_cache, partial
from hmac import compare_digest
from inspect import signature
from http import HTTPStatus
from ipaddress import ip_network
import json
from pathlib import Path
from secrets import token_hex
from threading import BoundedSemaphore, Lock
from time import monotonic
from traceback import format_exception
from types import SimpleNamespace
from urllib.parse import urljoin

from anyio import CapacityLimiter, to_thread
from python_multipart.multipart import parse_options_header
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import FileResponse, RedirectResponse, Response
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

import plexpy
from plexpy import common, database, logger, webauth, webstate
from plexpy.artwork import ArtworkRequests
from plexpy.async_http import AsyncHTTPClient
from plexpy.executor import WorkAdmission, WorkerBusy, wait_for_completion
from plexpy.helpers import hash_pms_uuid, is_valid_ip
from plexpy.session import generate_csrf_token
from plexpy.webserve import BaseRedirect, WebInterface
from plexpy.webstate import HTTPError, HTTPRedirect, NotFound, request, response


_FORWARDED_HEADERS = ('X-Forwarded-For', 'Forwarded', 'X-Real-IP', 'Via')
_LOCAL_NETWORKS = [ip_network(n) for n in (
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10',
    '169.254.0.0/16', '::1/128', 'fc00::/7', 'fe80::/10')]
_GZIP_TYPES = {'text/html', 'text/plain', 'text/css', 'text/javascript', 'application/json', 'application/javascript'}
_STATIC_DIRS = {'css', 'fonts', 'images', 'js'}
_PUBLIC_ROUTES = {'status', 'newsletter', 'image'}
_CACHE_SECONDS = 60 * 60 * 24 * 30
_SESSION_TIMEOUT = 60 * 60
_MAX_REQUEST_SIZE = 1024 ** 3
_SYNC_WORKERS = 10
_PENDING_SYNC_OPERATIONS = 128
_TEMPORARY_FILE_LIMIT = 16
_FILE_WORK_LIMIT = 32
_FORM_WORK_LIMIT = 16
_COMPRESSION_WORK_LIMIT = 128
_MAX_ARTWORK_PLACEHOLDER_SIZE = 1024 * 1024
_API_METHODS = ('GET', 'POST', 'OPTIONS')
_API_HEADERS = {'content-type', 'x-api-key'}


class _Sessions:
    def __init__(self, name):
        self.name = name
        self.tokens = OrderedDict()
        self.lock = Lock()

    def access(self, session_id, create=False, rotate=False):
        with self.lock:
            now = monotonic()
            while self.tokens and next(iter(self.tokens.values()))[1] <= now:
                self.tokens.popitem(last=False)
            token, _ = self.tokens.pop(session_id, (None, None))
            if create:
                if token is None:
                    session_id = token_hex(20)
                if token is None or rotate:
                    token = generate_csrf_token()
            if token:
                self.tokens[session_id] = token, now + _SESSION_TIMEOUT
            return session_id, token

    def expire(self, session_id):
        with self.lock:
            self.tokens.pop(session_id, None)


class _Session:
    def __init__(self, store, cookie):
        self.store = store
        self.session_id = cookie.value if cookie else None
        self.refresh_cookie = False
        self.expired = False

    def get_token(self):
        _, token = self.store.access(self.session_id)
        self.refresh_cookie = bool(token)
        return token

    def ensure_token(self):
        return self._token()

    def rotate_token(self):
        self._token(rotate=True)

    def _token(self, rotate=False):
        self.refresh_cookie = True
        self.session_id, token = self.store.access(self.session_id, create=True, rotate=rotate)
        return token

    def expire(self):
        self.store.expire(self.session_id)
        self.expired = True

    def set_cookie(self, result):
        if self.expired:
            result.delete_cookie(self.store.name)
        elif self.refresh_cookie:
            result.set_cookie(self.store.name, self.session_id, max_age=_SESSION_TIMEOUT)


def _parse_ip(address):
    ip = is_valid_ip(str(address).split('%')[0].strip())
    if ip is False:
        return None
    return ip.ipv4_mapped or ip if ip.version == 6 else ip


def _is_local(ip):
    return ip is not None and any(ip in net for net in _LOCAL_NETWORKS)


@lru_cache(maxsize=1000)
def _log_refused(client, reason):
    logger.warn("Tautulli WebStart :: Refused %s. No password is set. %s", client, reason)


def _no_password_gate():
    peer = _parse_ip(request.peer)
    client = peer
    reason = None

    if _is_local(peer):
        xff = request.headers.get('X-Forwarded-For')
        if plexpy.CONFIG.HTTP_PROXY and xff:
            # The trusted reverse proxy appends the address of its peer.
            client = _parse_ip(xff.split(',')[-1])
        elif any(request.headers.get(h) for h in _FORWARDED_HEADERS):
            reason = ("The reverse proxy must send X-Forwarded-For." if plexpy.CONFIG.HTTP_PROXY else
                      "A reverse proxy forwarded this request, and Enable HTTP Proxy is off.")

    if reason is None:
        if _is_local(client):
            return None
        if client is None:
            reason = "Tautulli could not read the client address."
        else:
            reason = "The client address %s is not on the local network." % client
            if client.version == 6:
                reason += " Public IPv6 addresses count as remote."

    _log_refused(str(client or peer), reason)
    return Response(
        "Tautulli refused this connection because no password is set and you are not on the local network.\n\n"
        "Connect to Tautulli from the local network to set a password in the Settings.\n",
        status_code=403, media_type='text/plain')


def _set_security_headers(headers):
    headers['X-Content-Type-Options'] = 'nosniff'
    headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    if plexpy.CONFIG.X_FRAME_OPTIONS not in ('', '*'):
        headers['X-Frame-Options'] = plexpy.CONFIG.X_FRAME_OPTIONS


def _proxy(scheme):
    headers = request.headers
    host = (headers.get('X-Forwarded-Host') or headers.get('X-Host') or headers.get('Origin')
            or headers.get('Host'))
    scheme = headers.get('X-Forwarded-Proto') or scheme
    if host:
        host = host.split(',', 1)[0]
        request.base = host if '://' in host else '%s://%s' % (scheme, host)
    if xff := headers.get('X-Forwarded-For'):
        request.remote.ip = xff.split(',', 1)[0].strip()


def _require_basic_auth(username, password):
    scheme, _, encoded = request.headers.get('Authorization', '').partition(' ')
    if scheme.lower() == 'basic':
        try:
            supplied = b64decode(encoded, validate=True)
        except (Base64Error, ValueError):
            supplied = b''
        if compare_digest(supplied, ('%s:%s' % (username, password)).encode()):
            return
    raise HTTPError(401, headers={'WWW-Authenticate': 'Basic realm="Tautulli web server"'})


def _cors(preflight=False):
    origin = request.headers.get('Origin')
    if not origin:
        return

    if preflight:
        method = request.headers.get('Access-Control-Request-Method', '')
        headers = request.headers.get('Access-Control-Request-Headers', '')
        requested_headers = {header.strip().lower() for header in headers.split(',')} if headers else set()
        if method.upper() not in _API_METHODS or not requested_headers <= _API_HEADERS:
            return
        response.headers['Access-Control-Allow-Methods'] = ', '.join(_API_METHODS)
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Max-Age'] = '86400'
        if headers:
            response.headers['Access-Control-Allow-Headers'] = headers

    response.headers['Access-Control-Allow-Origin'] = origin
    response.headers.add_vary_header('Origin')


def _routes(controller):
    return {name: handler for name in dir(controller)
            if not name.startswith('_') and getattr(handler := getattr(controller, name), 'exposed', False)}


def _error(status_code, message, headers=None):
    return Response(
        json.dumps({'status': '%d %s' % (status_code, HTTPStatus(status_code).phrase),
                    'message': message, 'error': True}),
        status_code=status_code, headers=headers, media_type='application/json')


def _json(content, status_code):
    return Response(json.dumps(content, ensure_ascii=False), status_code=status_code,
                    media_type='application/json')


def _exception_response(exc):
    return _error(500, ''.join(format_exception(exc)))


async def _handler_response(content, handler):
    if isinstance(content, Response):
        return content
    if getattr(handler, 'json_out', False) or isinstance(content, (dict, list)):
        return await webstate.run_blocking(_json, content, response.status)
    if isinstance(content, str):
        return await webstate.run_blocking(Response, content, status_code=response.status, media_type='text/html')
    return Response(content, status_code=response.status, media_type='text/html')



def _file_preconditions(result):
    for name, value in response.headers.items():
        result.headers[name] = value
    last_modified = result.headers.get('Last-Modified')
    if not last_modified or result.status_code != 200:
        return result

    unmodified_since = request.headers.get('If-Unmodified-Since')
    if unmodified_since and unmodified_since != last_modified:
        return _error(412, HTTPStatus.PRECONDITION_FAILED.phrase)
    if request.headers.get('If-Modified-Since') == last_modified:
        if request.method not in ('GET', 'HEAD'):
            return _error(412, HTTPStatus.PRECONDITION_FAILED.phrase)
        headers = {name: value for name, value in result.headers.items()
                   if name.lower() not in ('content-type', 'content-length', 'content-disposition')}
        return Response(status_code=304, headers=headers)
    return result

def _limited_receive(receive):
    received = 0

    async def receive_chunk():
        nonlocal received
        message = await receive()
        if message['type'] == 'http.request':
            received += len(message.get('body', b''))
            if received > _MAX_REQUEST_SIZE:
                raise HTTPError(413)
        return message

    return receive_chunk


async def _wait_for_disconnect(receive):
    while (await receive())['type'] != 'http.disconnect':
        pass


def _parameters(params):
    kwargs = {}
    for key, value in params.multi_items():
        if key in kwargs:
            if not isinstance(kwargs[key], list):
                kwargs[key] = [kwargs[key]]
            kwargs[key].append(value)
        else:
            kwargs[key] = value
    return kwargs


async def _call(handler, args, http, form_admission):
    kwargs = _parameters(http.query_params)
    if request.method in ('POST', 'PUT', 'PATCH'):
        content_length = http.headers.get('content-length')
        try:
            if content_length and int(content_length) > _MAX_REQUEST_SIZE:
                raise HTTPError(413)
        except ValueError:
            raise HTTPError(400, 'Invalid Content-Length') from None

        content_type, _ = parse_options_header(http.headers.get('Content-Type'))
        if content_type in (b'application/x-www-form-urlencoded', b'multipart/form-data'):
            # Hold the slot until any uploaded files have been closed.
            with form_admission.admit():
                form = await http.form(max_part_size=_MAX_REQUEST_SIZE)
                try:
                    for name, value in _parameters(form).items():
                        if name in kwargs:
                            query_value = kwargs[name]
                            query_values = query_value if isinstance(query_value, list) else [query_value]
                            value = query_values + (value if isinstance(value, list) else [value])
                        kwargs[name] = value
                    return await _invoke(handler, args, kwargs)
                finally:
                    if content_type == b'multipart/form-data':
                        await wait_for_completion(create_task(form.close()))

    return await _invoke(handler, args, kwargs)


async def _invoke(handler, args, kwargs):
    try:
        signature(handler).bind(*args, **kwargs)
    except TypeError:
        raise NotFound() from None
    return await webstate.invoke(handler, *args, **kwargs)


def _load_artwork_placeholders(data):
    placeholders = {}
    for name, relative_path in common.DEFAULT_IMAGES.items():
        path = data / relative_path
        try:
            response = webstate.serve_file(path, 'image/png')
            with path.open('rb') as file:
                body = file.read(_MAX_ARTWORK_PLACEHOLDER_SIZE + 1)
        except (NotFound, OSError):
            continue
        if len(body) <= _MAX_ARTWORK_PLACEHOLDER_SIZE and len(body) == response.stat_result.st_size:
            placeholders[name] = (body, dict(response.headers))
    return placeholders


def create_app(options):
    """Build the ASGI app for a single server run."""
    root = "/" + options['http_root'].strip('/') if options['http_root'].strip('/') else ''
    plexpy.HTTP_ROOT = root + '/'
    password = options['http_password']
    basic_auth = bool(password and options['http_basic_auth'])
    plexpy.AUTH_ENABLED = bool(password and not basic_auth)
    if password:
        login_allowed = ["Tautulli admin (username is '%s')" % options['http_username']]
        if plexpy.CONFIG.HTTP_PLEX_ADMIN:
            login_allowed.append("Plex admin")
        logger.info("Tautulli WebStart :: Web server authentication is enabled: %s.", ' and '.join(login_allowed))
    else:
        logger.warn("Tautulli WebStart :: Web server authentication is disabled!")
        if not plexpy.CONFIG.ALLOW_PUBLIC_NO_PASSWORD:
            logger.warn("Tautulli WebStart :: Without a password, only loopback and local network clients can connect. "
                        "Set allow_public_no_password = 1 in config.ini to change this.")

    check_peer = not password and not plexpy.CONFIG.ALLOW_PUBLIC_NO_PASSWORD
    controller = WebInterface()
    routes = _routes(controller)
    auth_routes = _routes(controller.auth)
    redirect_routes = _routes(BaseRedirect())
    data = Path(plexpy.PROG_DIR) / 'data' / 'interfaces' / 'default'
    static = {folder: StaticFiles(directory=data / folder, check_dir=False) for folder in _STATIC_DIRS}
    favicon = data / 'images' / 'favicon' / 'favicon.ico'
    sessions = _Sessions('tautulli_session_' + hash_pms_uuid())

    artwork = ArtworkRequests()

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as resources:
            artwork_client = AsyncHTTPClient()
            interactive_plex_client = AsyncHTTPClient()
            integration_client = AsyncHTTPClient()
            database_work = database.DatabaseWork()
            resources.push_async_callback(artwork_client.aclose)
            resources.push_async_callback(interactive_plex_client.aclose)
            resources.push_async_callback(integration_client.aclose)
            resources.push_async_callback(database_work.aclose)
            resources.push_async_callback(artwork.aclose)
            # An upstream outage can release many fallback responses at once.
            # Bundled placeholders need no file admission on the response path.
            placeholders = await workers.run(_load_artwork_placeholders, Path(plexpy.PROG_DIR) / 'data')
            yield {
                'plex_client': artwork_client,
                'interactive_plex_client': interactive_plex_client,
                'integration_client': integration_client,
                'database_work': database_work,
                'artwork_placeholders': placeholders,
            }

    # Use dedicated limiters so legacy network operations cannot occupy local workers.
    workers = webstate.RequestWorkers(_SYNC_WORKERS, _PENDING_SYNC_OPERATIONS)
    external_workers = webstate.RequestWorkers(_SYNC_WORKERS, _PENDING_SYNC_OPERATIONS)
    temporary_files = BoundedSemaphore(_TEMPORARY_FILE_LIMIT)
    cleanup_workers = CapacityLimiter(2)
    file_admission = WorkAdmission(_FILE_WORK_LIMIT)
    form_admission = WorkAdmission(_FORM_WORK_LIMIT)
    compression_admission = WorkAdmission(_COMPRESSION_WORK_LIMIT)

    async def cleanup_files(callbacks):
        for callback in callbacks:
            await to_thread.run_sync(callback, limiter=cleanup_workers)

    async def dispatch(scope, receive, send):
        started_at = get_running_loop().time()
        http = Request(scope, _limited_receive(receive))
        path = scope['path']
        inside_root = not root or path.startswith(root + '/') or path == root
        path_info = (path[len(root):] or '/') if inside_root else path
        address = http.client.host if http.client else ''
        raw_path = scope.get('raw_path')
        uri = raw_path.decode('ascii') if raw_path is not None else path
        query = scope['query_string'].decode('ascii')
        if query:
            uri += '?' + query
        state = webstate.RequestState(
            path_info=path_info, method=http.method, headers=http.headers, peer=address,
            remote=SimpleNamespace(ip=address), base='%s://%s' % (http.url.scheme, http.url.netloc),
            uri=uri, show_tracebacks=options.get('http_environment') == 'development',
            plex_client=getattr(http.state, 'plex_client', None),
            interactive_plex_client=getattr(http.state, 'interactive_plex_client', None),
            integration_client=getattr(http.state, 'integration_client', None),
            database_work=getattr(http.state, 'database_work', None),
            artwork=artwork, artwork_placeholders=getattr(http.state, 'artwork_placeholders', None),
            started_at=started_at,
            wait_for_disconnect=partial(_wait_for_disconnect, http.receive),
            workers=workers, external_workers=external_workers, temporary_files=temporary_files,
        )
        state.cookie.load(http.headers.get('cookie', ''))
        with webstate.request_context(state):
            try:
                try:
                    result = await handle(http, path_info, inside_root)
                except ClientDisconnect:
                    return
                except HTTPRedirect as exc:
                    result = RedirectResponse(urljoin(request.base + request.uri, exc.location), status_code=303)
                except WorkerBusy as exc:
                    result = _error(503, str(exc), {'Cache-Control': 'no-store'})
                except HTTPError as exc:
                    result = _error(exc.status_code, exc.detail, exc.headers)
                except Exception as exc:
                    logger.exception("Tautulli WebApp :: Unhandled error while serving a request")
                    if request.show_tracebacks:
                        result = await webstate.run_blocking(_exception_response, exc)
                    else:
                        result = _error(500, "The server encountered an unexpected condition.")
                result = _file_preconditions(result)
                with ExitStack() as slots:
                    if isinstance(result, FileResponse):
                        try:
                            slots.enter_context(file_admission.admit())
                        except WorkerBusy:
                            if state.file_overload_response is None:
                                raise
                            result = _file_preconditions(state.file_overload_response)

                    for morsel in response.cookie.values():
                        result.headers.append('Set-Cookie', morsel.OutputString())
                    if state.session:
                        state.session.set_cookie(result)
                    _set_security_headers(result.headers)
                    content_type = result.headers.get('Content-Type', '').partition(';')[0]
                    sender = result
                    if content_type in _GZIP_TYPES:
                        sender = GZipMiddleware(result, compression_admission=compression_admission.admit)
                    await sender(scope, receive, send)
            except WorkerBusy as exc:
                result = _error(503, str(exc), {'Cache-Control': 'no-store'})
                _set_security_headers(result.headers)
                await result(scope, receive, send)
            finally:
                # Temporary downloads must outlive the last response chunk.
                if state.cleanup:
                    await wait_for_completion(create_task(cleanup_files(state.cleanup)))

    async def handle(http, path, inside_root):
        name, *args = path.strip('/').split('/')
        name = name.replace('.', '_')
        static_folder = name if name in static and len(args) else None
        is_favicon = path == '/favicon.ico'

        if not inside_root:
            if name not in ('', 'status'):
                raise NotFound()
            return await _call(redirect_routes[name or 'index'], args, http, form_admission)
        if root and http.scope['path'] == root:
            raise HTTPRedirect(root + '/')

        if check_peer and name not in _PUBLIC_ROUTES and name not in static and not is_favicon:
            if refused := _no_password_gate():
                return refused
        if options['http_proxy']:
            _proxy(http.url.scheme)

        if basic_auth and name not in _PUBLIC_ROUTES and name != 'api':
            _require_basic_auth(options['http_username'], password)

        if static_folder or is_favicon:
            if is_favicon:
                if request.method not in ('GET', 'HEAD'):
                    raise HTTPError(405)
                result = await webstate.run_blocking(webstate.serve_file, favicon)
            else:
                with file_admission.admit():
                    result = await static[static_folder].get_response('/'.join(args), http.scope)
            result.headers['Cache-Control'] = 'max-age=%d' % _CACHE_SECONDS
            _cors()
            return result

        if name == 'auth':
            name, *args = args or ('index',)
            handler = auth_routes.get(name)
        else:
            handler = routes.get(name or 'index')
        if handler is None:
            raise NotFound()

        if path.split('/', 2)[1] != 'api':
            request.session = _Session(sessions, request.cookie.get(sessions.name))
        request.auth_require = getattr(handler, 'auth_require', None)
        if plexpy.AUTH_ENABLED and request.auth_require is not None:
            await request.database_work.run(webauth.check_auth)
        webauth.check_csrf_token()
        if getattr(handler, 'post_only', False):
            response.headers['Allow'] = 'POST'
            if request.method != 'POST':
                raise HTTPError(405)
        preflight = path.split('/', 2)[1] == 'api' and request.method == 'OPTIONS'
        _cors(preflight)
        if preflight:
            return Response(status_code=204, headers={'Content-Length': '0'})

        content = await _call(handler, args, http, form_admission)
        if name == 'status' and not args and not http.query_params and request.method in ('GET', 'HEAD'):
            # Plain liveness returns a small, fixed-shape result and needs no worker.
            return _json(content, response.status)
        return await _handler_response(content, handler)

    return Starlette(routes=[Mount('/', app=dispatch)], lifespan=lifespan)
