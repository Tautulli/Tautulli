import pytest

import plexpy


@pytest.fixture
def browser_launcher(app_config, monkeypatch):
    """Patch webbrowser.open and no_browser so launch_browser is testable."""
    opened = []

    monkeypatch.setattr(plexpy, "no_browser", False)

    def fake_open(url):
        opened.append(url)

    monkeypatch.setattr(plexpy.webbrowser, "open", fake_open)
    return opened


def test_default_launch_browser_uses_localhost(browser_launcher, app_config):
    """Default behavior: opens http://localhost:PORT"""
    app_config.LAUNCH_BROWSER_HTTP_BASE_URL = 0
    app_config.HTTP_BASE_URL = ''
    app_config.ENABLE_HTTPS = 0

    plexpy.launch_browser('0.0.0.0', 8181, '')

    assert browser_launcher == ['http://localhost:8181']


def test_launch_browser_uses_base_url_when_enabled(browser_launcher, app_config):
    """When LAUNCH_BROWSER_HTTP_BASE_URL is on and HTTP_BASE_URL is set, use it."""
    app_config.LAUNCH_BROWSER_HTTP_BASE_URL = 1
    app_config.HTTP_BASE_URL = 'https://mydomain.com'
    app_config.ENABLE_HTTPS = 0

    plexpy.launch_browser('0.0.0.0', 8181, '')

    assert browser_launcher == ['https://mydomain.com']


def test_launch_browser_appends_root_to_base_url(browser_launcher, app_config):
    """HTTP_ROOT is appended to the base URL."""
    app_config.LAUNCH_BROWSER_HTTP_BASE_URL = 1
    app_config.HTTP_BASE_URL = 'https://mydomain.com/'
    app_config.ENABLE_HTTPS = 0

    plexpy.launch_browser('0.0.0.0', 8181, '/tautulli')

    assert browser_launcher == ['https://mydomain.com/tautulli']


def test_launch_browser_falls_back_when_base_url_empty(browser_launcher, app_config):
    """When enabled but HTTP_BASE_URL is empty, fall back to localhost."""
    app_config.LAUNCH_BROWSER_HTTP_BASE_URL = 1
    app_config.HTTP_BASE_URL = ''
    app_config.ENABLE_HTTPS = 0

    plexpy.launch_browser('0.0.0.0', 8181, '')

    assert browser_launcher == ['http://localhost:8181']
