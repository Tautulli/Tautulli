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

import asyncio
import hashlib
import threading

import plexpy
from plexpy import database
from plexpy import helpers
from plexpy import logger
from plexpy import request


_PUSH_DISABLED = 'push-disabled'

_REVALIDATE_INTERVAL = 2  # seconds; the relay rate limits /v1/validate per client IP

TEMP_DEVICE_TOKENS = {}

_LAST_SEEN = {}
_LAST_SEEN_THROTTLE = 60  # seconds between last_seen writes per device


def relay_device_id(push_token):
    """
    Return the identifier the relay records and Tautulli Remote shows on its
    data dump page. The push token itself is blacklisted from the logs.
    """
    if not push_token or push_token == _PUSH_DISABLED:
        return 'none'
    return hashlib.sha256(push_token.encode()).hexdigest()[:16]


def set_temp_device_token(token=None, remove=False, add=False, success=False):
    global TEMP_DEVICE_TOKENS

    if token in TEMP_DEVICE_TOKENS and success:
        if isinstance(TEMP_DEVICE_TOKENS[token], threading.Timer):
            TEMP_DEVICE_TOKENS[token].cancel()
        TEMP_DEVICE_TOKENS[token] = True

    elif token in TEMP_DEVICE_TOKENS and remove:
        if isinstance(TEMP_DEVICE_TOKENS[token], threading.Timer):
            TEMP_DEVICE_TOKENS[token].cancel()
        del TEMP_DEVICE_TOKENS[token]

    elif token not in TEMP_DEVICE_TOKENS and add:
        invalidate_time = 5 * 60  # 5 minutes
        TEMP_DEVICE_TOKENS[token] = threading.Timer(invalidate_time, set_temp_device_token, args=[token, True])
        TEMP_DEVICE_TOKENS[token].start()
        logger._BLACKLIST_WORDS.add(token)


def get_temp_device_token(token=None):
    return TEMP_DEVICE_TOKENS.get(token)


def get_mobile_devices(device_id=None, device_token=None):
    where = where_id = where_token = ''
    args = []

    if device_id or device_token:
        where = "WHERE "
        if device_id:
            where_id += "device_id = ?"
            args.append(device_id)
        if device_token:
            where_token = "device_token = ?"
            args.append(device_token)
        where += " AND ".join([w for w in [where_id, where_token] if w])

    db = database.MonitorDatabase()
    result = db.select("SELECT * FROM mobile_devices %s" % where, args=args)

    return result


def get_mobile_device_by_token(device_token=None):
    if not device_token:
        return None

    return get_mobile_devices(device_token=device_token)


def add_mobile_device(device_id=None, device_name=None, device_token=None,
                      platform=None, version=None, friendly_name=None, push_token=None):
    db = database.MonitorDatabase()

    keys = {'device_id': device_id}
    values = {'device_name': device_name,
              'device_token': device_token,
              'platform': platform,
              'version': version,
              'push_token': push_token}

    if friendly_name:
        values['friendly_name'] = friendly_name

    try:
        with db.transaction():
            previous = db.select_single("SELECT push_token FROM mobile_devices WHERE device_id = ?", [device_id])
            if not push_token:
                values['official'] = 0
            elif push_token == _PUSH_DISABLED:
                values['official'] = 2
            elif previous.get('push_token') != push_token:
                values['official'] = -1
            result = db.upsert(table_name='mobile_devices', key_dict=keys, value_dict=values)
        blacklist_logger()
    except Exception as e:
        logger.exception("Tautulli MobileApp :: Failed to register mobile device in the database: %s." % e)
        return

    if result == 'insert':
        logger.info("Tautulli MobileApp :: Registered mobile device '%s' in the database." % device_name)
    else:
        logger.info("Tautulli MobileApp :: Re-registered mobile device '%s' in the database." % device_name)

    # A (re-)registered device must get a fresh last_seen even if the
    # same token wrote one within the throttle window
    _LAST_SEEN.pop(device_token, None)
    set_last_seen(device_token=device_token)
    return True


def get_mobile_device_config(mobile_device_id=None):
    if str(mobile_device_id).isdigit():
        mobile_device_id = int(mobile_device_id)
    else:
        logger.error("Tautulli MobileApp :: Unable to retrieve mobile device config: invalid mobile_device_id %s." % mobile_device_id)
        return None

    db = database.MonitorDatabase()
    result = db.select_single("SELECT * FROM mobile_devices WHERE id = ?",
                              args=[mobile_device_id])

    if result['push_token'] == _PUSH_DISABLED:
        result['push_token'] = ''

    result['relay_device_id'] = relay_device_id(result['push_token']) if result['push_token'] else ''

    return result


def set_mobile_device_config(mobile_device_id=None, **kwargs):
    if str(mobile_device_id).isdigit():
        mobile_device_id = int(mobile_device_id)
    else:
        logger.error("Tautulli MobileApp :: Unable to set existing mobile device: invalid mobile_device_id %s." % mobile_device_id)
        return False

    keys = {'id': mobile_device_id}
    values = {'friendly_name': kwargs.get('friendly_name', '')}

    db = database.MonitorDatabase()
    try:
        db.upsert(table_name='mobile_devices', key_dict=keys, value_dict=values)
        logger.info("Tautulli MobileApp :: Updated mobile device agent: mobile_device_id %s." % mobile_device_id)
        blacklist_logger()
        return True
    except Exception as e:
        logger.exception("Tautulli MobileApp :: Unable to update mobile device: %s." % e)
        return False


def delete_mobile_device(mobile_device_id=None, device_id=None):
    db = database.MonitorDatabase()

    if mobile_device_id:
        logger.info("Tautulli MobileApp :: Deleting mobile_device_id %s from the database." % mobile_device_id)
        result = db.action("DELETE FROM mobile_devices WHERE id = ?", args=[mobile_device_id])
        return True
    elif device_id:
        logger.info("Tautulli MobileApp :: Deleting device_id %s from the database." % device_id)
        result = db.action("DELETE FROM mobile_devices WHERE device_id = ?", args=[device_id])
        return True
    else:
        logger.warn("Tautulli MobileApp :: Unable to delete mobile device: no mobile_device_id or device_id provided.")
        return False


def _save_validation(device_id, push_token, official):
    db = database.MonitorDatabase()
    # A token may have been replaced during the relay request. An indeterminate
    # result also says nothing about a matching token already proven live.
    where = "WHERE device_id = ? AND push_token IS ?"
    if official == -1:
        where += " AND coalesce(official, 0) != 1"

    try:
        db.action(f"UPDATE mobile_devices SET official = ? {where}",
                  args=[official, device_id, push_token])
    except Exception as e:
        logger.warning("Tautulli MobileApp :: Failed to set official flag: %s.", e, exc_info=True)


def set_official_from_delivery(device, official):
    db = database.MonitorDatabase()
    try:
        # A late delivery result must not alter another registration's token.
        db.action("UPDATE mobile_devices SET official = ? WHERE device_id = ? AND push_token IS ? AND official IS NOT ?",
                  args=[official, device['device_id'], device['push_token'], official])
    except Exception as e:
        logger.warning("Tautulli MobileApp :: Failed to set official flag for device %s: %s.",
                       relay_device_id(device['push_token']), e, exc_info=True)


def set_last_seen(device_token=None):
    last_seen = helpers.timestamp()

    # Every authenticated mobile app API call updates last_seen; throttle
    # the write so read-only polling doesn't contend with activity
    # processing on every request
    if last_seen - _LAST_SEEN.get(device_token, 0) < _LAST_SEEN_THROTTLE:
        return
    _LAST_SEEN[device_token] = last_seen

    db = database.MonitorDatabase()

    try:
        result = db.action("UPDATE mobile_devices SET last_seen = ? WHERE device_token = ?",
                           args=[last_seen, device_token])
    except Exception as e:
        logger.warn("Tautulli MobileApp :: Failed to set last_seen time for device: %s." % e, exc_info=True)
        return


async def _validate_registration(jobs, device_id, push_token):
    device_label = relay_device_id(push_token)
    logger.info("Tautulli MobileApp :: Validating push token for device %s", device_label)

    url = f"{plexpy.CONFIG.REMOTE_APP_PUSH_URL.rstrip('/')}/v1/validate"
    # A 307 or 308 would re-post the push token to wherever Location points.
    response, error, _ = await request.request_response2_async(
        jobs.relay_validation_client, url, 'POST', auto_raise=False, json={'token': push_token},
        timeout=10, allow_redirects=False, verify=True,
    )

    official = -1
    if response is None:
        logger.warning("Tautulli MobileApp :: Failed to validate push token for device %s: %s.", device_label, error)
    else:
        logger.info("Tautulli MobileApp :: Push token validation for device %s returned status code %s",
                    device_label, response.status_code)
        if response.status_code == 200:
            official = 1
        elif response.status_code == 410:
            official = 0

    await jobs.run_database(_save_validation, device_id, push_token, official)


def validates_remotely(device):
    return bool(device['push_token']) and device['push_token'] != _PUSH_DISABLED


def submit_validation(device_id, push_token):
    jobs = plexpy._BACKGROUND_JOBS
    if jobs is None or not validates_remotely({'push_token': push_token}):
        return

    try:
        jobs.submit(_validate_registration(jobs, device_id, push_token),
                    key=(_validate_registration, device_id, push_token))
    except BlockingIOError:
        logger.warning("Tautulli MobileApp :: Push token validation could not be queued for device %s.",
                       relay_device_id(push_token))


async def revalidate_devices(jobs):
    # The relay rate limits validation by client IP. Healthy devices and
    # devices that opted out do not need a check.
    devices = await jobs.run_database(get_mobile_devices)
    pending = [device for device in devices if device['official'] != 1 and validates_remotely(device)]

    if pending:
        logger.info("Tautulli MobileApp :: Validating %s mobile device registration(s).", len(pending))

    for device in pending:
        await _validate_registration(jobs, device['device_id'], device['push_token'])
        await asyncio.sleep(_REVALIDATE_INTERVAL)


def blacklist_logger():
    devices = get_mobile_devices()
    for d in devices:
        logger.blacklist_config(d)
