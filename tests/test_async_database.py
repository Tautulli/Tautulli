"""SQLite work keeps its transaction and background isolation across awaits."""

import asyncio
import sqlite3
from contextlib import closing
from threading import Event

import pytest

from plexpy.database import DatabaseWork


def test_slow_background_scans_leave_room_for_interactive_reads(app_db):
    app_db.action("CREATE TABLE scan_items (value INTEGER)")
    app_db.action("INSERT INTO scan_items VALUES (7)")

    async def exercise_database():
        work = DatabaseWork()
        loop = asyncio.get_running_loop()
        scanning = asyncio.Queue()
        release = Event()

        def slow_value(value):
            loop.call_soon_threadsafe(scanning.put_nowait, value)
            assert release.wait(10), "background scan was never released"
            return value

        def scan():
            with closing(sqlite3.connect(app_db.filename)) as connection:
                connection.create_function("slow_value", 1, slow_value)
                return connection.execute("SELECT slow_value(value) FROM scan_items").fetchall()

        background = [asyncio.create_task(work.run_background(scan)) for _ in range(8)]
        try:
            assert await asyncio.wait_for(scanning.get(), 3) == 7
            result = await asyncio.wait_for(
                work.run(app_db.select_single, "SELECT value FROM scan_items"), 3
            )
            assert result == {"value": 7}
            assert scanning.empty()
        finally:
            release.set()
            results = await asyncio.gather(*background, return_exceptions=True)
            await work.aclose()

        assert results == [[(7,)]] * 8

    asyncio.run(exercise_database())


@pytest.mark.parametrize("failure", [False, True])
def test_cancellation_waits_for_transaction_outcome(app_db, failure):
    app_db.action("CREATE TABLE transaction_items (value INTEGER)")

    async def exercise_database():
        work = DatabaseWork()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()

        def write():
            with app_db.transaction():
                app_db.action("INSERT INTO transaction_items VALUES (1)")
                loop.call_soon_threadsafe(started.set)
                assert release.wait(10), "transaction was never released"
                if failure:
                    raise ValueError("abort both writes")
                app_db.action("INSERT INTO transaction_items VALUES (2)")

        writing = asyncio.create_task(work.run_background(write))
        try:
            await asyncio.wait_for(started.wait(), 3)
            for _ in range(2):
                writing.cancel()
                await asyncio.sleep(0)
                assert not writing.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await writing

            with closing(sqlite3.connect(app_db.filename)) as connection:
                values = connection.execute("SELECT value FROM transaction_items ORDER BY value").fetchall()
            assert values == ([] if failure else [(1,), (2,)])
            await work.run_background(app_db.action, "INSERT INTO transaction_items VALUES (3)", return_last_id=True)
        finally:
            release.set()
            await asyncio.gather(writing, return_exceptions=True)
            await work.aclose()

    asyncio.run(exercise_database())


def test_failed_commit_rolls_back_before_reusing_database_worker(app_db):
    async def exercise_database():
        work = DatabaseWork()

        def invalid_write():
            app_db.action("PRAGMA foreign_keys = ON")
            app_db.action("CREATE TABLE parents (id INTEGER PRIMARY KEY)")
            app_db.action("CREATE TABLE children (parent INTEGER REFERENCES parents(id) DEFERRABLE INITIALLY DEFERRED)")
            with app_db.transaction():
                app_db.action("INSERT INTO children VALUES (1)")

        try:
            with pytest.raises(sqlite3.IntegrityError):
                await work.run_background(invalid_write)
            await work.run_background(app_db.insert, "parents", {"id": 1})
            assert await work.run(app_db.select, "SELECT parent FROM children") == []
        finally:
            await work.aclose()

    asyncio.run(exercise_database())


def test_shutdown_drains_started_database_work_and_rejects_waiters(app_db):
    app_db.action("CREATE TABLE shutdown_items (value INTEGER)")

    async def exercise_database():
        work = DatabaseWork()
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()

        def write_started():
            with app_db.transaction():
                loop.call_soon_threadsafe(started.set)
                assert release.wait(10), "transaction was never released"
                app_db.insert("shutdown_items", {"value": 1})

        writing = asyncio.create_task(work.run_background(write_started))
        await asyncio.wait_for(started.wait(), 3)
        waiting = asyncio.create_task(work.run_background(app_db.insert, "shutdown_items", {"value": 2}))
        await asyncio.sleep(0)
        shutting_down = asyncio.create_task(work.aclose())
        try:
            await asyncio.sleep(0)
            assert not shutting_down.done()
        finally:
            release.set()
            await writing
            await shutting_down
            with pytest.raises(RuntimeError, match="shutting down"):
                await waiting

        with closing(sqlite3.connect(app_db.filename)) as connection:
            assert connection.execute("SELECT value FROM shutdown_items").fetchall() == [(1,)]

    asyncio.run(exercise_database())
