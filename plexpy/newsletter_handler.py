# -*- coding: utf-8 -*-

#  This file is part of Tautulli.
#
#  Tautulli is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Tautulli is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Tautulli.  If not, see <http://www.gnu.org/licenses/>.

from functools import partial
from io import open
import os
from queue import Full
import shlex

from anyio import CapacityLimiter, to_thread
from apscheduler.triggers.cron import CronTrigger
import email.utils

import plexpy
from plexpy import database
from plexpy import helpers
from plexpy import logger
from plexpy import newsletters
from plexpy.async_http import AsyncHTTPClient
from plexpy.notification_handler import NotificationQueue


NEWSLETTER_SCHED = None
NEWSLETTER_QUEUE = NotificationQueue(maxsize=32)


async def _process_queue(queue, jobs):
    local_capacity = CapacityLimiter(1)
    legacy_capacity = CapacityLimiter(1)

    async def run_files(operation, /, *args, **kwargs):
        return await to_thread.run_sync(partial(operation, *args, **kwargs), limiter=local_capacity)

    async def run_legacy(operation, /, *args, **kwargs):
        return await to_thread.run_sync(partial(operation, *args, **kwargs), limiter=legacy_capacity)

    integration_client = AsyncHTTPClient(max_connections=1)
    try:
        with queue.receive() as get:
            while True:
                params = await get()
                try:
                    await notify(jobs.plex_client, integration_client, jobs.run_database, run_files, run_legacy,
                                 **params)
                except Exception:
                    logger.exception("Tautulli NewsletterHandler :: Newsletter delivery failed")
                finally:
                    queue.task_done()
    finally:
        await integration_client.aclose()


def start_jobs(jobs):
    jobs.submit(_process_queue(NEWSLETTER_QUEUE, jobs))


def add_newsletter_each(newsletter_id=None, notify_action=None, **kwargs):
    if not notify_action:
        logger.warn("Tautulli NewsletterHandler :: Notify called but no action received.")
        return

    params = dict(newsletter_id=newsletter_id, notify_action=notify_action, **kwargs)
    try:
        NEWSLETTER_QUEUE.put_nowait(params)
    except Full:
        logger.warning("Tautulli NewsletterHandler :: Newsletter queue is full.")
        return False
    return True


def schedule_newsletters(newsletter_id=None):
    newsletters_list = newsletters.get_newsletters(newsletter_id=newsletter_id)

    for newsletter in newsletters_list:
        newsletter_job_name = '{} (newsletter_id {})'.format(newsletter['agent_label'], newsletter['id'])

        if newsletter['active']:
            schedule_newsletter_job('newsletter-{}'.format(newsletter['id']), name=newsletter_job_name,
                                    func=add_newsletter_each, args=[newsletter['id'], 'on_cron'], cron=newsletter['cron'])
        else:
            schedule_newsletter_job('newsletter-{}'.format(newsletter['id']), name=newsletter_job_name,
                                    remove_job=True)


def schedule_newsletter_job(newsletter_job_id, name='', func=None, remove_job=False, args=None, cron=None):
    if cron:
        values = shlex.split(cron)
        # apscheduler day_of_week uses 0-6 = mon-sun
        values[4] = str((int(values[4]) - 1) % 7) if values[4].isdigit() else values[4]

    if NEWSLETTER_SCHED.get_job(newsletter_job_id):
        if remove_job:
            NEWSLETTER_SCHED.remove_job(newsletter_job_id)
            logger.info("Tautulli NewsletterHandler :: Removed scheduled newsletter: %s" % name)
        else:
            try:
                NEWSLETTER_SCHED.reschedule_job(
                    newsletter_job_id, args=args, trigger=CronTrigger(
                        minute=values[0], hour=values[1], day=values[2], month=values[3], day_of_week=values[4],
                        timezone=plexpy.SYS_TIMEZONE
                    )
                )
                logger.info("Tautulli NewsletterHandler :: Re-scheduled newsletter: %s" % name)
            except ValueError as e:
                logger.error("Tautulli NewsletterHandler :: Failed to re-schedule newsletter: %s" % e)
    elif not remove_job:
        try:
            NEWSLETTER_SCHED.add_job(
                func, args=args, id=newsletter_job_id, trigger=CronTrigger(
                    minute=values[0], hour=values[1], day=values[2], month=values[3], day_of_week=values[4],
                    timezone=plexpy.SYS_TIMEZONE
                ),
                misfire_grace_time=None
            )
            logger.info("Tautulli NewsletterHandler :: Scheduled newsletter: %s" % name)
        except ValueError as e:
            logger.error("Tautulli NewsletterHandler :: Failed to schedule newsletter: %s" % e)


async def notify(plex_client, integration_client, run_database, run_files, run_legacy,
                 newsletter_id=None, notify_action=None, **kwargs):
    logger.info("Tautulli NewsletterHandler :: Preparing newsletter for newsletter_id %s." % newsletter_id)

    newsletter_config = await run_database(
        newsletters.get_newsletter_config, newsletter_id=newsletter_id, load_config_options=False
    )

    if not newsletter_config:
        logger.error("Tautulli NewsletterHandler :: Unable to prepare newsletter: no config found for newsletter_id %s." % newsletter_id)
        return

    if notify_action in ('test', 'api'):
        subject = kwargs.pop('subject', None) or newsletter_config['subject']
        body = kwargs.pop('body', None) or newsletter_config['body']
        message = kwargs.pop('message', None) or newsletter_config['message']
    else:
        subject = newsletter_config['subject']
        body = newsletter_config['body']
        message = newsletter_config['message']

    email_msg_id = await run_legacy(email.utils.make_msgid)
    email_reply_msg_id = await run_database(
        get_last_newsletter_email_msg_id, newsletter_id=newsletter_id, notify_action=notify_action
    )

    newsletter_agent = await run_database(
        newsletters.get_agent_class, agent_id=newsletter_config['agent_id'],
        config=newsletter_config['config'], email_config=newsletter_config['email_config'],
        newsletter_id=newsletter_id, newsletter_id_name=newsletter_config['id_name'],
        subject=subject, body=body, message=message,
        email_msg_id=email_msg_id, email_reply_msg_id=email_reply_msg_id
    )
    await newsletter_agent.prepare(plex_client, integration_client, run_database, run_files, run_legacy)

    # Set the newsletter state in the db
    newsletter_log_id = await run_database(
        set_notify_state, newsletter=newsletter_config, notify_action=notify_action,
        subject=newsletter_agent.subject_formatted, body=newsletter_agent.body_formatted,
        message=newsletter_agent.message_formatted, filename=newsletter_agent.filename_formatted,
        start_date=newsletter_agent.start_date.format('YYYY-MM-DD'),
        end_date=newsletter_agent.end_date.format('YYYY-MM-DD'),
        start_time=newsletter_agent.start_time, end_time=newsletter_agent.end_time,
        newsletter_uuid=newsletter_agent.uuid, email_msg_id=email_msg_id
    )

    success = await newsletter_agent.send(
        integration_client, run_database, run_files, run_legacy, notify_action, newsletter_log_id
    )

    if success:
        await run_database(set_notify_success, newsletter_log_id)
        logger.info("Tautulli NewsletterHandler :: Newsletter sent for newsletter_id %s." % newsletter_id)
        return True


def set_notify_state(newsletter, notify_action, subject, body, message, filename,
                     start_date, end_date, start_time, end_time, newsletter_uuid, email_msg_id):

    if newsletter and notify_action:
        db = database.MonitorDatabase()

        values = {'timestamp': helpers.timestamp(),
                  'uuid': newsletter_uuid,
                  'newsletter_id': newsletter['id'],
                  'agent_id': newsletter['agent_id'],
                  'agent_name': newsletter['agent_name'],
                  'notify_action': notify_action,
                  'subject_text': subject,
                  'body_text': body,
                  'message_text': message,
                  'start_date': start_date,
                  'end_date': end_date,
                  'start_time': start_time,
                  'end_time': end_time,
                  'email_msg_id': email_msg_id,
                  'filename': filename}

        return db.insert(table_name='newsletter_log', value_dict=values)
    else:
        logger.error("Tautulli NewsletterHandler :: Unable to set notify state.")


def set_notify_success(newsletter_log_id):
    db = database.MonitorDatabase()
    db.action("UPDATE newsletter_log SET success = 1 WHERE id = ?", [newsletter_log_id])


def get_last_newsletter_email_msg_id(newsletter_id, notify_action):
    db = database.MonitorDatabase()

    result = db.select_single("SELECT email_msg_id FROM newsletter_log "
                              "WHERE newsletter_id = ? AND notify_action = ? AND success = 1 "
                              "ORDER BY timestamp DESC LIMIT 1", [newsletter_id, notify_action])

    if result:
        return result['email_msg_id']


async def get_newsletter(run_database, run_files, /, newsletter_uuid=None, newsletter_id_name=None):
    record = await run_database(_find_newsletter, newsletter_uuid, newsletter_id_name)
    if record:
        return await run_files(_read_newsletter, record)


def _find_newsletter(newsletter_uuid, newsletter_id_name):
    db = database.MonitorDatabase()

    if newsletter_uuid:
        return db.select_single("SELECT start_date, end_date, uuid, filename FROM newsletter_log "
                                "WHERE uuid = ?", [newsletter_uuid])
    if newsletter_id_name:
        return db.select_single("SELECT start_date, end_date, uuid, filename FROM newsletter_log "
                                "JOIN newsletters ON newsletters.id = newsletter_log.newsletter_id "
                                "WHERE id_name = ? AND notify_action != 'test' "
                                "ORDER BY timestamp DESC LIMIT 1", [newsletter_id_name])


def _read_newsletter(record):
    newsletter_uuid = record['uuid']
    filename = record['filename']
    if not filename:
        start = record['start_date'].replace('-', '')
        end = record['end_date'].replace('-', '')
        filename = f'newsletter_{start}-{end}_{newsletter_uuid}.html'

    # Stored filenames select a file directly inside the newsletter directory.
    if filename != os.path.basename(filename) or filename in ('.', '..'):
        logger.warning("Tautulli NewsletterHandler :: Newsletter file '%s' is missing.", filename)
        return

    folder = plexpy.CONFIG.NEWSLETTER_DIR or os.path.join(plexpy.DATA_DIR, 'newsletters')
    try:
        with open(os.path.join(folder, filename), 'r', encoding='utf-8') as source:
            return source.read()
    except FileNotFoundError:
        logger.warning("Tautulli NewsletterHandler :: Newsletter file '%s' is missing.", filename)
    except OSError as error:
        logger.error("Tautulli NewsletterHandler :: Failed to retrieve newsletter '%s': %s", newsletter_uuid, error)
