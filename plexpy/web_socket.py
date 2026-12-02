# -*- coding: utf-8 -*-

# This file is part of Tautulli.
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

# Mostly borrowed from https://github.com/trakt/Plex-Trakt-Scrobbler

import asyncio
import json
import logging
import ssl
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from anyio import CapacityLimiter, to_thread
import certifi
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, SecurityError, WebSocketException
from websockets.frames import Frame
from websockets.proxy import get_proxy
from websockets.uri import parse_uri

import plexpy
from plexpy import activity_handler, activity_processor, logger, plextv


_SOCKET_PATH = '/:/websockets/notifications'
_PING_INTERVAL = 10
_PING_TIMEOUT = 5
_probe_slots = BoundedSemaphore(4)

# Protocol-level debug logs include the authenticated handshake headers.
_protocol_log = logging.getLogger(__name__ + '.protocol')
_protocol_log.addHandler(logging.NullHandler())
_protocol_log.propagate = False
_protocol_log.setLevel(logging.CRITICAL + 1)


def start(jobs):
    if jobs.plex_socket is None or jobs.plex_socket.done():
        jobs.plex_socket = asyncio.create_task(run(jobs))


async def stop(jobs):
    if jobs.plex_socket is not None:
        jobs.plex_socket.cancel()
        await asyncio.gather(jobs.plex_socket, return_exceptions=True)


def on_connect():
    if plexpy.PLEX_SERVER_UP is None:
        plexpy.PLEX_SERVER_UP = True

    if not plexpy.PLEX_SERVER_UP:
        logger.info("Tautulli WebSocket :: The Plex Media Server is back up.")
        plexpy.PLEX_SERVER_UP = True

        jobs = plexpy._BACKGROUND_JOBS
        if jobs is not None and jobs.scheduler.get_job('on_intdown'):
            logger.debug("Tautulli WebSocket :: Cancelling scheduled Plex server down callback.")
            activity_handler.schedule_callback('on_intdown', remove_job=True, scheduler=jobs.scheduler)
        else:
            on_intup()

    plexpy.initialize_scheduler()


def on_disconnect():
    if plexpy.PLEX_SERVER_UP is None:
        plexpy.PLEX_SERVER_UP = False

    if plexpy.PLEX_SERVER_UP:
        logger.info("Tautulli WebSocket :: Unable to get a response from the server, Plex server is down.")
        plexpy.PLEX_SERVER_UP = False

        jobs = plexpy._BACKGROUND_JOBS
        if jobs is not None:
            delay = plexpy.CONFIG.NOTIFY_SERVER_CONNECTION_THRESHOLD
            logger.debug("Tautulli WebSocket :: Scheduling Plex server down callback in %d seconds.", delay)
            activity_handler.schedule_callback('on_intdown', func=on_intdown, args=(jobs.plex_client,),
                                               scheduler=jobs.scheduler, seconds=delay)

    activity_processor.ActivityProcessor().set_temp_stopped()
    plexpy.initialize_scheduler()


async def on_intdown(client):
    await plextv.notify_token_expired_async(client)
    plexpy.NOTIFY_QUEUE.put({'notify_action': 'on_intdown'})


def on_intup():
    plexpy.NOTIFY_QUEUE.put({'notify_action': 'on_intup'})


class _PlexConnection(connect):
    def process_redirect(self, error):
        redirect = super().process_redirect(error)
        if isinstance(redirect, str):
            origin = parse_uri(self.uri)
            destination = parse_uri(redirect)
            if (origin.secure, origin.host, origin.port) != (destination.secure, destination.host, destination.port):
                return SecurityError('Plex WebSocket redirect changed origin')
        return redirect


class _FrameTrackingSocket(ClientConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_frame = self.loop.time()

    def process_event(self, event):
        if isinstance(event, Frame):
            self.last_frame = self.loop.time()
        super().process_event(event)

    async def receive(self, timeout):
        # The historic socket timeout covered any frame, including ping/pong.
        # A quiet application stream can still be serving control traffic.
        started_at = self.loop.time()
        while True:
            last_activity = max(started_at, self.last_frame)
            try:
                async with asyncio.timeout_at(last_activity + timeout):
                    return await self.recv(decode=False)
            except TimeoutError:
                if self.last_frame <= last_activity:
                    raise


def _transport_options(uri, verify):
    destination = parse_uri(uri)
    proxy = get_proxy(destination)
    options = {'proxy': proxy}
    if proxy and urlsplit(proxy).scheme == 'https':
        options['proxy_ssl'] = ssl.create_default_context()
    if destination.secure:
        context = ssl.create_default_context()
        if verify:
            # Packaged apps can have no system CA store.
            context.load_verify_locations(certifi.where())
        else:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        options['ssl'] = context
    return options


async def _connection(uri, token, verify, timeout):
    options = await to_thread.run_sync(_transport_options, uri, verify)
    url = urlsplit(uri)
    origin = ('https' if url.scheme == 'wss' else 'http') + '://' + url.netloc.rsplit('@', 1)[-1]
    return _PlexConnection(
        uri, origin=origin, additional_headers={'X-Plex-Token': token} if token else None,
        ping_interval=None, compression=None, open_timeout=timeout, close_timeout=_PING_TIMEOUT,
        max_size=1024 * 1024, max_queue=8, logger=_protocol_log,
        create_connection=_FrameTrackingSocket, **options,
    )


async def test_connection(server_url, use_ssl):
    # Server discovery can run before the monitoring socket is configured.
    # Reject overlapping excess probes before allocating a TCP connection.
    if not _probe_slots.acquire(blocking=False):
        return False

    try:
        uri = 'ws' + server_url[4:].rstrip('/') + _SOCKET_PATH
        secure = 'secure ' if use_ssl else ''
        logger.debug("Testing %swebsocket connection...", secure)
        async with await _connection(uri, plexpy.CONFIG.PMS_TOKEN,
                                     plexpy.CONFIG.VERIFY_SSL_CERT, plexpy.CONFIG.PMS_TIMEOUT):
            pass
    except Exception as error:
        logger.error("Websocket connection test failed: %s", error)
        return False
    finally:
        _probe_slots.release()

    logger.debug("Websocket connection test successful.")
    return True


async def _ping(connection, failed):
    misses = 0
    loop = asyncio.get_running_loop()
    while True:
        next_ping = loop.time() + _PING_INTERVAL
        if not plexpy.CONFIG.WEBSOCKET_MONITOR_PING_PONG:
            misses = 0
            await asyncio.sleep(_PING_INTERVAL)
            continue
        try:
            pong = await connection.ping()
            async with asyncio.timeout(_PING_TIMEOUT):
                await asyncio.shield(pong)
        except ConnectionClosed:
            return
        except TimeoutError:
            misses += 1
            logger.warning("Tautulli WebSocket :: Failed to receive pong from websocket, ping attempt %s.", misses)
            if misses >= plexpy.CONFIG.WEBSOCKET_CONNECTION_ATTEMPTS:
                failed.set()
                await connection.close()
                return
        else:
            misses = 0

        await asyncio.sleep(max(0, next_ping - loop.time()))


async def run(jobs):
    settings = plexpy.CONFIG
    secure = settings.PMS_SSL and settings.PMS_URL.startswith('https://')
    if secure:
        uri = 'wss' + settings.PMS_URL[5:].rstrip('/') + _SOCKET_PATH
    else:
        host = settings.PMS_IP
        if ':' in host and not host.startswith('['):
            host = f'[{host}]'
        uri = f'ws://{host}:{settings.PMS_PORT}{_SOCKET_PATH}'

    token, verify, timeout = settings.PMS_TOKEN, settings.VERIFY_SSL_CERT, settings.PMS_TIMEOUT
    # Process each event in order. The protocol's bounded receive window
    # supplies backpressure while the legacy activity worker is occupied.
    events = CapacityLimiter(1)
    reconnects = 0
    connected = False
    logger.info("Tautulli WebSocket :: Opening %swebsocket.", 'secure ' if secure else '')

    try:
        while True:
            if reconnects > 1:
                await asyncio.sleep(settings.WEBSOCKET_CONNECTION_TIMEOUT)
            if reconnects:
                logger.warning("Tautulli WebSocket :: Reconnection attempt %s.", reconnects)
            failed = asyncio.Event()
            try:
                async with await _connection(uri, token, verify, timeout) as connection:
                    logger.info("Tautulli WebSocket :: Ready")
                    plexpy.WS_CONNECTED = True
                    if not connected:
                        connected = True
                        await to_thread.run_sync(on_connect, limiter=events)

                    ping = asyncio.create_task(_ping(connection, failed))
                    try:
                        while True:
                            try:
                                message = await connection.receive(timeout)
                            except TimeoutError:
                                failed.set()
                                raise
                            reconnects = 0
                            if any(marker in message for marker in _EVENT_TYPE_TOKENS):
                                await to_thread.run_sync(process, message, limiter=events)
                    finally:
                        ping.cancel()
                        await asyncio.gather(ping, return_exceptions=True)
            except ConnectionClosed:
                if not reconnects:
                    logger.warning("Tautulli WebSocket :: Connection has closed.")
            except (OSError, ValueError, WebSocketException) as error:
                logger.error("Tautulli WebSocket :: %s.", error)
            except Exception:
                logger.exception("Tautulli WebSocket :: Failed to handle the Plex connection.")
                break

            if failed.is_set() or not connected or reconnects >= settings.WEBSOCKET_CONNECTION_ATTEMPTS:
                break
            reconnects += 1
    finally:
        plexpy.WS_CONNECTED = False

    await jobs.run_database(on_disconnect)


# The event types Tautulli processes; anything else is discarded before
# paying for the UTF-8 decode, debug-log write, and JSON parse
_EVENT_TYPE_TOKENS = (b'"playing"', b'"timeline"', b'"reachability"')


def process(data):
    try:
        data = data.decode('utf-8')
        logger.websocket_debug(data)
        event = json.loads(data)
    except Exception as e:
        logger.warn("Tautulli WebSocket :: Error decoding message from websocket: %s" % e, exc_info=True)
        logger.websocket_error(data)
        return False

    event = event.get('NotificationContainer', event)
    event_type = event.get('type')

    if not event_type:
        return False

    if event_type == 'playing':
        event_data = event.get('PlaySessionStateNotification', event.get('_children', {}))

        if not event_data:
            logger.warn("Tautulli WebSocket :: Session event found but unable to get websocket data.")
            return False

        try:
            activity = activity_handler.ActivityHandler(timeline=event_data[0])
            activity.process()
        except Exception as e:
            logger.exception("Tautulli WebSocket :: Failed to process session data: %s." % e)

    elif event_type == 'timeline':
        event_data = event.get('TimelineEntry', event.get('_children', {}))

        if not event_data:
            logger.warn("Tautulli WebSocket :: Timeline event found but unable to get websocket data.")
            return False

        try:
            activity = activity_handler.TimelineHandler(timeline=event_data[0])
            activity.process()
        except Exception as e:
            logger.exception("Tautulli WebSocket :: Failed to process timeline data: %s." % e)

    elif event_type == 'reachability':
        event_data = event.get('ReachabilityNotification', event.get('_children', {}))

        if not event_data:
            logger.warn("Tautulli WebSocket :: Reachability event found but unable to get websocket data.")
            return False

        try:
            activity = activity_handler.ReachabilityHandler(data=event_data[0])
            activity.process()
        except Exception as e:
            logger.exception("Tautulli WebSocket :: Failed to process reachability data: %s." % e)

    return True
