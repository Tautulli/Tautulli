import sqlite3

import pytest

import plexpy.database as database

COPY_TABLES = ("session_history", "session_history_metadata", "session_history_media_info")


@pytest.mark.parametrize("leftover", [True, False])
def test_merge_import_replaces_leftover_copy_tables(app_db, tmp_path, leftover):
    for started in (100, 200):
        app_db.action("INSERT INTO session_history (started, stopped, rating_key, user_id) VALUES (?, ?, ?, ?)",
                      [started, started + 10, started, 1])
    source = str(tmp_path / "import.db")
    target = sqlite3.connect(source)
    app_db.connection.backup(target)
    target.close()

    # A merge import stopped partway leaves these tables behind.
    app_db.action("DELETE FROM session_history")
    for table in COPY_TABLES if leftover else ():
        app_db.action("CREATE TABLE {table}_copy AS SELECT * FROM {table}".format(table=table))

    database.import_tautulli_db(database=source, method="merge")

    rows = app_db.select("SELECT started FROM session_history ORDER BY started")
    assert [row["started"] for row in rows] == [100, 200]
    left = app_db.select("SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE '%\\_copy' ESCAPE '\\'")
    assert left == []
