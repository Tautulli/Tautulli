import io

import pytest

import plexpy
import plexpy.config as config_module
from plexpy import webserve
from plexpy.api2 import API2


class Upload:
    filename = "tautulli.db"

    def __init__(self):
        self.file = io.BytesIO(b"stand-in")


@pytest.fixture
def started(app_config, tmp_path, monkeypatch):
    app_config.CACHE_DIR = str(tmp_path / "cache")
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(plexpy, "SIGNAL", None)
    monkeypatch.setattr(config_module, "IMPORT_THREAD", None)
    # FakeThread never runs the import, so nothing clears the import flag.
    monkeypatch.setattr(webserve.database, "IS_IMPORTING", False)
    monkeypatch.setattr(webserve.database, "validate_database", lambda database=None: "success")
    threads = []

    class FakeThread:
        def __init__(self, target=None, kwargs=None):
            threads.append(target)

        def start(self):
            pass

    monkeypatch.setattr(webserve.threading, "Thread", FakeThread)
    return threads


@pytest.mark.parametrize("handler", [webserve.WebInterface, API2])
def test_refused_while_a_config_import_is_stored(started, tmp_path, monkeypatch, handler):
    monkeypatch.setattr(config_module, "IMPORT_THREAD", object())

    out = handler().import_database(database_file=Upload(), method="merge")

    assert out["result"] == "error"
    assert started == []
    assert list((tmp_path / "cache").iterdir()) == []


def test_refused_while_a_restart_is_queued(started, monkeypatch):
    monkeypatch.setattr(plexpy, "SIGNAL", "restart")

    out = webserve.WebInterface().import_database(database_file=Upload(), method="merge")

    assert out["result"] == "error"
    assert started == []


def test_allowed_without_a_config_import(started):
    out = webserve.WebInterface().import_database(database_file=Upload(), method="merge")

    assert out["result"] == "success"
    assert started == [webserve.database.import_tautulli_db]
