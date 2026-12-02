import asyncio
import base64
import json
import os
import sqlite3

import pytest

from plexpy import webstate
import plexpy
from plexpy import api2, mobile_app, notifiers, webserve
from plexpy.background import BackgroundJobs
from tests.test_async_webhooks import no_network, read_request
from tests.web_helpers import asgi_client, make_app, run_web


def device(push_token):
    return {'device_id': 'dev', 'device_name': 'Phone', 'friendly_name': '', 'device_token': 'apikey',
            'platform': 'android', 'push_token': push_token, 'official': 1}


def add_device(db, device_id, push_token, official=1):
    db.action("INSERT INTO mobile_devices (device_id, device_token, device_name, platform, "
              "push_token, official) VALUES (?, ?, ?, 'android', ?, ?)",
              args=[device_id, device_id, device_id, push_token, official])


def official(db, device_id):
    return db.select_single("SELECT official FROM mobile_devices WHERE device_id = ?", args=[device_id])['official']


@pytest.fixture
def relay(monkeypatch):
    sent = []

    async def send(self, client, run_database, d, data):
        sent.append(data)
        return True

    monkeypatch.setattr(notifiers.TAUTULLIREMOTEAPP, '_send_via_relay', send)
    return sent


def notify(push_token, monkeypatch, body='B'):
    monkeypatch.setattr(mobile_app, 'get_mobile_devices', lambda device_id=None: [device(push_token)])
    agent = notifiers.TAUTULLIREMOTEAPP(config={'device_id': 'dev'})
    async def deliver():
        return await agent.agent_notify(
            None, webstate.request.database_work.run, subject='S', body=body, parameters={},
        )

    return run_web(deliver())


@pytest.mark.parametrize('push_token', [None, ''])
def test_a_device_without_a_push_token_gets_nothing(relay, monkeypatch, push_token):
    assert notify(push_token, monkeypatch) is False
    assert relay == []


def test_a_long_notification_is_trimmed_and_sent_through_the_relay(app_config, relay, monkeypatch):
    assert notify('fcm-token', monkeypatch, body='x' * 5000) is True

    assert len(relay) == 1
    assert len(json.dumps(relay[0])) <= notifiers.TAUTULLIREMOTEAPP.MAX_DATA_BYTES


def test_get_devices_lists_only_official_relay_devices(app_db):
    add_device(app_db, 'onesignal', None)
    add_device(app_db, 'empty', '')
    add_device(app_db, 'disabled', mobile_app._PUSH_DISABLED)
    add_device(app_db, 'unofficial', 'fcm-token-2', official=0)
    add_device(app_db, 'relay', 'fcm-token')

    assert [d['device_id'] for d in notifiers.TAUTULLIREMOTEAPP().get_devices()] == ['relay']


@pytest.mark.parametrize('push_token, expected', [(None, False), ('', False),
                                                  (mobile_app._PUSH_DISABLED, False), ('fcm-token', True)])
def test_validates_remotely(push_token, expected):
    assert mobile_app.validates_remotely(device(push_token)) is expected


def test_registration_without_a_push_token_clears_official(app_db):
    add_device(app_db, 'dev', 'former-token')
    assert mobile_app.add_mobile_device(device_id='dev', device_name='Phone', device_token='apikey')
    assert official(app_db, 'dev') == 0


def test_registration_replaces_token_status_and_ignores_delayed_delivery(app_db):
    add_device(app_db, 'dev', 'former-token', official=1)
    former_device = mobile_app.get_mobile_devices(device_id='dev')[0]
    assert mobile_app.add_mobile_device(device_id='dev', device_name='Phone', device_token='apikey',
                                        push_token='replacement-token')
    mobile_app.set_official_from_delivery(former_device, 1)
    mobile_app._save_validation('dev', 'former-token', 1)
    assert mobile_app.get_mobile_devices(device_id='dev')[0]['push_token'] == 'replacement-token'
    assert official(app_db, 'dev') == -1


@pytest.mark.parametrize('kwargs', [{'push_token': 'fcm-token', 'onesignal_id': 'os-id'}, {'onesignal_id': 'os-id'}])
def test_register_device_accepts_old_and_new_apps(app_config, monkeypatch, kwargs):
    calls = []
    monkeypatch.setattr(mobile_app, 'add_mobile_device', lambda **kw: calls.append(kw) or True)
    monkeypatch.setattr(api2.plextv, 'get_server_resources', lambda return_info: {})
    monkeypatch.setattr(plexpy, 'get_tautulli_info', dict)
    api = api2.API2()
    api._api_apikey = 'apikey'

    run_web(api.register_device(device_id='dev', device_name='Phone', **kwargs))

    assert api._api_result_type == 'success'
    assert calls[0]['push_token'] == kwargs.get('push_token')
    assert 'onesignal_id' not in calls[0]


@pytest.mark.parametrize('push_token, title', [(None, 'Not Registered for Notifications'),
                                               ('fcm-token', None)])
def test_device_table_flags_a_device_without_a_push_token(app_db, app_config, monkeypatch, push_token, title):
    add_device(app_db, 'dev', push_token)
    monkeypatch.setattr(webserve, 'TEMPLATE_LOOKUP', None)
    monkeypatch.setattr(plexpy, 'PROG_DIR', os.getcwd())
    app_config.INTERFACE = 'default'
    monkeypatch.setattr(webserve, 'get_session_info', dict)
    monkeypatch.setattr(webserve, 'get_session_csrf_token', lambda: '')
    monkeypatch.setattr(webserve.helpers, 'pms_name', lambda: '')

    page = webserve.serve_template('mobile_devices_table.html', devices_list=mobile_app.get_mobile_devices())

    assert ('Not Registered for Notifications' in page) is bool(title)
    assert ('fa-android' in page) is not bool(title)


def test_upgrade_drops_the_onesignal_column_and_keeps_the_devices(app_db):
    app_db.action("ALTER TABLE mobile_devices ADD COLUMN onesignal_id TEXT")
    app_db.action("INSERT INTO mobile_devices (device_id, device_token, device_name, platform, version, friendly_name, "
                  "onesignal_id, push_token, last_seen, official) "
                  "VALUES ('dev', 'apikey', 'Phone', 'ios', '3.0', 'Mine', 'os-id', 'fcm-token', 123, 1)")

    plexpy.dbcheck()

    assert app_db.select("SELECT * FROM mobile_devices") == [
        {'id': 1, 'device_id': 'dev', 'device_token': 'apikey', 'device_name': 'Phone', 'platform': 'ios',
         'version': '3.0', 'friendly_name': 'Mine', 'push_token': 'fcm-token', 'last_seen': 123, 'official': 1}]


def test_upgrade_recovers_from_a_leftover_temp_table(app_db):
    app_db.action("ALTER TABLE mobile_devices ADD COLUMN onesignal_id TEXT")
    app_db.action("CREATE TABLE mobile_devices_temp (id INTEGER)")
    add_device(app_db, 'dev', 'fcm-token')

    plexpy.dbcheck()

    tables = {r['name'] for r in app_db.select("SELECT name FROM sqlite_master WHERE name LIKE 'mobile_devices%'")}
    assert tables == {'mobile_devices'}
    assert [d['device_id'] for d in mobile_app.get_mobile_devices()] == ['dev']
    assert 'onesignal_id' not in mobile_app.get_mobile_devices()[0]


def test_stalled_registration_keeps_interactive_relay_and_status_available(app_db, app_config, monkeypatch):
    app_config.API_ENABLED = 1
    app_config.API_KEY = 'a' * 32
    app_config.PMS_UUID = 'fixture-server'
    registrations = {'first': 'temporary-first', 'second': 'temporary-second'}
    monkeypatch.setattr(mobile_app, 'TEMP_DEVICE_TOKENS', dict.fromkeys(registrations.values(), True))

    def reject_sync_http(*_args, **_kwargs):
        raise AssertionError("Remote App HTTPS must use native async admission")

    monkeypatch.setattr(notifiers.requests.Session, 'request', reject_sync_http)
    app = make_app(app_config, monkeypatch)

    async def scenario():
        validations = asyncio.Queue()
        deliveries = asyncio.Queue()
        release_validation = asyncio.Event()
        redirected = asyncio.Event()

        async def relay(reader, writer):
            try:
                method, path, _, body = await read_request(reader)
                assert method == 'POST'
                payload = json.loads(body)
                if path == '/v1/validate':
                    validations.put_nowait(payload)
                    await release_validation.wait()
                    response = b'200 OK' if payload['token'] == 'first-push' else b'410 Gone'
                elif path == '/v1/notify':
                    deliveries.put_nowait(payload)
                    response = b'200 OK'
                else:
                    redirected.set()
                    response = b'400 Bad Request'

                writer.write(b'HTTP/1.1 ' + response + b'\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(relay, '127.0.0.1', 0)
        app_config.REMOTE_APP_PUSH_URL = f'http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}'
        notifier_id = notifiers.add_notifier_config(notifiers.AGENT_IDS['remoteapp'])
        add_device(app_db, 'already-registered', 'notify-push', official=-1)
        assert notifiers.set_notifier_config(notifier_id, remoteapp_device_id='already-registered')
        jobs = BackgroundJobs()
        monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
        headers = {'X-Api-Key': app_config.API_KEY}

        try:
            async with upstream, asgi_client(app) as browser:
                for name, temporary_key in registrations.items():
                    registration = await browser.get('/api/v2', headers={'X-Api-Key': temporary_key}, params={
                        'cmd': 'register_device', 'device_id': name, 'device_name': name,
                        'push_token': f'{name}-push', 'platform': 'android', 'app': 1,
                    }, timeout=2)
                    assert registration.json()['response']['result'] == 'success'
                async with asyncio.timeout(3):
                    entered = {(await validations.get())['token'] for _ in range(2)}
                assert entered == {'first-push', 'second-push'}
                assert official(app_db, 'first') == -1

                async with asyncio.timeout(3):
                    notice, status = await asyncio.gather(
                        browser.get('/api/v2', headers=headers, params={
                            'cmd': 'notify', 'notifier_id': notifier_id,
                            'subject': 'New item', 'body': 'Try this!',
                        }),
                        browser.get('/status'),
                    )
                payload = deliveries.get_nowait()
                assert payload['token'] == 'notify-push'
                assert payload['platform'] == 'android'
                envelope = payload['data']
                assert envelope['server_id'] == 'fixture-server'
                if notifiers._CRYPTOGRAPHY:
                    from cryptography.hazmat.primitives import hashes
                    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

                    assert envelope['version'] == 2 and envelope['encrypted'] is True
                    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=base64.b64decode(envelope['salt']),
                                     iterations=600_000).derive(b'already-registered')
                    plaintext = json.loads(AESGCM(key).decrypt(
                        base64.b64decode(envelope['nonce']), base64.b64decode(envelope['cipher_text']), None,
                    ))
                else:
                    assert envelope['encrypted'] is False
                    plaintext = envelope['plain_text']
                assert plaintext['subject'] == 'New item'
                assert plaintext['body'] == 'Try this!'
                assert status.json() == {'result': 'success', 'message': 'Ok'}
                assert notice.json()['response']['result'] == 'success'
                notification_id = notice.json()['response']['data']['notification_id']
                with sqlite3.connect(plexpy.DB_FILE) as db:
                    assert db.execute('SELECT success FROM notify_log WHERE id = ?', (notification_id,)).fetchone() == (1,)
                    assert db.execute(
                        'SELECT official FROM mobile_devices WHERE device_id = ?', ('already-registered',)
                    ).fetchone() == (1,)

                release_validation.set()
                async with asyncio.timeout(3):
                    while (official(app_db, 'first'), official(app_db, 'second')) != (1, 0):
                        await asyncio.sleep(.01)
                assert not redirected.is_set()
        finally:
            release_validation.set()
            await asyncio.to_thread(jobs.close)

    asyncio.run(scenario())


def test_startup_revalidation_does_not_forward_a_token_through_redirect(app_db, app_config, monkeypatch):
    add_device(app_db, 'pending', 'private-token', official=-1)
    add_device(app_db, 'healthy', 'valid-token', official=1)
    add_device(app_db, 'disabled', mobile_app._PUSH_DISABLED, official=2)
    monkeypatch.setattr(mobile_app, '_REVALIDATE_INTERVAL', 0)

    async def scenario():
        calls = []

        async def relay(reader, writer):
            try:
                method, path, _, body = await read_request(reader)
                calls.append((method, path, json.loads(body)))
                writer.write(b'HTTP/1.1 307 Temporary Redirect\r\nLocation: /elsewhere\r\n'
                             b'Content-Length: 0\r\nConnection: close\r\n\r\n')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(relay, '127.0.0.1', 0)
        app_config.REMOTE_APP_PUSH_URL = f'http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}'
        jobs = BackgroundJobs()
        try:
            async with upstream, asyncio.timeout(3):
                await jobs.submit(mobile_app.revalidate_devices(jobs)).wait()
        finally:
            await asyncio.to_thread(jobs.close)
        assert calls == [('POST', '/v1/validate', {'token': 'private-token'})]
        assert official(app_db, 'pending') == -1
        assert official(app_db, 'healthy') == 1

    asyncio.run(scenario())
