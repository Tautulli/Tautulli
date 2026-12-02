"""ASGI adapter for Tautulli's web handlers."""

from base64 import b64decode
from binascii import Error as Base64Error
from collections import OrderedDict
from contextlib import asynccontextmanager
from functools import lru_cache
from hmac import compare_digest
from inspect import signature
from http import HTTPStatus
from ipaddress import ip_network
import json
from pathlib import Path
from secrets import token_hex
from threading import Lock
from time import monotonic
from traceback import format_exc
from types import SimpleNamespace
from urllib.parse import urljoin

from anyio import CapacityLimiter, CancelScope
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

import plexpy
from plexpy import logger, webauth, webstate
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


def _handler_response(content, handler):
    if isinstance(content, Response):
        return content
    if getattr(handler, 'json_out', False) or isinstance(content, (dict, list)):
        return _json(content, response.status)
    return Response(content, status_code=response.status, media_type='text/html')



def _file_preconditions(result):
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


async def _call(handler, args, http):
    kwargs = _parameters(http.query_params)
    if request.method in ('POST', 'PUT', 'PATCH'):
        content_length = http.headers.get('content-length')
        try:
            if content_length and int(content_length) > _MAX_REQUEST_SIZE:
                raise HTTPError(413)
        except ValueError:
            raise HTTPError(400, 'Invalid Content-Length') from None

        async with http.form(max_part_size=_MAX_REQUEST_SIZE) as form:
            for name, value in _parameters(form).items():
                if name in kwargs:
                    query_value = kwargs[name]
                    query_values = query_value if isinstance(query_value, list) else [query_value]
                    value = query_values + (value if isinstance(value, list) else [value])
                kwargs[name] = value
            return await _invoke(handler, args, kwargs)

    return await _invoke(handler, args, kwargs)


async def _invoke(handler, args, kwargs):
    try:
        signature(handler).bind(*args, **kwargs)
    except TypeError:
        raise NotFound() from None
    return await webstate.invoke(handler, *args, **kwargs)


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

    @asynccontextmanager
    async def lifespan(app):
        from plexpy.http_handler import AsyncPlexClient
        client = AsyncPlexClient()
        try:
            yield {'plex_client': client}
        finally:
            await client.aclose()

    # Use dedicated limiters so legacy network operations cannot occupy local workers.
    workers = CapacityLimiter(_SYNC_WORKERS)
    external_workers = CapacityLimiter(_SYNC_WORKERS)

    async def dispatch(scope, receive, send):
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
            workers=workers, external_workers=external_workers,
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
                except HTTPError as exc:
                    result = _error(exc.status_code, exc.detail, exc.headers)
                except Exception:
                    logger.exception("Tautulli WebApp :: Unhandled error while serving a request")
                    result = _error(500, format_exc() if request.show_tracebacks else
                                    "The server encountered an unexpected condition.")
                for name, value in response.headers.items():
                    result.headers[name] = value
                result = _file_preconditions(result)
                for morsel in response.cookie.values():
                    result.headers.append('Set-Cookie', morsel.OutputString())
                if state.session:
                    state.session.set_cookie(result)
                _set_security_headers(result.headers)
                content_type = result.headers.get('Content-Type', '').partition(';')[0]
                if content_type in _GZIP_TYPES:
                    await GZipMiddleware(result)(scope, receive, send)
                else:
                    await result(scope, receive, send)
            finally:
                # Temporary downloads must outlive the last response chunk.
                with CancelScope(shield=True):
                    for cleanup in state.cleanup:
                        await webstate.run_blocking(cleanup)

    async def handle(http, path, inside_root):
        name, *args = path.strip('/').split('/')
        name = name.replace('.', '_')
        static_folder = name if name in static and len(args) else None
        is_favicon = path == '/favicon.ico'

        if not inside_root:
            if name not in ('', 'status'):
                raise NotFound()
            return await _call(redirect_routes[name or 'index'], args, http)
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
            await webstate.run_blocking(webauth.check_auth)
        webauth.check_csrf_token()
        if getattr(handler, 'post_only', False):
            response.headers['Allow'] = 'POST'
            if request.method != 'POST':
                raise HTTPError(405)
        preflight = path.split('/', 2)[1] == 'api' and request.method == 'OPTIONS'
        _cors(preflight)
        if preflight:
            return Response(status_code=204, headers={'Content-Length': '0'})

        return _handler_response(await _call(handler, args, http), handler)

    return Starlette(routes=[Mount('/', app=dispatch)], lifespan=lifespan)
