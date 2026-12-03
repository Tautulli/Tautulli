"""delete_lookup_info answers an error when a rating_key matches no lookup rows.

It checked the cursor, which is always truthy, so a key with no rows answered success.
"""

import json

import pytest

from plexpy import webserve  # noqa: F401  (registers the handlers on API2)
from plexpy.api2 import API2

TABLES = ("themoviedb_lookup", "tvmaze_lookup", "musicbrainz_lookup")


@pytest.fixture
def api(app_db, app_config):
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32

    def run(**kwargs):
        out = API2()._api_run(apikey=app_config.API_KEY, cmd="delete_lookup_info", **kwargs)
        return json.loads(out)["response"]["result"]
    return run


def keys(db, table):
    return [row["rating_key"] for row in db.select("SELECT rating_key FROM %s ORDER BY rating_key" % table)]


@pytest.mark.parametrize("table", TABLES)
def test_rating_key_with_rows_deletes_them(api, app_db, table):
    app_db.action("INSERT INTO %s (rating_key) VALUES (?), (?)" % table, [1, 2])
    assert api(rating_key="1") == "success"
    assert keys(app_db, table) == [2]


def test_rating_key_without_rows_answers_error(api, app_db):
    for table in TABLES:
        app_db.action("INSERT INTO %s (rating_key) VALUES (?)" % table, [1])
    assert api(rating_key="999") == "error"
    for table in TABLES:
        assert keys(app_db, table) == [1]


@pytest.mark.parametrize("rows", [[], [1, 2]])
def test_delete_all_answers_success_for_empty_and_full_table(api, app_db, rows):
    for key in rows:
        app_db.action("INSERT INTO tvmaze_lookup (rating_key) VALUES (?)", [key])
    assert api(service="tvmaze", delete_all="true") == "success"
    assert keys(app_db, "tvmaze_lookup") == []
