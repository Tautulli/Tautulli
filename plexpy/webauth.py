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



from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from urllib.parse import quote, unquote

from plexpy import webstate
from hashing_passwords import check_hash
import jwt

import plexpy
from plexpy import logger
from plexpy.database import MonitorDatabase
from plexpy.helpers import hash_pms_uuid, timestamp
from plexpy.users import Users, refresh_users_async
from plexpy.plextv import PlexTV


JWT_ALGORITHM = 'HS256'
JWT_COOKIE_NAME = 'tautulli_token_'


async def plex_user_login(token=None, headers=None):
    if not token:
        return None

    client = webstate.request.interactive_plex_client
    run_database = webstate.request.database_work.run
    plex_tv = PlexTV(token=token, headers=headers)
    plex_user = await plex_tv.get_plex_account_details(client)
    if not plex_user or not plex_user['user_id']:
        logger.warn("Tautulli WebAuth :: Unable to retrieve Plex.tv user token for Plex OAuth.")
        return None

    user_id = plex_user['user_id']
    user_details = await Users().get_details_async(client, run_database, user_id=user_id)
    if user_id != str(user_details['user_id']):
        logger.warn("Tautulli WebAuth :: Plex user '%s' is not a Tautulli user.", plex_user['username'])
        return None
    if plexpy.CONFIG.HTTP_PLEX_ADMIN and user_details['is_admin']:
        return user_details, 'admin'
    if not user_details['allow_guest'] or user_details['deleted_user'] or user_details['is_archived']:
        logger.warn("Tautulli WebAuth :: Guest access is not allowed for user '%s'.", user_details['username'])
        return None
    if not plexpy.CONFIG.ALLOW_GUEST_ACCESS:
        logger.warn("Tautulli WebAuth :: Guest access is disabled. User '%s' cannot log in.", user_details['username'])
        return None

    server_token = await plex_tv.get_server_token(client)
    if not server_token:
        logger.warn("Tautulli WebAuth :: Unable to retrieve Plex.tv server token for user '%s'.",
                    user_details['username'])
        return None

    try:
        logger.debug("Tautulli WebAuth :: Registering token for user '%s' in the database.", user_details['username'])
        if await run_database(_register_server_token, user_id, server_token):
            # Refresh the user's shared permissions before issuing a session.
            await refresh_users_async(client, run_database)
            return user_details, 'guest'
        logger.warn("Tautulli WebAuth :: Unable to register user '%s' in database.", user_details['username'])
    except Exception:
        logger.exception("Tautulli WebAuth :: Unable to register user '%s' in database.", user_details['username'])


def _register_server_token(user_id, server_token):
    return bool(MonitorDatabase().action("UPDATE users SET server_token = ? WHERE user_id = ?",
                                         [server_token, user_id]))


def tautulli_login_disabled():
    """Return True when Allow Tautulli Login is off, Allow Plex Admin is on and the setup wizard is done."""
    return bool(not plexpy.CONFIG.ALLOW_TAUTULLI_LOGIN
                and plexpy.CONFIG.HTTP_PLEX_ADMIN
                and plexpy.CONFIG.FIRST_RUN_COMPLETE)


async def check_credentials(username=None, password=None, token=None, admin_login='0', headers=None):
    """Verifies credentials for username and password.
    Returns True and the user group on success or False and no user group"""

    if username and password and not tautulli_login_disabled():
        if plexpy.CONFIG.HTTP_PASSWORD:
            user_details = {'user_id': None, 'username': username}
            if username == plexpy.CONFIG.HTTP_USERNAME and await webstate.run_blocking(
                    check_hash, password, plexpy.CONFIG.HTTP_PASSWORD):
                return True, user_details, 'admin'

    if plexpy.CONFIG.HTTP_PLEX_ADMIN or (not admin_login == '1' and plexpy.CONFIG.ALLOW_GUEST_ACCESS):
        plex_login = await plex_user_login(token=token, headers=headers)
        if plex_login is not None:
            return True, plex_login[0], plex_login[1]

    return False, None, None


def jwt_cookie_name():
    return f"{JWT_COOKIE_NAME}{hash_pms_uuid()}"


def get_jwt_token():
    jwt_cookie = jwt_cookie_name()
    jwt_token = webstate.request.cookie.get(jwt_cookie)

    if jwt_token:
        return jwt_token.value


def check_jwt_token():
    jwt_token = get_jwt_token()

    if jwt_token:
        try:
            payload = jwt.decode(
                jwt_token, plexpy.CONFIG.JWT_SECRET, leeway=timedelta(seconds=10), algorithms=[JWT_ALGORITHM]
            )
        except (jwt.DecodeError, jwt.ExpiredSignatureError):
            return None

        if not Users().get_user_login(jwt_token=jwt_token):
            return None

        return payload


def check_auth(*args, **kwargs):
    """Require a logged-in user that satisfies the current route conditions."""
    conditions = webstate.request.auth_require
    if conditions is not None:
        payload = check_jwt_token()

        if payload:
            webstate.request.login = payload

            for condition in conditions:
                # A condition is just a callable that returns true or false
                if not condition():
                    raise webstate.HTTPRedirect(plexpy.HTTP_ROOT)

        else:
            if webstate.request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                raise webstate.HTTPError(401)
            
            redirect_uri = webstate.request.path_info
            if redirect_uri:
                redirect_uri = '?redirect_uri=' + quote(redirect_uri)

            raise webstate.HTTPRedirect(plexpy.HTTP_ROOT + "auth/logout" + redirect_uri)


def requireAuth(*conditions):
    """Attach required login conditions to a web handler."""
    def decorate(handler):
        handler.auth_require = conditions
        return handler
    return decorate


def member_of(user_group):
    return lambda: webstate.request.login and webstate.request.login['user_group'] == user_group


def name_is(user_name):
    return lambda: webstate.request.login and webstate.request.login['user'] == user_name


# These might be handy

def any_of(*conditions):
    """Returns True if any of the conditions match"""
    def check():
        for c in conditions:
            if c():
                return True
        return False
    return check


# By default all conditions are required, but this might still be
# needed if you want to use it inside of an any_of(...) condition
def all_of(*conditions):
    """Returns True if all of the conditions match"""
    def check():
        for c in conditions:
            if not c():
                return False
        return True
    return check


def check_rate_limit(ip_address):
    monitor_db = MonitorDatabase()
    result = monitor_db.select("SELECT timestamp, success FROM user_login "
                               "WHERE ip_address = ? "
                               "AND timestamp >= ( "
                               "SELECT CASE WHEN MAX(timestamp) IS NULL THEN 0 ELSE MAX(timestamp) END "
                               "FROM user_login WHERE ip_address = ? AND success = 1) "
                               "ORDER BY timestamp DESC",
                               [ip_address, ip_address])

    try:
        last_timestamp = result[0]['timestamp']
    except IndexError:
        last_timestamp = 0

    try:
        last_success = max(login['timestamp'] for login in result if login['success'])
    except ValueError:
        last_success = 0

    max_timestamp = max(last_success, last_timestamp - plexpy.CONFIG.HTTP_RATE_LIMIT_ATTEMPTS_INTERVAL)
    attempts = [login for login in result if login['timestamp'] >= max_timestamp and not login['success']]

    if len(attempts) >= plexpy.CONFIG.HTTP_RATE_LIMIT_ATTEMPTS:
        return max(last_timestamp - (timestamp() - plexpy.CONFIG.HTTP_RATE_LIMIT_LOCKOUT_TIME), 0)


def check_csrf_token():
    if webstate.request.path_info.startswith('/api'):
        return

    if (
        webstate.request.path_info.startswith('/auth/signin')
        and (apikey := webstate.request.headers.get('X-Api-Key'))
        and compare_digest(apikey, plexpy.CONFIG.API_KEY)
    ):
        return

    if webstate.request.method not in ('POST', 'PUT', 'DELETE'):
        return

    session_token = webstate.request.session.get_token()
    header_token = webstate.request.headers.get('X-CSRF-Token')
    if not session_token or not header_token or not compare_digest(session_token, header_token):
        logger.error("Tautulli WebAuth :: CSRF token validation failed for %s", webstate.request.path_info)
        raise webstate.HTTPError(403)


# Controller to provide login and logout actions

class AuthController(object):

    def check_auth_enabled(self):
        if not plexpy.CONFIG.HTTP_BASIC_AUTH and plexpy.CONFIG.HTTP_PASSWORD:
            return
        raise webstate.HTTPRedirect(plexpy.HTTP_ROOT)

    def on_login(self, username=None, user_id=None, user_group=None, success=False, oauth=False,
                 expiry=None, jwt_token=None):
        """Called on successful login"""

        # Save login to the database
        ip_address = webstate.request.remote.ip
        host = webstate.request.base
        user_agent = webstate.request.headers.get('User-Agent')

        Users().set_user_login(user_id=user_id,
                               user=username,
                               user_group=user_group,
                               ip_address=ip_address,
                               host=host,
                               user_agent=user_agent,
                               success=success,
                               expiry=expiry,
                               jwt_token=jwt_token)

        if success:
            use_oauth = 'Plex OAuth' if oauth else 'form'
            logger.info("Tautulli WebAuth :: %s user '%s' logged into Tautulli using %s login."
                        % (user_group.capitalize(), username, use_oauth))

    def on_logout(self, username, user_group, jwt_token=None):
        """Called on logout"""
        jwt_token = get_jwt_token()
        if jwt_token:
            Users().clear_user_login_token(jwt_token=jwt_token)

        logger.info("Tautulli WebAuth :: %s user '%s' logged out of Tautulli." % (user_group.capitalize(), username))

    def get_loginform(self, redirect_uri=''):
        from plexpy.webserve import serve_template
        webstate.request.session.rotate_token()
        return serve_template(template_name="login.html", title="Login", redirect_uri=unquote(redirect_uri))

    @webstate.expose
    def index(self, *args, **kwargs):
        raise webstate.HTTPRedirect(plexpy.HTTP_ROOT + "auth/login")

    @webstate.expose
    def login(self, redirect_uri='', *args, **kwargs):
        self.check_auth_enabled()

        return self.get_loginform(redirect_uri=redirect_uri)

    @webstate.expose
    async def logout(self, redirect_uri='', *args, **kwargs):
        self.check_auth_enabled()

        run_database = webstate.request.database_work.run
        payload = await run_database(check_jwt_token)
        if payload:
            await run_database(self.on_logout, username=payload['user'], user_group=payload['user_group'])

        jwt_cookie = jwt_cookie_name()
        webstate.response.cookie[jwt_cookie] = ''
        webstate.response.cookie[jwt_cookie]['max-age'] = 0
        webstate.response.cookie[jwt_cookie]['path'] = plexpy.HTTP_ROOT.rstrip('/') or '/'

        if plexpy.HTTP_ROOT != '/':
            # Also expire the JWT on the root path
            webstate.response.headers['Set-Cookie'] = jwt_cookie + '=""; max-age=0; path=/'

        webstate.request.login = None
        webstate.request.session.expire()

        if redirect_uri:
            redirect_uri = '?redirect_uri=' + redirect_uri

        raise webstate.HTTPRedirect(plexpy.HTTP_ROOT + "auth/login" + redirect_uri)

    @webstate.expose
    @webstate.post_only
    @webstate.json_out
    async def signin(self, username=None, password=None, token=None, remember_me='0', admin_login='0', *args, **kwargs):
        ip_address = webstate.request.remote.ip
        run_database = webstate.request.database_work.run
        rate_limit = await run_database(check_rate_limit, ip_address)

        if rate_limit:
            logger.debug("Tautulli WebAuth :: Too many incorrect login attempts from '%s'." % ip_address,
                         extra={'keep_ip': bool(plexpy.CONFIG.LOG_LOGIN_IP)})
            error_message = {'status': 'error', 'message': 'Too many login attempts.'}
            webstate.response.status = 429
            webstate.response.headers['Retry-After'] = str(rate_limit)
            return error_message

        error_message = {'status': 'error', 'message': 'Invalid credentials.'}

        valid_login, user_details, user_group = await check_credentials(
            username=username, password=password, token=token, admin_login=admin_login, headers=kwargs)

        if valid_login:
            time_delta = timedelta(days=30) if remember_me == '1' else timedelta(minutes=60)
            expiry = datetime.now(tz=timezone.utc) + time_delta

            payload = {
                'user_id': user_details['user_id'],
                'user': user_details['username'],
                'user_group': user_group,
                'exp': expiry
            }

            jwt_token = jwt.encode(payload, plexpy.CONFIG.JWT_SECRET, algorithm=JWT_ALGORITHM)

            await run_database(self.on_login, username=user_details['username'],
                               user_id=user_details['user_id'], user_group=user_group,
                               success=True, oauth=bool(token), expiry=expiry, jwt_token=jwt_token)

            jwt_cookie = jwt_cookie_name()
            webstate.response.cookie[jwt_cookie] = jwt_token
            webstate.response.cookie[jwt_cookie]['max-age'] = int(time_delta.total_seconds())
            webstate.response.cookie[jwt_cookie]['path'] = plexpy.HTTP_ROOT.rstrip('/') or '/'
            webstate.response.cookie[jwt_cookie]['httponly'] = True
            webstate.response.cookie[jwt_cookie]['samesite'] = 'lax'

            webstate.request.session.rotate_token()
            webstate.request.login = payload
            webstate.response.status = 200
            return {'status': 'success', 'token': jwt_token, 'uuid': hash_pms_uuid()}

        elif token:
            await run_database(self.on_login, username='Plex OAuth', oauth=True)
            logger.warn("Tautulli WebAuth :: Invalid Plex OAuth login attempt from IP '%s'." % ip_address,
                        extra={'keep_ip': bool(plexpy.CONFIG.LOG_LOGIN_IP)})
            webstate.response.status = 401
            return error_message

        else:
            username = username or ''
            await run_database(self.on_login, username=username)
            login_type = 'admin' if admin_login == '1' else 'user'
            logger.warn("Tautulli WebAuth :: Invalid %s login attempt from %r at IP '%s'." % (login_type, username, ip_address),
                        extra={'keep_ip': bool(plexpy.CONFIG.LOG_LOGIN_IP)})
            webstate.response.status = 401
            return error_message

    @webstate.expose
    @requireAuth()
    def redirect(self, redirect_uri='', *args, **kwargs):
        root = plexpy.HTTP_ROOT.rstrip('/')
        if redirect_uri.startswith(root):
            redirect_uri = redirect_uri[len(root):]
        redirect_uri = redirect_uri.replace('\\', '/')
        raise webstate.HTTPRedirect(plexpy.HTTP_ROOT + redirect_uri.strip('/ \t\r\n'))
