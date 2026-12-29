# -*- coding: utf-8 -*-

#  This file is part of Tautulli.
#
#  Tautulli is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Tautulli is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Tautulli.  If not, see <http://www.gnu.org/licenses/>.

import functools
import json
import os
import ssl
import sys
from ipaddress import ip_network
from pathlib import Path

import cheroot.errors
import cherrypy
import cherrypy_cors

import plexpy
from plexpy import logger
from plexpy import webauth
from plexpy.helpers import create_https_certificates, hash_pms_uuid, is_valid_ip
from plexpy.webserve import WebInterface, BaseRedirect


def _patch_cheroot_makefile():
    """Patch cheroot makefile to handle socket errors during cleanup.

    When pages are refreshed quickly, sockets can become invalid before
    the buffer finishes flushing, causing OSError exceptions during cleanup.
    This patch catches those errors to prevent "Exception ignored in __del__" warnings.
    """
    try:
        import _pyio as io
        from cheroot import makefile

        def _flush_unlocked_patched(self):
            """Patched version that handles OSError during socket writes."""
            self._checkClosed('flush of closed file')
            while self._write_buf:
                try:
                    n = self.raw.write(bytes(self._write_buf))
                except io.BlockingIOError as e:
                    n = e.characters_written
                except OSError:
                    # Socket is no longer valid (e.g., on rapid page refresh)
                    # Clear the buffer and exit to avoid exception during cleanup
                    self._write_buf.clear()
                    break
                del self._write_buf[:n]

        makefile.BufferedWriter._flush_unlocked = _flush_unlocked_patched
    except Exception:
        logger.debug("Tautulli WebStart :: Unable to patch the cheroot socket writer.", exc_info=True)


def _patch_cherrypy_cors_preflight():
    """Monkey patch vendored cherrypy_cors preflight validation.

    The vendored cherrypy_cors implementation compares the requested
    method and request headers using exact case, which can cause valid
    preflight requests to fail and drop the CORS preflight headers.
    """
    try:
        cors_cls = cherrypy_cors.CORS
    except AttributeError:
        return

    def _has_valid_method(self, allowed_methods):
        return (
            self.requested_method
            and self.requested_method.upper() in [method.upper() for method in allowed_methods]
        )

    def _valid_headers(self, allowed_headers):
        if self.requested_headers and allowed_headers:
            allowed_headers = [header.lower() for header in allowed_headers]
            for header in self.requested_headers.split(','):
                if header.strip().lower() not in allowed_headers:
                    return False
        return True

    cors_cls._has_valid_method = _has_valid_method
    cors_cls._valid_headers = _valid_headers


class PublicDispatcher(cherrypy.dispatch.Dispatcher):
    """Find the handler for a path without following underscore attributes.

    A handler found through a private attribute keeps the config of the path
    in front of it, such as the login exemption of /image.
    """

    def find_handler(self, path):
        func, vpath = super().find_handler(path)
        segments = [segment for segment in path.split('/') if segment]
        # The segments in vpath are arguments of the handler. The rest are
        # attribute names, after punctuation is translated to underscores.
        if any(segment.translate(self.translate).startswith('_')
               for segment in segments[:len(segments) - len(vpath)]):
            return None, []
        return func, vpath


def start():
    logger.info("Tautulli WebStart :: Initializing Tautulli web server...")
    web_config = {
        'http_port': plexpy.HTTP_PORT,
        'http_host': plexpy.CONFIG.HTTP_HOST,
        'http_root': plexpy.CONFIG.HTTP_ROOT,
        'http_environment': plexpy.CONFIG.HTTP_ENVIRONMENT,
        'http_proxy': plexpy.CONFIG.HTTP_PROXY,
        'enable_https': plexpy.CONFIG.ENABLE_HTTPS,
        'https_cert': plexpy.CONFIG.HTTPS_CERT,
        'https_cert_chain': plexpy.CONFIG.HTTPS_CERT_CHAIN,
        'https_key': plexpy.CONFIG.HTTPS_KEY,
        'https_min_tls_version': plexpy.CONFIG.HTTPS_MIN_TLS_VERSION,
        'http_username': plexpy.CONFIG.HTTP_USERNAME,
        'http_password': plexpy.CONFIG.HTTP_PASSWORD,
        'http_basic_auth': plexpy.CONFIG.HTTP_BASIC_AUTH
    }
    initialize(web_config)


def stop():
    logger.info("Tautulli WebStart :: Stopping Tautulli web server...")
    cherrypy.engine.exit()
    cherrypy.server.httpserver = None


def restart():
    logger.info("Tautulli WebStart :: Restarting Tautulli web server...")
    stop()
    start()


def initialize(options):
    # Monkey-patch vendored cherrypy_cors preflight validation to handle case-insensitive method and header checks
    _patch_cherrypy_cors_preflight()
    cherrypy_cors.install()

    # Monkey-patch cheroot makefile to handle socket errors during cleanup
    _patch_cheroot_makefile()

    # HTTPS stuff stolen from sickbeard
    enable_https = options['enable_https']
    https_cert = options['https_cert']
    https_cert_chain = options['https_cert_chain']
    https_key = options['https_key']

    if enable_https:
        # If either the HTTPS certificate or key do not exist, try to make self-signed ones.
        if plexpy.CONFIG.HTTPS_CREATE_CERT and \
                (not (https_cert and os.path.exists(https_cert)) or
                 not (https_key and os.path.exists(https_key))):
            if not create_https_certificates(https_cert, https_key):
                logger.warn("Tautulli WebStart :: Unable to create certificate and key. Disabling HTTPS")
                enable_https = False

        if not (os.path.exists(https_cert) and os.path.exists(https_key)):
            logger.warn("Tautulli WebStart :: Disabled HTTPS because of missing certificate and key.")
            enable_https = False

    options_dict = {
        'server.socket_port': options['http_port'],
        'server.socket_host': options['http_host'],
        'environment': options['http_environment'],
        'server.thread_pool': plexpy.CONFIG.HTTP_THREAD_POOL,
        'server.max_request_body_size': 1073741824,
        'server.socket_timeout': 60,
        'tools.encode.on': True,
        'tools.encode.encoding': 'utf-8',
        'tools.decode.on': True,
    }

    if plexpy.DEV:
        options_dict['environment'] = "test_suite"
        options_dict['engine.autoreload.on'] = True

    if enable_https:
        context = ssl.create_default_context(
            purpose=ssl.Purpose.CLIENT_AUTH,
            cafile=https_cert_chain
        )

        min_tls_version = options['https_min_tls_version'].replace('.', '_')
        context.minimum_version = getattr(ssl.TLSVersion, min_tls_version, ssl.TLSVersion.TLSv1_2)
        logger.debug("Tautulli WebStart :: Minimum TLS version set to %s.", context.minimum_version.name)

        context.load_cert_chain(https_cert, https_key)

        options_dict['server.ssl_context'] = context
        options_dict['server.ssl_certificate'] = https_cert
        options_dict['server.ssl_certificate_chain'] = https_cert_chain
        options_dict['server.ssl_private_key'] = https_key
        protocol = "https"
    else:
        protocol = "http"

    if options['http_proxy']:
        # Overwrite cherrypy.tools.proxy with our own proxy handler
        cherrypy.tools.proxy = cherrypy.Tool('before_handler', proxy, priority=1)

    if options['http_password']:
        login_allowed = ["Tautulli admin (username is '%s')" % options['http_username']]
        if plexpy.CONFIG.HTTP_PLEX_ADMIN:
            login_allowed.append("Plex admin")

        logger.info("Tautulli WebStart :: Web server authentication is enabled: %s.", ' and '.join(login_allowed))

        if options['http_basic_auth']:
            plexpy.AUTH_ENABLED = False
            basic_auth_enabled = True
        else:
            plexpy.AUTH_ENABLED = True
            basic_auth_enabled = False
            cherrypy.tools.auth = cherrypy.Tool('before_handler', webauth.check_auth, priority=2)
    else:
        logger.warn("Tautulli WebStart :: Web server authentication is disabled!")
        if not plexpy.CONFIG.ALLOW_PUBLIC_NO_PASSWORD:
            logger.warn("Tautulli WebStart :: Without a password, only loopback and local network "
                        "clients can connect. Set allow_public_no_password = 1 in config.ini to change this.")

        plexpy.AUTH_ENABLED = False
        basic_auth_enabled = False

    if options['http_root'].strip('/'):
        plexpy.HTTP_ROOT = options['http_root'] = '/' + str(options['http_root'].strip('/')) + '/'
    else:
        plexpy.HTTP_ROOT = options['http_root'] = '/'

    cherrypy.tools.csrf = cherrypy.Tool('before_handler', webauth.check_csrf_token, priority=3)
    cherrypy.tools.nopwgate = cherrypy.Tool('before_handler', no_password_gate, priority=0)
    cherrypy.tools.secheaders = cherrypy.Tool('before_finalize', set_security_headers)

    logger.info("Tautulli WebStart :: Thread Pool Size: %d.", plexpy.CONFIG.HTTP_THREAD_POOL)
    cherrypy.config.update(options_dict)

    conf = {
        '/': {
            'request.dispatch': PublicDispatcher(),
            'tools.staticdir.root': os.path.join(plexpy.PROG_DIR, 'data'),
            'tools.proxy.on': bool(options['http_proxy']),
            'tools.gzip.on': True,
            'tools.gzip.mime_types': ['text/html', 'text/plain', 'text/css',
                                      'text/javascript', 'application/json',
                                      'application/javascript'],
            'tools.sessions.on': True,
            'tools.sessions.name': f'tautulli_session_{hash_pms_uuid()}',
            # 'early' locking holds an exclusive per-session lock for the
            # entire duration of every request, serializing all parallel
            # requests from the same browser (graph XHRs, poster images).
            # The session is only ever written when the CSRF token is set;
            # those sites call acquire_lock() explicitly.
            'tools.sessions.locking': 'explicit',
            'tools.auth.on': plexpy.AUTH_ENABLED,
            'tools.auth_basic.on': basic_auth_enabled,
            'tools.auth_basic.realm': 'Tautulli web server',
            'tools.auth_basic.checkpassword': cherrypy.lib.auth_basic.checkpassword_dict({
                options['http_username']: options['http_password']}),
            'tools.csrf.on': True,
            'tools.nopwgate.on': not options['http_password'] and not plexpy.CONFIG.ALLOW_PUBLIC_NO_PASSWORD,
            'tools.secheaders.on': True,
            'error_page.default': error_page,
            'cors.expose.on': True,
        },
        '/api': {
            'tools.auth_basic.on': False,
            'tools.sessions.on': False,
        },
        '/status': {
            'tools.nopwgate.on': False,
            'tools.auth_basic.on': False,
            'tools.sessions.on': True,
        },
        '/newsletter': {
            'tools.nopwgate.on': False,
            'tools.auth_basic.on': False,
            'tools.sessions.on': True,
        },
        '/image': {
            'tools.nopwgate.on': False,
            'tools.auth_basic.on': False,
            'tools.sessions.on': True,
        },
        '/images': {
            'tools.nopwgate.on': False,
            'tools.staticdir.on': True,
            'tools.staticdir.dir': "interfaces/default/images",
            'tools.staticdir.content_types': {'svg': 'image/svg+xml'},
            'tools.expires.on': True,
            'tools.expires.secs': 60 * 60 * 24 * 30,  # 30 days
            'tools.sessions.on': False,
            'tools.auth.on': False,
        },
        '/css': {
            'tools.nopwgate.on': False,
            'tools.staticdir.on': True,
            'tools.staticdir.dir': "interfaces/default/css",
            'tools.expires.on': True,
            'tools.expires.secs': 60 * 60 * 24 * 30,  # 30 days
            'tools.sessions.on': False,
            'tools.auth.on': False,
        },
        '/fonts': {
            'tools.nopwgate.on': False,
            'tools.staticdir.on': True,
            'tools.staticdir.dir': "interfaces/default/fonts",
            'tools.expires.on': True,
            'tools.expires.secs': 60 * 60 * 24 * 30,  # 30 days
            'tools.sessions.on': False,
            'tools.auth.on': False,
        },
        '/js': {
            'tools.nopwgate.on': False,
            'tools.staticdir.on': True,
            'tools.staticdir.dir': "interfaces/default/js",
            'tools.expires.on': True,
            'tools.expires.secs': 60 * 60 * 24 * 30,  # 30 days
            'tools.sessions.on': False,
            'tools.auth.on': False,
        },
        '/favicon.ico': {
            'tools.nopwgate.on': False,
            'tools.staticfile.on': True,
            'tools.staticfile.filename': os.path.abspath(os.path.join(
                plexpy.PROG_DIR, 'data/interfaces/default/images/favicon/favicon.ico')),
            'tools.expires.on': True,
            'tools.expires.secs': 60 * 60 * 24 * 30,  # 30 days
            'tools.sessions.on': False,
            'tools.auth.on': False,
        }
    }

    # Catch shutdown errors that can break cherrypy/cheroot
    # See https://github.com/cherrypy/cheroot/issues/710
    try:
        cheroot.errors.acceptable_sock_shutdown_exceptions += (OSError,)
    except AttributeError:
        pass

    cherrypy.tree.mount(WebInterface(), options['http_root'], config=conf)
    if plexpy.HTTP_ROOT != '/':
        cherrypy.tree.mount(BaseRedirect(), '/')

    try:
        logger.info("Tautulli WebStart :: Starting Tautulli web server on %s://%s:%d%s", protocol,
                    options['http_host'], options['http_port'], options['http_root'])
        if not plexpy.DEV:
            cherrypy.server.start()
        else:
            cherrypy.engine.signals.subscribe()
            cherrypy.engine.start()
            cherrypy.engine.block()
    except IOError as e:
        logger.error("Tautulli WebStart :: Failed to start Tautulli: %s", e)
        plexpy.alert_message('Failed to start Tautulli: %s' % e)
        sys.exit(1)

    cherrypy.server.wait()


def error_page(status, message, traceback, version):
    cherrypy.response.headers['Content-Type'] = 'application/json'
    return json.dumps({"status": status, "message": message, "error": True}).encode('utf-8')


def proxy():
    # Change cherrpy.tools.proxy.local header if X-Forwarded-Host header is not present
    local = 'X-Forwarded-Host'
    if not cherrypy.request.headers.get('X-Forwarded-Host'):
        if cherrypy.request.headers.get('X-Host'):  # lighttpd
            local = 'X-Host'
        elif cherrypy.request.headers.get('Origin'):  # Squid
            local = 'Origin'
        elif cherrypy.request.headers.get('Host'):  # nginx
            local = 'Host'

    # Call original cherrypy proxy tool with the new local
    cherrypy.lib.cptools.proxy(local=local)


_FORWARD_HEADERS = ('X-Forwarded-For', 'Forwarded', 'X-Real-IP', 'Via')
_LOCAL_NETWORKS = [ip_network(n) for n in (
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10',
    '169.254.0.0/16', '::1/128', 'fc00::/7', 'fe80::/10')]


def _parse_ip(address):
    ip = is_valid_ip(str(address).split('%')[0].strip())
    if ip is False:
        return None
    return ip.ipv4_mapped or ip if ip.version == 6 else ip


def _is_local(ip):
    return ip is not None and any(ip in net for net in _LOCAL_NETWORKS)


@functools.lru_cache(maxsize=1000)
def _log_refused(client, reason):
    logger.warn("Tautulli WebStart :: Refused %s. No password is set. %s", client, reason)


def no_password_gate():
    """Refuse clients outside the local network while no password is set."""
    request = cherrypy.request
    # The proxy tool overwrites remote.ip, so read the real peer from WSGI.
    peer = _parse_ip(request.wsgi_environ.get('REMOTE_ADDR'))
    client = peer
    reason = None

    if _is_local(peer):
        xff = request.headers.get('X-Forwarded-For')
        if plexpy.CONFIG.HTTP_PROXY and xff:
            # The client controls the leftmost entry. The trusted proxy adds the rightmost.
            client = _parse_ip(xff.split(',')[-1])
        elif any(request.headers.get(h) for h in _FORWARD_HEADERS):
            reason = ("The reverse proxy must send X-Forwarded-For." if plexpy.CONFIG.HTTP_PROXY else
                      "A reverse proxy forwarded this request, and Enable HTTP Proxy is off.")

    if reason is None:
        if _is_local(client):
            return
        if client is None:
            reason = "Tautulli could not read the client address."
        else:
            reason = "The client address %s is not on the local network." % client
            if client.version == 6:
                reason += " Public IPv6 addresses count as remote."

    _log_refused(str(client or peer), reason)

    response = cherrypy.response
    response.status = 403
    response.headers['Content-Type'] = 'text/plain;charset=utf-8'
    response.body = ("Tautulli refused this connection because no password is set and "
                     "you are not on the local network.\n\n"
                     "Connect to Tautulli from the local network to set a password in the Settings.\n").encode('utf-8')
    request.handler = None


def set_security_headers():
    headers = cherrypy.response.headers
    headers['X-Content-Type-Options'] = 'nosniff'
    headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    if plexpy.CONFIG.X_FRAME_OPTIONS not in ('', '*'):
        headers['X-Frame-Options'] = plexpy.CONFIG.X_FRAME_OPTIONS
