import asyncio
import re

import pytest

from tests.web_helpers import make_app, send

from tests.test_archive_users import library, seeded, web_pages  # noqa: F401  (fixtures)


def response_headers(app_config, monkeypatch):
    app = make_app(app_config, monkeypatch)
    return asyncio.run(send(app, "GET", "/status")).headers


def test_x_frame_options_defaults_to_sameorigin(app_config, monkeypatch):
    assert response_headers(app_config, monkeypatch)['X-Frame-Options'] == 'SAMEORIGIN'


def test_x_frame_options_comes_from_the_config(app_config, monkeypatch):
    app_config.X_FRAME_OPTIONS = 'ALLOW-FROM https://example.com'

    assert response_headers(app_config, monkeypatch)['X-Frame-Options'] == 'ALLOW-FROM https://example.com'


def test_the_other_security_headers_stay_fixed(app_config, monkeypatch):
    headers = response_headers(app_config, monkeypatch)

    assert headers['X-Content-Type-Options'] == 'nosniff'
    assert headers['Referrer-Policy'] == 'strict-origin-when-cross-origin'


@pytest.mark.parametrize('value, selected', [
    ('SAMEORIGIN', 'SAMEORIGIN'),
    ('DENY', 'DENY'),
    ('*', '*'),
    # #2807 told users to set a blank value by hand. It sends no header, same as *.
    ('', '*'),
])
def test_settings_page_selects_the_saved_frame_option(web_pages, app_config, value, selected):
    # A save posts the selected option's value. If the page does not select
    # that value again, the next save writes SAMEORIGIN over it.
    app_config.X_FRAME_OPTIONS = value

    select = re.search(r'<select[^>]*id="x_frame_options".*?</select>', web_pages.settings(), re.S).group(0)

    assert re.findall(r'<option value="([^"]*)" selected>', select) == [selected]
