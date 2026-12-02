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

import asyncio
import os
import ssl
import threading

import uvicorn

import plexpy
from plexpy import logger
from plexpy.executor import BoundedThreadPool, SHUTDOWN_TIMEOUT
from plexpy.helpers import create_https_certificates


_server = None


class _Server(uvicorn.Server):
    def __init__(self, config):
        super().__init__(config)
        self.ready = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self.run, name='Tautulli Web Server', daemon=True)

    async def startup(self, sockets=None):
        # asyncio's native connections can still submit DNS lookups to the
        # loop executor. Bound that downstream queue separately from HTTP.
        asyncio.get_running_loop().set_default_executor(
            BoundedThreadPool(max_workers=32, thread_name_prefix='Web I/O'))
        await super().startup(sockets)
        self.ready.set()

    def run(self, sockets=None):
        try:
            super().run(sockets)
        except (Exception, SystemExit) as error:
            # Uvicorn exits its server thread on bind and lifespan startup failures.
            self.error = error
            if self.started:
                logger.exception("Tautulli WebStart :: Web server stopped unexpectedly.")
        finally:
            self.ready.set()


def start():
    global _server
    settings = plexpy.CONFIG
    http_root = settings.HTTP_ROOT.strip('/')
    plexpy.HTTP_ROOT = f'/{http_root}/' if http_root else '/'
    options = {
        'http_host': settings.HTTP_HOST,
        'http_port': plexpy.HTTP_PORT,
        'http_root': plexpy.HTTP_ROOT,
        'http_environment': settings.HTTP_ENVIRONMENT,
        'http_proxy': settings.HTTP_PROXY,
        'http_username': settings.HTTP_USERNAME,
        'http_password': settings.HTTP_PASSWORD,
        'http_basic_auth': settings.HTTP_BASIC_AUTH,
    }

    try:
        from plexpy.webapp import create_app

        logger.start_async()
        context = _ssl_context()
        app = create_app(options)
        config = uvicorn.Config(
            app,
            host=options['http_host'],
            port=options['http_port'],
            loop='asyncio',
            http='h11',
            ws='none',
            lifespan='on',
            log_config=None,
            access_log=False,
            # Access policy needs the socket peer before any proxy rewriting.
            proxy_headers=False,
            server_header=False,
            timeout_keep_alive=60,
            timeout_graceful_shutdown=10,
            ssl_context_factory=(lambda config, default: context) if context else None,
        )

        protocol = 'https' if context else 'http'
        logger.info("Tautulli WebStart :: Starting Tautulli web server on %s://%s:%d%s",
                    protocol, config.host, config.port, plexpy.HTTP_ROOT)
        server = _Server(config)
        server.thread.start()
        _server = server
        server.ready.wait()
        if not server.started or server.error is not None:
            error = server.error
            if isinstance(error, SystemExit):
                # Uvicorn logs the underlying socket or lifespan error before exiting.
                error = None
            raise RuntimeError(error or f'Unable to serve {config.host}:{config.port}')
    except Exception as error:
        message = f'Failed to start Tautulli: {error}'
        logger.error("Tautulli WebStart :: %s", message)
        plexpy.alert_message(message)
        raise SystemExit(1) from error


def stop(*, timeout=SHUTDOWN_TIMEOUT):
    global _server
    server = _server
    if server is None:
        return

    logger.info("Tautulli WebStart :: Stopping Tautulli web server...")
    server.should_exit = True
    server.thread.join(timeout)
    if server.thread.is_alive():
        raise TimeoutError('Web server did not finish shutting down')
    _server = None


def restart():
    # The main loop drains active requests. A handler calling restart must be
    # able to return before the server thread can finish draining it.
    if not plexpy.SIGNAL:
        plexpy.SIGNAL = 'restart-web'


def _ssl_context():
    settings = plexpy.CONFIG
    if not settings.ENABLE_HTTPS:
        return None

    cert, key = settings.HTTPS_CERT, settings.HTTPS_KEY
    if settings.HTTPS_CREATE_CERT and not (os.path.isfile(cert) and os.path.isfile(key)):
        if not create_https_certificates(cert, key):
            logger.warning("Tautulli WebStart :: Unable to create certificate and key. Disabling HTTPS.")
            return None

    if not (os.path.isfile(cert) and os.path.isfile(key)):
        logger.warning("Tautulli WebStart :: Disabled HTTPS because of missing certificate and key.")
        return None

    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=settings.HTTPS_CERT_CHAIN or None)
    min_tls_version = settings.HTTPS_MIN_TLS_VERSION.replace('.', '_')
    context.minimum_version = getattr(ssl.TLSVersion, min_tls_version, ssl.TLSVersion.TLSv1_2)
    context.load_cert_chain(cert, key)
    logger.debug("Tautulli WebStart :: Minimum TLS version set to %s.", context.minimum_version.name)
    return context
