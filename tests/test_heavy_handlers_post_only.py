"""Heavy admin handlers accept POST only.

A GET link from another site carries the SameSite=Lax session cookie, and
the CSRF check skips GET. These handlers must refuse GET so the check applies.
Each test sends a request through the ASGI app.
"""

import pytest

from plexpy import libraries, webauth
from tests.web_helpers import make_app, request

calls = []


class FakeLibraries(object):
    """Records each call and returns an empty result in place of the PMS crawl."""
    def get_media_info_file_sizes(self, **kwargs):
        calls.append('get_media_info_file_sizes')
        return True

    async def get_datatables_media_info(self, client, filesystem, database_work, **kwargs):
        calls.append('get_datatables_media_info')
        return {"data": [], "recordsTotal": 0, "recordsFiltered": 0, "draw": 1}


@pytest.fixture
def app(app_config, monkeypatch):
    # These tests cover HTTP methods, not CSRF.
    monkeypatch.setattr(webauth, "check_csrf_token", lambda: None)
    del calls[:]
    monkeypatch.setattr(libraries, "Libraries", FakeLibraries)
    return make_app(app_config, monkeypatch)


@pytest.mark.parametrize("path, query", [
    ("/get_media_info_file_sizes", "section_id=1"),
    ("/get_library_media_info", "section_id=1&refresh=true"),
])
def test_get_is_rejected_and_does_no_work(app, path, query):
    status, body = request(app, "GET", path, query)

    assert status.startswith("405")
    assert calls == []


@pytest.mark.parametrize("path, query", [
    ("/get_media_info_file_sizes", "section_id=1"),
    ("/get_library_media_info", "section_id=1&refresh=true"),
])
def test_post_reaches_the_handler(app, path, query):
    status, body = request(app, "POST", path, query)

    assert status.startswith("200")
    assert calls
