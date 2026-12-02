import asyncio

import httpx
import pytest

from tests.test_async_requests import upstream as upstream
from tests.web_helpers import asgi_client, make_app


@pytest.mark.parametrize('archived', [False, True])
def test_pending_plex_signin_preserves_guest_access_and_persisted_session(
        app_config, app_db, monkeypatch, upstream, archived):
    app_config.ALLOW_GUEST_ACCESS = 1
    app_config.HTTP_PLEX_ADMIN = 1
    app_config.HTTP_PASSWORD = 'local-password'
    app_config.JWT_SECRET = 'test-secret-for-signin-0123456789abcdef'
    app_config.PMS_IDENTIFIER = 'home-plex'
    app_config.PMS_TOKEN = 'owner-token'
    app_config.API_KEY = 'a' * 32
    app_db.action(
        'INSERT INTO users (user_id, username, allow_guest, is_archived, server_token) VALUES (?, ?, ?, ?, ?)',
        [2, 'guest', 1, int(archived), 'previous-token'],
    )
    app_db.action('INSERT INTO users (user_id, username, is_admin) VALUES (1, ?, 1)', ['owner'])
    app = make_app(app_config, monkeypatch)
    seen = []

    async def scenario():
        oauth_started = asyncio.Event()
        release_oauth = asyncio.Event()

        async def receive(request):
            assert request.url.host == 'plex.tv'
            token = request.headers['X-Plex-Token']
            seen.append((request.url.path, token))
            if token == 'admin-oauth-token':
                assert request.url.path == '/users/account'
                return httpx.Response(200, content=b'<user id="1" username="owner"/>')
            if token == 'guest-oauth-token':
                if request.url.path == '/users/account':
                    oauth_started.set()
                    await release_oauth.wait()
                    return httpx.Response(200, content=b'<user id="2" username="guest"/>')
                assert request.url.path == '/api/resources'
                return httpx.Response(200, content=b'<MediaContainer>'
                    b'<Device clientIdentifier="other-plex" provides="server" accessToken="other-token"/>'
                    b'<Device clientIdentifier="home-plex" provides="server" accessToken="new-server-token"/>'
                    b'</MediaContainer>')

            assert token == 'owner-token'
            if request.url.path == '/users/account':
                return httpx.Response(200, content=b'<user id="1" username="owner" authToken="owner-token"/>')
            if request.url.path == '/api/users':
                return httpx.Response(200, content=b'<MediaContainer><User id="2" username="guest"/></MediaContainer>')
            assert request.url.path == '/api/servers/home-plex/shared_servers'
            return httpx.Response(200, content=b'<MediaContainer>'
                b'<SharedServer userID="2" accessToken="new-server-token"><Section key="1" shared="1"/></SharedServer>'
                b'</MediaContainer>')

        upstream(receive)
        async with asgi_client(app) as browser:
            pending = asyncio.create_task(browser.post('/auth/signin',
                headers={'X-Api-Key': 'a' * 32}, data={'token': 'guest-oauth-token'}))
            try:
                await asyncio.wait_for(oauth_started.wait(), 3)
                status, admin = await asyncio.wait_for(asyncio.gather(
                    browser.get('/status'),
                    browser.post('/auth/signin', headers={'X-Api-Key': 'a' * 32}, data={'token': 'admin-oauth-token'}),
                ), 3)
                assert status.json() == {'result': 'success', 'message': 'Ok'}
                assert admin.status_code == 200
                assert not pending.done()
            finally:
                release_oauth.set()
            return await asyncio.wait_for(pending, 3), admin.json()["token"]

    response, admin_token = asyncio.run(scenario())
    assert app_db.select_single(
        'SELECT user_id, user_group, success FROM user_login WHERE jwt_token = ?', [admin_token]
    ) == {'user_id': 1, 'user_group': 'admin', 'success': 1}
    guest = app_db.select_single('SELECT server_token, shared_libraries FROM users WHERE user_id = 2')
    if archived:
        assert response.status_code == 401
        assert seen == [('/users/account', 'guest-oauth-token'), ('/users/account', 'admin-oauth-token')]
        assert guest['server_token'] == 'previous-token'
        assert app_db.select_single('SELECT success FROM user_login WHERE user = ?', ['Plex OAuth'])['success'] == 0
    else:
        assert response.status_code == 200
        session_token = response.json()['token']
        assert session_token in response.headers['Set-Cookie']
        assert guest == {'server_token': 'new-server-token', 'shared_libraries': '1'}
        assert app_db.select_single(
            'SELECT user_id, user_group, success FROM user_login WHERE jwt_token = ?', [session_token]
        ) == {'user_id': 2, 'user_group': 'guest', 'success': 1}
        assert ('/api/resources', 'guest-oauth-token') in seen
        assert ('/api/servers/home-plex/shared_servers', 'owner-token') in seen
