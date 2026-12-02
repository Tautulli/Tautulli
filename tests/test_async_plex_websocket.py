import asyncio
from http import HTTPStatus
from threading import Event

import httpx
from websockets.asyncio.server import ServerConnection, serve
from websockets.frames import Frame, Opcode

import plexpy
from plexpy import plextv, web_socket
from plexpy.background import BackgroundJobs
from tests.test_background_jobs import live_web, no_network


def test_slow_activity_consumer_leaves_native_socket_and_web_responsive(
        live_web, app_config, monkeypatch):
    processing = Event()
    release = Event()
    processed = []
    monkeypatch.setattr(plexpy, 'WS_CONNECTED', False)
    monkeypatch.setattr(plexpy, 'PLEX_SERVER_UP', None)
    app_config.PMS_IP = '127.0.0.1'
    app_config.PMS_TOKEN = 'fixture-token'
    app_config.WEBSOCKET_MONITOR_PING_PONG = 0
    monkeypatch.setattr(web_socket, '_PING_INTERVAL', 0.1)

    def process(message):
        processed.append(message)
        if b'first' in message:
            processing.set()
            assert release.wait(5), 'The activity worker never resumed'

    monkeypatch.setattr(web_socket, 'process', process)

    async def exercise():
        opened = asyncio.Queue()
        ping = asyncio.Event()
        second_processed = b'{"type":"playing","title":"second"}'

        class ObservePing(ServerConnection):
            def process_event(self, event):
                super().process_event(event)
                if isinstance(event, Frame) and event.opcode == Opcode.PING:
                    ping.set()

        async def plex(socket):
            opened.put_nowait(socket)
            await socket.wait_closed()

        async with serve(plex, '127.0.0.1', 0, create_connection=ObservePing, ping_interval=None) as listener:
            app_config.PMS_PORT = listener.sockets[0].getsockname()[1]
            jobs = BackgroundJobs()
            monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
            monkeypatch.setattr(plexpy, 'SCHED', jobs.scheduler)

            async def start():
                web_socket.start(jobs)
                # Repeated requests to open the listener share one owner.
                web_socket.start(jobs)

            async def pulse():
                return 'background loop responded'

            try:
                await asyncio.wrap_future(jobs.submit(start()))
                socket = await asyncio.wait_for(opened.get(), 3)
                assert socket.request.path == '/:/websockets/notifications'
                assert socket.request.headers['X-Plex-Token'] == 'fixture-token'
                assert not ping.is_set()
                app_config.WEBSOCKET_MONITOR_PING_PONG = 1
                await asyncio.wait_for(ping.wait(), 3)
                await socket.send('{"type":"ignored"}')
                await socket.send('{"type":"playing","title":"first"}')
                assert await asyncio.to_thread(processing.wait, 3)
                await socket.send(second_processed)
                assert await asyncio.wait_for(asyncio.wrap_future(jobs.submit(pulse())), 2) == 'background loop responded'
                async with httpx.AsyncClient(trust_env=False) as browser:
                    status = await browser.get(f'http://127.0.0.1:{live_web}/status', timeout=2)
                assert status.status_code == 200
                assert [b'{"type":"playing","title":"first"}'] == processed
                assert opened.empty()

                release.set()
                async with asyncio.timeout(3):
                    while second_processed not in processed:
                        await asyncio.sleep(0.01)
                await socket.close()
                replacement = await asyncio.wait_for(opened.get(), 3)
            finally:
                release.set()
                await asyncio.to_thread(jobs.close)

            assert replacement.close_code is not None
            assert not plexpy.WS_CONNECTED
            assert processed == [b'{"type":"playing","title":"first"}', second_processed]

    asyncio.run(exercise())


def test_socket_idle_timeout_counts_plex_control_frames(app_config, app_db, monkeypatch):
    monkeypatch.setattr(plexpy, 'WS_CONNECTED', False)
    monkeypatch.setattr(plexpy, 'PLEX_SERVER_UP', None)
    app_config.PMS_IP = '127.0.0.1'
    app_config.PMS_TIMEOUT = 1

    async def exercise():
        opened = asyncio.Queue()

        async def plex(socket):
            opened.put_nowait(socket)
            await socket.wait_closed()

        async with serve(plex, '127.0.0.1', 0, ping_interval=None) as listener:
            app_config.PMS_PORT = listener.sockets[0].getsockname()[1]
            jobs = BackgroundJobs()
            monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
            monkeypatch.setattr(plexpy, 'SCHED', jobs.scheduler)

            async def start():
                web_socket.start(jobs)

            try:
                await asyncio.wrap_future(jobs.submit(start()))
                socket = await asyncio.wait_for(opened.get(), 3)
                # Stay open for longer than PMS_TIMEOUT without application data.
                for _ in range(6):
                    await asyncio.sleep(0.2)
                    await asyncio.wait_for(await socket.ping(), 1)
                await asyncio.wait_for(socket.wait_closed(), 3)
                assert opened.empty()
            finally:
                await asyncio.to_thread(jobs.close)

    asyncio.run(exercise())


def test_websocket_probe_does_not_forward_plex_token_to_another_origin(app_config):
    app_config.PMS_TOKEN = 'fixture-token'

    async def exercise():
        received = []

        async def plex(socket):
            await socket.wait_closed()

        def unexpected_request(socket, request):
            received.append(request)

        async with serve(plex, '127.0.0.1', 0, process_request=unexpected_request) as destination:
            location = f'ws://127.0.0.1:{destination.sockets[0].getsockname()[1]}{web_socket._SOCKET_PATH}'

            def redirect(socket, request):
                assert request.headers['X-Plex-Token'] == 'fixture-token'
                response = socket.respond(HTTPStatus.FOUND, 'Redirecting')
                response.headers['Location'] = location
                return response

            async with serve(plex, '127.0.0.1', 0, process_request=redirect) as source:
                url = f'http://127.0.0.1:{source.sockets[0].getsockname()[1]}'
                assert not await web_socket.test_connection(url, use_ssl=False)

        assert not received

    asyncio.run(exercise())


def test_pending_plex_websocket_probe_leaves_liveness_responsive(live_web, app_config, monkeypatch):
    app_config.PMS_TOKEN = 'fixture-token'

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold_handshake(socket, request):
            assert request.headers['X-Plex-Token'] == 'fixture-token'
            entered.set()
            await release.wait()

        async def plex(socket):
            await socket.wait_closed()

        async with serve(plex, '127.0.0.1', 0, process_request=hold_handshake,
                         ping_interval=None) as listener:
            port = listener.sockets[0].getsockname()[1]
            plex_url = f'http://127.0.0.1:{port}'

            async def get_server_resources(*args, **kwargs):
                return {'pms_url': plex_url}

            monkeypatch.setattr(plextv, 'get_server_resources_async', get_server_resources)
            params = {'identifier': 'server', 'get_url': '1', 'test_websocket': '1'}
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{live_web}', trust_env=False) as browser:
                probe = asyncio.create_task(browser.get('/get_server_id', params=params))
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    assert not probe.done()
                    assert (await browser.get('/status', timeout=2)).status_code == 200
                finally:
                    release.set()
                    reply = await probe

            assert reply.json() == {'identifier': 'server', 'url': plex_url, 'ws': True}

    asyncio.run(exercise())
