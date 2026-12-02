"""Web readiness and interactive reads while a database check is pending."""

import asyncio
from threading import Event

from plexpy import database
from tests.web_helpers import asgi_client, make_app


def test_database_check_does_not_delay_liveness_or_graph_queries(app_config, app_db, monkeypatch):
    app = make_app(app_config, monkeypatch)

    async def exercise_routes():
        checking = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()

        def slow_check():
            loop.call_soon_threadsafe(checking.set)
            assert release.wait(10), "database check was never released"
            return database.quick_check()

        monkeypatch.setattr(database, "quick_check_cached", slow_check)

        async with asgi_client(app) as client:
            diagnostic = asyncio.create_task(client.get("/status", params={"check": "database"}))
            try:
                await asyncio.wait_for(checking.wait(), 3)
                async with asyncio.timeout(3):
                    health, graphs = await asyncio.gather(client.get("/status"), client.get("/get_plays_by_date"))

                assert health.json() == {"result": "success", "message": "Ok"}
                assert graphs.status_code == 200
                assert "series" in graphs.json()
                assert not diagnostic.done()
            finally:
                release.set()
                outcome = await diagnostic

        assert outcome.json() == {"result": "success", "message": "Database ok", "integrity_check": "ok"}

    asyncio.run(exercise_routes())
