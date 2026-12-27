"""A library row left over from an old Plex server cannot purge history."""

import pytest

import plexpy
from plexpy import webserve

from tests.test_history_table import insert_history_row


@pytest.fixture
def row_ids(app_db):
    # The old server had a library with the same section_id as the current one.
    plexpy.CONFIG.PMS_IDENTIFIER = "server"
    for server_id in ("server", "old"):
        app_db.action("INSERT INTO library_sections (server_id, section_id, section_name, section_type) "
                      "VALUES (?, 1, 'Movies', 'movie')", [server_id])
    insert_history_row(app_db, 1, 1, 1, "alice", 1000, 1600, 301, "First Movie", "movie")
    return {row["server_id"]: str(row["id"]) for row in app_db.select("SELECT id, server_id FROM library_sections")}


def plays(app_db):
    return app_db.select_single("SELECT COUNT(*) AS n FROM session_history")["n"]


def deleted_servers(app_db):
    return [row["server_id"] for row in app_db.select(
        "SELECT server_id FROM library_sections WHERE deleted_section = 1")]


def test_purge_of_another_servers_library_answers_an_error(app_db, row_ids):
    result = webserve.WebInterface().delete_all_library_history(row_ids=row_ids["old"])

    assert result["result"] == "error"
    assert plays(app_db) == 1
    assert deleted_servers(app_db) == []


def test_delete_of_another_servers_library_marks_only_that_row_deleted(app_db, row_ids):
    result = webserve.WebInterface().delete_library(row_ids=row_ids["old"])

    assert result["result"] == "success"
    assert plays(app_db) == 1
    assert deleted_servers(app_db) == ["old"]


def test_purge_of_the_current_servers_library_deletes_the_history(app_db, row_ids):
    result = webserve.WebInterface().delete_all_library_history(row_ids=row_ids["server"])

    assert result["result"] == "success"
    assert plays(app_db) == 0
    assert deleted_servers(app_db) == []
