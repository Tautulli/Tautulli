import io
import threading

import pytest

import plexpy
import plexpy.config as config_module
from plexpy import webserve
from plexpy.api2 import API2


@pytest.fixture
def no_import(app_config, tmp_path, monkeypatch):
    monkeypatch.setattr(plexpy, "SIGNAL", None)
    monkeypatch.setattr(config_module, "IS_IMPORTING", False)
    monkeypatch.setattr(config_module, "IMPORT_THREAD", None)
    monkeypatch.setattr(webserve.WebInterface, "do_state_change", lambda self, *args, **kwargs: "state changed")
    app_config.CACHE_DIR = str(tmp_path)


def config_file(tmp_path, name):
    path = tmp_path / ("%s.ini" % name)
    path.write_text("[PMS]\npms_name = %s\n" % name)
    return str(path)


class Upload:
    def __init__(self, body):
        self.filename = "config.ini"
        self.file = io.BytesIO(body)


@pytest.mark.parametrize("handler", [webserve.WebInterface, API2])
def test_second_import_is_refused_while_one_is_stored(no_import, tmp_path, monkeypatch, handler):
    pending = threading.Thread(target=lambda: None)
    monkeypatch.setattr(config_module, "IMPORT_THREAD", pending)

    out = handler().import_config(config_path=config_file(tmp_path, "Second"))

    assert out["result"] == "error"
    assert config_module.IMPORT_THREAD is pending
    assert pending.ident is None


def test_refused_upload_keeps_the_pending_file(no_import, tmp_path):
    web = webserve.WebInterface()

    assert web.import_config(config_file=Upload(b"first"))["result"] == "success"
    assert web.import_config(config_file=Upload(b"second"))["result"] == "error"

    assert (tmp_path / "config.ini.import.ini").read_bytes() == b"first"


def test_restart_leaves_a_started_import_alone(no_import, monkeypatch):
    gate = threading.Event()
    running = threading.Thread(target=gate.wait)
    running.start()
    monkeypatch.setattr(config_module, "IMPORT_THREAD", running)
    try:
        assert webserve.WebInterface().restart_import_config() == "state changed"
    finally:
        gate.set()
        running.join(5)


def test_import_between_the_finally_lines_leaves_nothing_stored(no_import, tmp_path, monkeypatch):
    late = []
    real_set_thread = config_module.set_import_thread
    real_set_importing = config_module.set_is_importing

    # An API import lands after the first of the two lines that clear the import state.
    def late_import():
        if not late:
            late.append(API2().import_config(config_path=config_file(tmp_path, "Late"))["result"])
            thread = config_module.IMPORT_THREAD
            if thread and thread.ident:
                thread.join(5)

    def set_import_thread(config=None, backup=False):
        real_set_thread(config, backup)
        if config is None:
            late_import()

    def set_is_importing(value):
        real_set_importing(value)
        if value is False:
            late_import()

    monkeypatch.setattr(config_module, "set_import_thread", set_import_thread)
    monkeypatch.setattr(config_module, "set_is_importing", set_is_importing)
    monkeypatch.setattr(config_module, "_import_tautulli_config",
                        lambda config, backup: config_module.set_is_importing(True))
    monkeypatch.setattr(config_module, "IMPORT_THREAD", threading.Thread(target=lambda: None))

    config_module.import_tautulli_config(config_file(tmp_path, "First"))

    assert late == ["error"]
    assert config_module.IMPORT_THREAD is None
    assert config_module.IS_IMPORTING is False
