"""Archived newsletters use local file capacity independently of settings writes."""

import asyncio
from datetime import timezone
import re
from threading import Event

from apscheduler.schedulers.background import BackgroundScheduler

import plexpy
from plexpy import newsletter_handler, newsletters, webapp, webserve
from tests.web_helpers import asgi_client, make_app


def test_archived_file_wait_does_not_delay_persisting_newsletter_settings(app_db, app_config, monkeypatch, tmp_path):
    app_config.NEWSLETTER_DIR = str(tmp_path)
    newsletter_id = newsletters.add_newsletter_config(agent_id=0)
    app_db.action("UPDATE newsletters SET id_name = 'weekly' WHERE id = ?", [newsletter_id])
    for timestamp, uuid, filename, action in (
        (1, 'older', 'older.html', 'on_cron'),
        (2, 'legacy', '', 'api'),
        (3, 'test', 'test.html', 'test'),
    ):
        app_db.action(
            "INSERT INTO newsletter_log (newsletter_id, timestamp, uuid, filename, notify_action, start_date, end_date) "
            "VALUES (?, ?, ?, ?, ?, '2025-03-10', '2025-03-17')",
            [newsletter_id, timestamp, uuid, filename, action],
        )
    (tmp_path / 'older.html').write_text('Older edition', encoding='utf-8')
    (tmp_path / 'newsletter_20250310-20250317_legacy.html').write_text('Latest public edition', encoding='utf-8')
    (tmp_path / 'test.html').write_text('Test edition', encoding='utf-8')

    scheduler = BackgroundScheduler(timezone=timezone.utc)
    scheduler.start(paused=True)
    monkeypatch.setattr(plexpy, 'SYS_TIMEZONE', timezone.utc)
    monkeypatch.setattr(newsletter_handler, 'NEWSLETTER_SCHED', scheduler)
    monkeypatch.setattr(webapp, '_SYNC_WORKERS', 1)
    monkeypatch.setattr(webserve, 'TEMPLATE_LOOKUP', None)

    reading = Event()
    release = Event()
    read_newsletter = newsletter_handler._read_newsletter

    def stalled_reader(record):
        if record['uuid'] == 'legacy':
            reading.set()
            assert release.wait(timeout=8)
        return read_newsletter(record)

    monkeypatch.setattr(newsletter_handler, '_read_newsletter', stalled_reader)
    app = make_app(app_config, monkeypatch)

    async def scenario():
        async with asgi_client(app) as browser:
            page = await browser.get('/welcome')
            csrf = re.search(r'<meta name="csrf-token" content="([^"]+)">', page.text)[1]
            archive = asyncio.create_task(browser.get('/newsletter/id/weekly'))
            try:
                assert await asyncio.to_thread(reading.wait, 2)
                save = asyncio.create_task(browser.post(
                    '/set_newsletter_config', headers={'X-CSRF-Token': csrf}, data={
                        'newsletter_id': newsletter_id, 'subject': 'Updated subject', 'active': '1', 'cron': '0 9 * * 1'
                    },
                ))

                def read_config():
                    return app_db.select_single("SELECT subject FROM newsletters WHERE id = ?", [newsletter_id])

                async with asyncio.timeout(2):
                    while (await asyncio.to_thread(read_config))['subject'] != 'Updated subject':
                        await asyncio.sleep(.01)
                assert not archive.done()
            finally:
                release.set()
                public = await archive

            saved = await save
            assert saved.json() == {'result': 'success', 'message': 'Saved newsletter.'}
            assert public.text == 'Latest public edition'
            assert (await browser.get('/newsletter/test')).text == 'Test edition'

    try:
        asyncio.run(scenario())
        job = scheduler.get_job(f'newsletter-{newsletter_id}')
        assert job.args == (newsletter_id, 'on_cron')
    finally:
        scheduler.shutdown(wait=False)


def test_settings_modal_offers_existing_notifiers(app_db, app_config, monkeypatch):
    newsletter_id = newsletters.add_newsletter_config(agent_id=0)
    app_db.action("INSERT INTO notifiers (agent_id, agent_name, agent_label, friendly_name) "
                  "VALUES (10, 'email', 'Email', 'Weekly mailbox')")
    monkeypatch.setattr(webserve, 'TEMPLATE_LOOKUP', None)
    app = make_app(app_config, monkeypatch)

    async def get_modal():
        async with asgi_client(app) as browser:
            return await browser.get('/get_newsletter_config_modal', params={'newsletter_id': newsletter_id})

    modal = asyncio.run(get_modal())
    assert modal.status_code == 200
    assert 'Recently Added Newsletter Settings' in modal.text
    assert 'Weekly mailbox' in modal.text
