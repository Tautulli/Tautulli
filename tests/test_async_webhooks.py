"""Webhook delivery reaches its upstream without occupying web request workers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
import json
import re
import socket
import sqlite3
from threading import Event

import httpx
import pytest
from anyio import CapacityLimiter, to_thread

import plexpy
from plexpy import notification_handler, notifiers, pmsconnect
from plexpy.background import BackgroundJobs
from tests.web_helpers import asgi_client, make_app


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    connect = socket.socket.connect

    def connect_local(sock, address):
        if sock.family == socket.AF_INET and ip_address(address[0]).is_loopback:
            return connect(sock, address)
        raise RuntimeError("Only loopback connections are allowed")

    monkeypatch.setattr(socket.socket, "connect", connect_local)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


async def read_request(reader):
    head = (await reader.readuntil(b"\r\n\r\n")).decode('latin-1')
    request, *fields, _, _ = head.split("\r\n")
    method, target, _ = request.split()
    headers = httpx.Headers([tuple(field.split(": ", 1)) for field in fields])
    content = await reader.readexactly(int(headers.get("Content-Length", 0)))
    return method, target, headers, content


def test_saturated_notification_queue_rejects_new_work_without_blocking(caplog):
    queue = notification_handler.NotificationQueue(maxsize=1)
    accepted = {'notify_action': 'on_play'}
    derived = {'notification': True, 'notify_action': 'on_stop'}
    assert queue.put(accepted)

    def derive_notifications():
        return [queue.put(derived) for _ in range(10)]

    with ThreadPoolExecutor(max_workers=1) as consumer:
        try:
            assert consumer.submit(derive_notifications).result(timeout=2) == [False] * 10
        finally:
            assert queue.get_nowait() == accepted

    assert queue.empty()
    assert caplog.text.count('Dropping excess notifications.') == 1
    assert queue.put(derived)
    assert queue.get_nowait() == derived


def test_manual_notification_overload_is_reported_without_displacing_accepted_work(
        app_config, monkeypatch):
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    queue = notification_handler.NotificationQueue(maxsize=1)
    monkeypatch.setattr(plexpy, 'NOTIFY_QUEUE', queue)
    monkeypatch.setattr(notifiers, 'get_notifier_config', lambda **_: {'agent_label': 'Webhook'})
    monkeypatch.setattr(pmsconnect.PmsConnect, 'get_metadata_details',
                        lambda *_, **__: {'media_type': 'movie'})
    app = make_app(app_config, monkeypatch)

    async def scenario():
        async with asgi_client(app) as browser:
            welcome = await browser.get('/welcome')
            csrf = re.search(r'<meta name="csrf-token" content="([^"]+)">', welcome.text)[1]
            headers = {'X-CSRF-Token': csrf}
            data = {'notifier_id': '1', 'notify_action': 'test'}
            accepted = {'notify_action': 'on_play'}
            queue.put(accepted)

            result = await browser.post('/send_notification', headers=headers, data=data)
            assert result.status_code == 200
            assert result.json() == {'result': 'error', 'message': 'Notification queue is full.'}
            api = await browser.get('/api/v2', headers={'X-Api-Key': app_config.API_KEY},
                                    params={'cmd': 'notify_recently_added', 'rating_key': '1'})
            assert api.status_code == 400
            assert api.json()['response']['message'] == 'Notification queue is full.'
            assert queue.get_nowait() == accepted
            assert (await browser.get('/status')).json()['result'] == 'success'

            result = await browser.post('/send_notification', headers=headers, data=data)
            assert result.json() == {'result': 'success', 'message': 'Notification queued.'}
            assert queue.get_nowait()['notify_action'] == 'test'

    asyncio.run(scenario())


@pytest.mark.parametrize('background_agent, interactive_agent', [('webhook', 'webhook'), ('slack', 'gotify')])
def test_stalled_background_delivery_leaves_api_and_status_available(
        app_db, app_config, monkeypatch, background_agent, interactive_agent):
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    queue = notification_handler.NotificationQueue()
    monkeypatch.setattr(plexpy, "NOTIFY_QUEUE", queue)
    app = make_app(app_config, monkeypatch)

    async def scenario():
        release_background = asyncio.Event()
        release_interactive = asyncio.Event()
        background = asyncio.Queue()
        interactive = asyncio.Queue()

        async def serve(reader, writer):
            try:
                method, target, headers, content = await read_request(reader)
                if target == '/background':
                    background.put_nowait(content)
                    await release_background.wait()
                else:
                    interactive.put_nowait((method, target, headers, content))
                    await release_interactive.wait()
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(serve, '127.0.0.1', 0)
        url = f'http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}'
        background_id = notifiers.add_notifier_config(notifiers.AGENT_IDS[background_agent])
        interactive_id = notifiers.add_notifier_config(notifiers.AGENT_IDS[interactive_agent])
        if background_agent == 'webhook':
            assert notifiers.set_notifier_config(background_id, webhook_hook=f'{url}/background')
            expected_background = {'origin': 'settings'}
        else:
            assert notifiers.set_notifier_config(background_id, slack_hook=f'{url}/background', slack_channel='#ops')
            expected_background = {'text': '{}\n{"origin":"settings"}', 'channel': '#ops'}

        params = {'cmd': 'notify', 'notifier_id': interactive_id, 'notify_action': 'on_stop'}
        if interactive_agent == 'webhook':
            assert notifiers.set_notifier_config(interactive_id, webhook_hook=f'{url}/api?existing=42',
                                                webhook_method='PATCH')
            params.update(headers='{"Content-Type":"application/x-www-form-urlencoded","X-Event":"api"}',
                          body='{"field":["one","two"]}')
        else:
            assert notifiers.set_notifier_config(interactive_id, gotify_host=url,
                                                gotify_app_token='test-key', gotify_priority=5)
            params.update(subject='Notify', body='Line one\nLine two', run_database='extra-api-parameter')

        async with upstream, asgi_client(app) as web:
            jobs = BackgroundJobs()
            try:
                # Fill an entire downstream budget before making the interactive
                # call. Sharing the interactive client would queue that call too.
                notification_handler.start_jobs(jobs, 25)
                welcome = await web.get('/welcome')
                csrf = re.search(r'<meta name="csrf-token" content="([^"]+)">', welcome.text)[1]
                queued = await web.post('/send_notification', headers={'X-CSRF-Token': csrf},
                                        data={'notifier_id': background_id, 'notify_action': 'test',
                                              'subject': '{}', 'body': '{"origin":"settings"}'})
                assert queued.json() == {'result': 'success', 'message': 'Notification queued.'}

                for sequence in range(24):
                    queue.put({'notification': True, 'notifier_id': background_id, 'notify_action': 'test',
                               'subject': '{}', 'body': json.dumps({'sequence': sequence})})

                async with asyncio.timeout(10):
                    received = [json.loads(await background.get()) for _ in range(25)]
                assert expected_background in received

                calls = [asyncio.create_task(web.get('/api/v2', headers={'X-Api-Key': app_config.API_KEY},
                                                     params=params)) for _ in range(25)]
                try:
                    async with asyncio.timeout(10):
                        received = [await interactive.get() for _ in calls]
                    for method, target, headers, body in received:
                        if interactive_agent == 'webhook':
                            assert (method, target, headers['X-Event'], body) == (
                                'PATCH', '/api?existing=42', 'api', b'field=one&field=two',
                            )
                        else:
                            assert (method, target, headers['X-Gotify-Key']) == ('POST', '/message', 'test-key')
                            assert json.loads(body) == {
                                'extras': {'client::display': {'contentType': 'text/markdown'}},
                                'message': 'Line one  \nLine two', 'priority': 5, 'title': 'Notify',
                            }
                    async with asyncio.timeout(3):
                        status, formats = await asyncio.gather(web.get('/status'), web.get('/get_date_formats'))
                finally:
                    release_interactive.set()
                    notifications = await asyncio.gather(*calls)

                assert status.json() == {'result': 'success', 'message': 'Ok'}
                assert 'date_format' in formats.json()
                ids = []
                for notification in notifications:
                    assert notification.status_code == 200
                    result = notification.json()['response']
                    assert result['result'] == 'success'
                    assert result['message'] == 'Notification sent.'
                    ids.append(result['data']['notification_id'])

                with sqlite3.connect(plexpy.DB_FILE) as db:
                    assert db.execute("SELECT id FROM notify_log WHERE notify_action = 'api' AND success = 1"
                                      " ORDER BY id").fetchall() == [(identifier,) for identifier in sorted(ids)]
                    assert db.execute('SELECT COUNT(*) FROM notify_log WHERE notifier_id = ? AND success = 1',
                                      (background_id,)).fetchone() == (0,)
                    release_background.set()
                    async with asyncio.timeout(10):
                        while db.execute('SELECT COUNT(*) FROM notify_log WHERE notifier_id = ? AND success = 1',
                                         (background_id,)).fetchone() != (25,):
                            await asyncio.sleep(0.01)
            finally:
                release_background.set()
                await asyncio.to_thread(jobs.close)

    asyncio.run(scenario())


def test_zapier_settings_hook_uses_native_http_delivery(app_db, app_config, monkeypatch):
    app = make_app(app_config, monkeypatch)

    async def scenario():
        seen = []

        async def serve(reader, writer):
            try:
                method, target, headers, content = await read_request(reader)
                seen.append((method, target, headers['Content-Type'], json.loads(content)))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(serve, '127.0.0.1', 0)
        url = f'http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}/zapier'
        async with upstream, asgi_client(app) as web:
            welcome = await web.get('/welcome')
            csrf = re.search(r'<meta name="csrf-token" content="([^"]+)">', welcome.text)[1]
            result = await web.post('/zapier_test_hook', headers={'X-CSRF-Token': csrf}, data={'zapier_hook': url})
        assert result.json() == {'result': 'success', 'msg': 'Test Zapier webhook sent.'}
        assert seen == [('POST', '/zapier', 'application/json', {
            'subject': 'Subject', 'body': 'Body', 'action': 'Action', 'poster_url': 'https://i.imgur.com',
            'provider_name': 'Provider Name', 'provider_link': 'http://www.imdb.com',
            'plex_url': 'https://app.plex.tv/desktop',
        })]

    asyncio.run(scenario())


def test_failed_webhook_persists_attempt_without_reporting_success(app_db, app_config, monkeypatch):
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    app = make_app(app_config, monkeypatch)

    async def scenario():
        async def serve(reader, writer):
            try:
                await read_request(reader)
                writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(serve, '127.0.0.1', 0)
        url = f'http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}/unavailable'
        notifier_id = notifiers.add_notifier_config(notifiers.AGENT_IDS['webhook'])
        assert notifiers.set_notifier_config(notifier_id, webhook_hook=url)
        async with upstream, asgi_client(app) as web:
            failure = await web.get('/api/v2', headers={'X-Api-Key': app_config.API_KEY},
                                    params={'cmd': 'notify', 'notifier_id': notifier_id, 'body': '{"test":true}'})

        assert failure.status_code == 400
        assert failure.json()['response']['message'] == 'Notification failed.'
        with sqlite3.connect(plexpy.DB_FILE) as db:
            assert db.execute('SELECT success FROM notify_log WHERE notifier_id = ?', (notifier_id,)).fetchall() == [(0,)]

    asyncio.run(scenario())



def test_script_notification_retains_legacy_worker_until_subprocess_finishes(app_config, tmp_path, monkeypatch):
    script = tmp_path / 'notification.py'
    script.write_text('pass')
    monkeypatch.setattr(notifiers.helpers, 'allow_mount', lambda path: True)
    running, release = Event(), Event()
    started = []

    def held_script(self, command, user_id):
        started.append(command[-1])
        running.set()
        assert release.wait(5), 'script was never released'

    monkeypatch.setattr(notifiers.SCRIPTS, 'run_script', held_script)
    config = {'agent_id': notifiers.AGENT_IDS['scripts'],
              'config': {'script_folder': str(tmp_path), 'script': str(script), 'timeout': 0}}

    async def scenario():
        slots = CapacityLimiter(1)

        async def run_legacy(operation):
            return await to_thread.run_sync(operation, limiter=slots)

        async def notify():
            return await notifiers.send_notification(None, None, run_legacy, '', '', 'on_play', 1, config)

        async with asyncio.TaskGroup() as requests:
            first = requests.create_task(notify())
            assert await asyncio.to_thread(running.wait, 2)
            second = requests.create_task(notify())
            try:
                async with asyncio.timeout(2):
                    while slots.statistics().tasks_waiting == 0 and not first.done():
                        await asyncio.sleep(0)
                assert not first.done()
                assert started == [str(script)]
            finally:
                release.set()
            assert await first is True
            assert await second is True
            assert started == [str(script), str(script)]

    asyncio.run(scenario())
