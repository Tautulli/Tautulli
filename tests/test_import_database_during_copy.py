"""A second database import must be refused while the first copies its file.

Only the import thread set the import flag, and the handler starts that
thread after it copies and checks the file. A second import in that span
answered success. Whichever thread started second refused with only a log line.
"""

import shutil
import threading
from pathlib import Path

import pytest

import plexpy
import plexpy.config as config_module
from plexpy import database, webserve

IN_PROGRESS = {'result': 'error',
               'message': 'Database import is in progress. Please wait until it is finished to import another database.'}


@pytest.fixture
def handler(app_config, tmp_path, monkeypatch):
    app_config.CACHE_DIR = str(tmp_path / "cache")
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(plexpy, "SIGNAL", None)
    monkeypatch.setattr(config_module, "IMPORT_THREAD", None)
    monkeypatch.setattr(database, "IS_IMPORTING", False)
    monkeypatch.setattr(database, "validate_database", lambda database=None: "success")
    return webserve.WebInterface()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


@pytest.mark.parametrize("second_name", ["other.db", "tautulli.db"])
def test_second_import_during_the_copy_is_refused(handler, tmp_path, monkeypatch, second_name):
    first = write(tmp_path / "first" / "tautulli.db", b"first import")
    second = write(tmp_path / "second" / second_name, b"second import")

    hold = threading.Event()
    in_backup = threading.Event()
    imported = []

    def held_backup():
        in_backup.set()
        hold.wait(5)
        return True

    monkeypatch.setattr(database, "make_backup", held_backup)
    monkeypatch.setattr(database, "_import_tautulli_db_rows",
                        lambda db, method: imported.append(Path(db).read_bytes()))

    real_thread = threading.Thread
    threads = []

    def record_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(webserve.threading, "Thread", record_thread)

    real_copyfile = shutil.copyfile
    during_copy = []

    def copy_then_import(src, dst):
        result = real_copyfile(src, dst)
        if not during_copy:
            during_copy.append(database.IS_IMPORTING)
            during_copy.append(handler.import_database(database_path=second, method="merge", backup=True))
        return result

    monkeypatch.setattr(webserve.shutil, "copyfile", copy_then_import)

    try:
        first_answer = handler.import_database(database_path=first, method="merge", backup=True)
        assert in_backup.wait(5)
        assert database.IS_IMPORTING is True
    finally:
        hold.set()
        for thread in threads:
            thread.join(5)

    assert during_copy == [True, IN_PROGRESS]
    assert first_answer["result"] == "success"
    assert imported == [b"first import"]
    assert database.IS_IMPORTING is False


def fail_copy(monkeypatch):
    def copyfile(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(webserve.shutil, "copyfile", copyfile)
    return OSError


def fail_validation(monkeypatch):
    monkeypatch.setattr(database, "validate_database", lambda database=None: "Invalid database specified")


def fail_thread_start(monkeypatch):
    def start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", start)
    return RuntimeError


@pytest.mark.parametrize("fail", [fail_copy, fail_validation, fail_thread_start])
def test_flag_is_clear_after_a_failed_import_request(handler, tmp_path, monkeypatch, fail):
    path = write(tmp_path / "tautulli.db", b"import")
    error = fail(monkeypatch)

    if error:
        with pytest.raises(error):
            handler.import_database(database_path=path, method="merge")
    else:
        assert handler.import_database(database_path=path, method="merge") == {
            'result': 'error', 'message': 'Invalid database specified'}

    assert database.IS_IMPORTING is False


def test_flag_is_clear_when_no_database_is_given(handler):
    assert handler.import_database(method="merge") == {
        'result': 'error', 'message': 'No database specified for import'}
    assert database.IS_IMPORTING is False


def test_refused_direct_import_keeps_the_running_flag(monkeypatch):
    monkeypatch.setattr(database, "IS_IMPORTING", True)
    monkeypatch.setattr(database, "_import_tautulli_db_rows", lambda *args: pytest.fail("rows imported"))

    assert database.import_tautulli_db(database="x.db", method="merge") is False
    assert database.IS_IMPORTING is True


def test_claim_import_is_atomic(monkeypatch):
    # The first claim stalls inside the lock. The second claim must wait for it and then fail.
    monkeypatch.setattr(database, "IS_IMPORTING", False)
    real_set = database.set_is_importing
    entered, release = threading.Event(), threading.Event()

    def slow_set(value):
        if not entered.is_set():
            entered.set()
            release.wait(5)
        real_set(value)

    monkeypatch.setattr(database, "set_is_importing", slow_set)
    results = {}
    first = threading.Thread(target=lambda: results.__setitem__("first", database.claim_import()))
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=lambda: results.__setitem__("second", database.claim_import()))
    second.start()
    second.join(0.2)
    release.set()
    first.join(5)
    second.join(5)
    assert results == {"first": True, "second": False}
