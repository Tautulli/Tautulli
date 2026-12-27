"""A second database import must be refused while one is running.

The handler answered success and overwrote the cached file the running
import had attached. The thread then refused with only a log line. The
import flag was also set only after validation and backup, so a second
import during a long backup ran alongside the first.
"""

import json

import pytest

from plexpy import database, webserve
from plexpy.api2 import API2


def test_handler_refuses_while_a_database_import_runs(app_config, tmp_path, monkeypatch):
    app_config.API_ENABLED = 1
    app_config.API_KEY = "a" * 32
    cache = tmp_path / "cache"
    cache.mkdir()
    app_config.CACHE_DIR = str(cache)
    running = cache / "tautulli.db.import.db"
    running.write_bytes(b"running import")
    second = tmp_path / "tautulli.db"
    second.write_bytes(b"second import")

    def no_thread(*args, **kwargs):
        raise AssertionError("an import thread must not start")

    monkeypatch.setattr(webserve.threading, "Thread", no_thread)
    monkeypatch.setattr(database, "validate_database", lambda database=None: "success")
    monkeypatch.setattr(database, "IS_IMPORTING", True)

    out = API2()._api_run(cmd="import_database", apikey=app_config.API_KEY,
                          database_path=str(second), method="merge")
    response = json.loads(out)["response"]

    assert response["result"] == "error"
    assert response["message"] == ("Database import is in progress. "
                                   "Please wait until it is finished to import another database.")
    assert running.read_bytes() == b"running import"


def test_import_flag_is_set_during_backup(monkeypatch):
    monkeypatch.setattr(database, "IS_IMPORTING", False)
    seen = []
    monkeypatch.setattr(database, "validate_database", lambda database=None: "success")
    monkeypatch.setattr(database, "make_backup", lambda: seen.append(("backup", database.IS_IMPORTING)) or True)
    monkeypatch.setattr(database, "_import_tautulli_db_rows",
                        lambda db, method: seen.append(("rows", database.IS_IMPORTING)))

    database.import_tautulli_db(database="x.db", method="merge", backup=True)

    assert seen == [("backup", True), ("rows", True)]
    assert database.IS_IMPORTING is False


@pytest.mark.parametrize("valid, method, backup_ok", [
    (False, "merge", True),
    (True, "bogus", True),
    (True, "merge", False),
])
def test_import_flag_is_cleared_when_the_import_stops_early(monkeypatch, valid, method, backup_ok):
    monkeypatch.setattr(database, "IS_IMPORTING", False)
    monkeypatch.setattr(database, "validate_database",
                        lambda database=None: "success" if valid else "Invalid database specified")
    monkeypatch.setattr(database, "make_backup", lambda: backup_ok)

    def no_rows(db, method):
        raise AssertionError("rows must not be imported")

    monkeypatch.setattr(database, "_import_tautulli_db_rows", no_rows)

    assert database.import_tautulli_db(database="x.db", method=method, backup=True) is False
    assert database.IS_IMPORTING is False
