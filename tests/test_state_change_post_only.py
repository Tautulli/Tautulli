"""State changing admin handlers accept POST only.

A GET link from another site carries the SameSite=Lax session cookie, and
the CSRF check skips GET. The handlers must refuse GET so the check applies.
Each test sends a request through the ASGI app.
"""

from types import SimpleNamespace

from starlette.datastructures import Headers
import pytest

import plexpy
from plexpy import webauth, webserve, webstate
from tests.web_helpers import make_app, request

HANDLERS = ["shutdown", "restart", "update", "checkout_git_branch", "reset_git_install",
            "restart_import_config"]



@pytest.fixture
def app(app_config, monkeypatch):
    # These tests cover HTTP methods, not CSRF. The CSRF behavior is tested directly below.
    app_config.API_KEY = "testkey"
    monkeypatch.setattr(webauth, "check_csrf_token", lambda: None)
    monkeypatch.setattr(webserve.WebInterface, "do_state_change",
                        lambda self, signal, title, timer, **kwargs: "state changed")
    monkeypatch.setattr(plexpy, "DOCKER", False)
    monkeypatch.setattr(plexpy, "SNAP", False)
    monkeypatch.setattr(plexpy.config, "IMPORT_THREAD", None, raising=False)
    return make_app(app_config, monkeypatch)


@pytest.mark.parametrize("handler", HANDLERS)
def test_get_is_rejected(app, handler):
    status, body = request(app, "GET", "/" + handler)

    assert status.startswith("405")
    assert b"state changed" not in body


@pytest.mark.parametrize("handler", HANDLERS)
def test_post_is_accepted(app, handler):
    status, body = request(app, "POST", "/" + handler)

    assert status.startswith("200")
    assert body == b"state changed"


# The CSRF check with a real session token and no API key.

def run_csrf_check(headers, path="/restart"):
    state = webstate.RequestState(
        path_info=path, method="POST", headers=Headers(headers),
        session=SimpleNamespace(get_token=lambda: "s3ssion"),
    )
    with webstate.request_context(state):
        webauth.check_csrf_token()


def test_post_with_the_session_token_header_passes(app_config, monkeypatch):
    run_csrf_check({"X-CSRF-Token": "s3ssion"})


def test_post_without_a_token_gets_403(app_config, monkeypatch):
    with pytest.raises(webstate.HTTPError) as exc:
        run_csrf_check({})
    assert exc.value.status_code == 403


@pytest.mark.parametrize("path", ["/auth/signin", "/auth/signin/extra"])
def test_api_key_header_passes_on_signin(app_config, monkeypatch, path):
    app_config.API_KEY = "testkey"
    run_csrf_check({"X-Api-Key": "testkey"}, path=path)


def test_api_key_header_is_rejected_on_other_web_routes(app_config, monkeypatch):
    app_config.API_KEY = "testkey"
    with pytest.raises(webstate.HTTPError) as exc:
        run_csrf_check({"X-Api-Key": "testkey"}, path="/restart")
    assert exc.value.status_code == 403


def test_api_key_header_is_rejected_on_signin_when_wrong(app_config, monkeypatch):
    app_config.API_KEY = "testkey"
    with pytest.raises(webstate.HTTPError) as exc:
        run_csrf_check({"X-Api-Key": "wrong"}, path="/auth/signin")
    assert exc.value.status_code == 403


def test_api_key_header_remains_allowed_for_api_routes(app_config, monkeypatch):
    app_config.API_KEY = "testkey"
    run_csrf_check({"X-Api-Key": "testkey"}, path="/api/v2")


@pytest.mark.parametrize("path", ["/auth/logout", "/auth", "/authx/signin", "/auth/signi"])
def test_api_key_header_is_rejected_on_other_auth_routes(app_config, monkeypatch, path):
    app_config.API_KEY = "testkey"
    with pytest.raises(webstate.HTTPError) as exc:
        run_csrf_check({"X-Api-Key": "testkey"}, path=path)
    assert exc.value.status_code == 403


def test_empty_api_key_header_is_rejected_on_signin_with_empty_config_key(app_config, monkeypatch):
    app_config.API_KEY = ""
    with pytest.raises(webstate.HTTPError) as exc:
        run_csrf_check({"X-Api-Key": ""}, path="/auth/signin")
    assert exc.value.status_code == 403


@pytest.mark.parametrize("path", ["/api", "/api/", "/api/v2"])
def test_api_routes_need_no_csrf_token(app_config, monkeypatch, path):
    run_csrf_check({}, path=path)


def test_api_key_header_name_is_case_insensitive(app_config, monkeypatch):
    app_config.API_KEY = "testkey"
    run_csrf_check({"x-api-key": "testkey"}, path="/auth/signin")
