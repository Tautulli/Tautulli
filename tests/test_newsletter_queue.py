"""Scheduled newsletters have a separate, finite queue."""

import asyncio
from threading import Event

import plexpy
from plexpy import newsletter_handler
from plexpy.background import BackgroundJobs
from plexpy.notification_handler import NotificationQueue


def test_full_newsletter_queue_keeps_admitted_items_and_leaves_notifications_alone(monkeypatch):
    notify_queue = NotificationQueue(maxsize=1)
    newsletter_queue = NotificationQueue(maxsize=1)
    monkeypatch.setattr(plexpy, 'NOTIFY_QUEUE', notify_queue)
    monkeypatch.setattr(newsletter_handler, 'NEWSLETTER_QUEUE', newsletter_queue)

    assert newsletter_handler.add_newsletter_each(newsletter_id=7, notify_action='on_cron')
    assert newsletter_handler.add_newsletter_each(newsletter_id=8, notify_action='test') is False

    assert notify_queue.empty()
    assert newsletter_queue.get_nowait() == {'newsletter_id': 7, 'notify_action': 'on_cron'}
    assert newsletter_queue.empty()


def test_newsletter_worker_survives_a_failed_send(monkeypatch):
    newsletter_queue = NotificationQueue(maxsize=2)
    monkeypatch.setattr(newsletter_handler, 'NEWSLETTER_QUEUE', newsletter_queue)
    sent = []
    done = Event()

    async def notify(*args, newsletter_id=None, **kwargs):
        sent.append(newsletter_id)
        if len(sent) == 1:
            raise RuntimeError('render failed')
        done.set()

    monkeypatch.setattr(newsletter_handler, 'notify', notify)
    jobs = BackgroundJobs()
    try:
        newsletter_handler.start_jobs(jobs)
        assert newsletter_handler.add_newsletter_each(newsletter_id=1, notify_action='on_cron')
        assert newsletter_handler.add_newsletter_each(newsletter_id=2, notify_action='on_cron')
        assert done.wait(timeout=3)
        assert sent == [1, 2]
    finally:
        jobs.close()


def test_newsletter_worker_cancels_inflight_delivery_on_shutdown(monkeypatch):
    newsletter_queue = NotificationQueue(maxsize=1)
    monkeypatch.setattr(newsletter_handler, 'NEWSLETTER_QUEUE', newsletter_queue)
    started = Event()
    cancelled = Event()

    async def notify(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(newsletter_handler, 'notify', notify)
    jobs = BackgroundJobs()
    try:
        newsletter_handler.start_jobs(jobs)
        assert newsletter_handler.add_newsletter_each(newsletter_id=7, notify_action='on_cron')
        assert started.wait(timeout=3)
    finally:
        jobs.close()

    assert cancelled.is_set()
