"""Handlers that no longer exist return 404."""

import pytest

from plexpy import webauth
from tests.web_helpers import make_app, request


@pytest.fixture
def app(app_config, monkeypatch):
    # This suite tests dispatch, independently of whether the method requires CSRF.
    monkeypatch.setattr(webauth, "check_csrf_token", lambda: None)
    return make_app(app_config, monkeypatch)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_delete_duplicate_libraries_is_gone(app, method):
    status, _ = request(app, method, "/delete_duplicate_libraries")
    assert status.startswith("404")
