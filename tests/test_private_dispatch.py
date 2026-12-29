"""URL segments that name private attributes reach no handler.

webstart.initialize builds the CherryPy config and stops at the mount. The
tests send requests through a WSGI call, with no socket.
"""

import base64
import io
import json
import os
import sys

import cherrypy
import jwt
import pytest

import plexpy
from plexpy import webauth, webserve, webstart

PREFIXES = ["api", "image", "status", "newsletter"]


class Mounted(Exception):
    pass


def build(app_config, monkeypatch, basic=True, http_root="/"):
    mounted = {}

    def mount(root, script_name='', config=None):
        mounted.update(script_name=script_name.rstrip('/'), config=config)
        raise Mounted

    app_config.HTTP_PASSWORD = "secret"
    app_config.HTTP_BASIC_AUTH = int(basic)
    app_config.API_KEY = "0" * 32
    app_config.API_ENABLED = 1
    app_config.JWT_SECRET = "j" * 32
    monkeypatch.setattr(plexpy, "PROG_DIR", os.path.dirname(os.path.dirname(plexpy.__file__)))
    monkeypatch.setattr(plexpy, "HTTP_ROOT", plexpy.HTTP_ROOT)
    monkeypatch.setattr(plexpy, "AUTH_ENABLED", plexpy.AUTH_ENABLED)
    monkeypatch.setattr(cherrypy.tools, "auth", getattr(cherrypy.tools, "auth", None), raising=False)
    monkeypatch.setattr(cherrypy.tree, "mount", mount)
    monkeypatch.setattr(cherrypy.config, "update", lambda *args, **kwargs: None)

    with pytest.raises(Mounted):
        webstart.initialize({"enable_https": False, "https_cert": "", "https_cert_chain": "", "https_key": "",
                             "http_host": "127.0.0.1", "http_port": 0, "http_environment": "production",
                             "http_proxy": False, "http_root": http_root, "http_username": "admin",
                             "http_password": "secret", "http_basic_auth": basic})
    return mounted


def request(mounted, path, method="GET", query="", headers=None, app=None):
    app = app or cherrypy.Application(webserve.WebInterface(), "", config=mounted["config"])
    status = []
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "SCRIPT_NAME": "",
               "QUERY_STRING": query, "REQUEST_URI": path, "CONTENT_LENGTH": "0",
               "SERVER_NAME": "localhost", "SERVER_PORT": "80", "SERVER_PROTOCOL": "HTTP/1.1",
               "HTTP_HOST": "localhost", "REMOTE_ADDR": "127.0.0.1",
               "wsgi.url_scheme": "http", "wsgi.input": io.BytesIO(), "wsgi.errors": sys.stderr,
               "wsgi.version": (1, 0), "wsgi.multithread": False, "wsgi.multiprocess": False,
               "wsgi.run_once": False}
    environ.update(headers or {})
    body = b"".join(app(environ, lambda s, h, exc_info=None: status.append(s)))
    return int(status[0].split()[0]), body


def basic_header(password):
    token = base64.b64encode(("admin:" + password).encode()).decode()
    return {"HTTP_AUTHORIZATION": "Basic " + token}


@pytest.mark.parametrize("prefix", PREFIXES)
def test_an_exempt_prefix_reaches_no_other_handler(app_config, monkeypatch, prefix):
    mounted = build(app_config, monkeypatch)
    assert request(mounted, "/get_tautulli_info")[0] == 401

    status, body = request(mounted, "/%s/__self__/get_tautulli_info" % prefix)

    assert status == 404
    assert b"tautulli_version" not in body


@pytest.mark.parametrize("segment", ["..self..", "~~self~~"])
def test_a_segment_that_translates_to_an_underscore_name_is_refused(app_config, monkeypatch, segment):
    mounted = build(app_config, monkeypatch)

    status, body = request(mounted, "/image/%s/get_tautulli_info" % segment)

    assert status == 404
    assert b"tautulli_version" not in body


def test_a_post_under_api_reaches_no_other_handler_without_a_csrf_token(app_db, app_config, monkeypatch):
    mounted = build(app_config, monkeypatch, basic=False)
    token = jwt.encode({"user_id": None, "user": "admin", "user_group": "admin"},
                       app_config.JWT_SECRET, algorithm="HS256")
    app_db.action("INSERT INTO user_login (timestamp, user, user_group, success, jwt_token) "
                  "VALUES (1700000000, 'admin', 'admin', 1, ?)", [token])
    cookie = {"HTTP_COOKIE": "%s=%s" % (webauth.jwt_cookie_name(), token)}
    assert request(mounted, "/get_tautulli_info", headers=cookie)[0] == 200
    assert request(mounted, "/get_tautulli_info", "POST", headers=cookie)[0] == 403

    status, body = request(mounted, "/api/__self__/get_tautulli_info", "POST", headers=cookie)

    assert status == 404
    assert b"tautulli_version" not in body


def test_basic_auth_with_the_password_still_works(app_config, monkeypatch):
    mounted = build(app_config, monkeypatch)

    assert request(mounted, "/get_tautulli_info", headers=basic_header("wrong"))[0] == 401
    status, body = request(mounted, "/get_tautulli_info", headers=basic_header("secret"))

    assert status == 200
    assert b"tautulli_version" in body


@pytest.mark.parametrize("basic", [True, False])
def test_the_api_and_status_still_answer(app_config, monkeypatch, basic):
    mounted = build(app_config, monkeypatch, basic=basic)

    status, body = request(mounted, "/api/v2", "POST", "cmd=get_tautulli_info&apikey=" + "0" * 32)
    assert status == 200
    assert "tautulli_version" in json.loads(body)["response"]["data"]
    assert request(mounted, "/status")[0] == 200


@pytest.mark.parametrize("path, expected", [
    ("/newsletter/id/_weekly", (None, "_weekly")),
    ("/newsletter/id/.weekly", (None, ".weekly")),
    ("/newsletter/id/__class__", (None, "__class__")),
    ("/newsletter/_uuid", ("_uuid", None)),
])
def test_a_newsletter_name_may_start_with_an_underscore(app_config, monkeypatch, path, expected):
    mounted = build(app_config, monkeypatch)
    seen = []
    monkeypatch.setattr(webserve.newsletter_handler, "get_newsletter",
                        lambda newsletter_uuid, newsletter_id_name:
                        seen.append((newsletter_uuid, newsletter_id_name)) or "newsletter")

    assert request(mounted, path) == (200, b"newsletter")
    assert seen == [expected]


@pytest.mark.parametrize("path", ["/image/images/logo.png", "/newsletter/image/images/logo.png",
                                  "/images/logo.png"])
def test_images_still_load(app_config, monkeypatch, path):
    mounted = build(app_config, monkeypatch)

    status, body = request(mounted, path, headers=basic_header("secret"))

    assert status == 200
    assert body.startswith(b"\x89PNG")


@pytest.mark.parametrize("name", ["_private.css", "__class__"])
def test_a_static_file_may_start_with_an_underscore(app_config, monkeypatch, tmp_path, name):
    mounted = build(app_config, monkeypatch)
    folder = tmp_path / "interfaces/default/css"
    folder.mkdir(parents=True)
    (folder / name).write_bytes(b"body {}")
    mounted["config"]["/"]["tools.staticdir.root"] = str(tmp_path)

    assert request(mounted, "/css/" + name, headers=basic_header("secret")) == (200, b"body {}")


def test_a_custom_http_root_refuses_it_too(app_config, monkeypatch):
    mounted = build(app_config, monkeypatch, http_root="tautulli")
    tree = cherrypy._cptree.Tree()
    tree.mount(webserve.WebInterface(), mounted["script_name"], config=mounted["config"])
    assert request(mounted, "/tautulli/get_tautulli_info", app=tree)[0] == 401

    assert request(mounted, "/tautulli/image/__self__/get_tautulli_info", app=tree)[0] == 404


def test_a_private_last_segment_is_refused(app_config, monkeypatch):
    mounted = build(app_config, monkeypatch)

    assert request(mounted, "/image/__self__/")[0] == 404


def test_a_single_underscore_attribute_of_the_root_is_refused(app_config, monkeypatch):
    mounted = build(app_config, monkeypatch)
    monkeypatch.setattr(webserve.WebInterface, "_alias", webserve.WebInterface.get_tautulli_info, raising=False)

    assert request(mounted, "/_alias", headers=basic_header("secret"))[0] == 404


def test_a_private_third_segment_is_refused(app_config, monkeypatch):
    mounted = build(app_config, monkeypatch)

    assert request(mounted, "/auth/logout/__self__/login", headers=basic_header("secret"))[0] == 404


def test_a_trailing_slash_keeps_the_newsletter_name_an_argument(app_config, monkeypatch):
    mounted = build(app_config, monkeypatch)
    monkeypatch.setattr(webserve.newsletter_handler, "get_newsletter", lambda **kwargs: "newsletter")

    assert request(mounted, "/newsletter/_uuid/") == (200, b"newsletter")
