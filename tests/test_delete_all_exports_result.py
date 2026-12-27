"""delete_export with delete_all answers an error when the export rows stay in the database.

delete_all_exports ignored the result of clearing the exports table and always answered success.
"""

import json
import sqlite3

import pytest

from plexpy import database
from plexpy import webserve  # noqa: F401  (registers the handlers on API2)
from plexpy.api2 import API2


@pytest.fixture
def delete_all(app_db, app_config, tmp_path):
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    app_config.EXPORT_DIR = str(tmp_path / "exports")
    (tmp_path / "exports" / "Movie.20260101000000").mkdir(parents=True)
    app_db.action("INSERT INTO exports (title, timestamp) VALUES ('Movie', 20260101000000)")

    def run():
        out = json.loads(API2()._api_run(apikey=app_config.API_KEY, cmd="delete_export", delete_all="true"))
        rows = app_db.select("SELECT id FROM exports")
        return out["response"]["result"], out["response"]["message"], len(rows)
    return run


def test_delete_all_answers_success(delete_all, tmp_path):
    assert delete_all() == ("success", "All exports deleted successfully.", 0)
    assert list((tmp_path / "exports").iterdir()) == []


def test_delete_all_answers_error_when_the_rows_stay(delete_all, monkeypatch):
    action = database.MonitorDatabase.action

    def failing_action(self, query, *args, **kwargs):
        if query.startswith("DELETE FROM exports"):
            raise sqlite3.OperationalError("disk I/O error")
        return action(self, query, *args, **kwargs)

    monkeypatch.setattr(database.MonitorDatabase, "action", failing_action)

    assert delete_all() == ("error", "Failed to delete all exports.", 1)
