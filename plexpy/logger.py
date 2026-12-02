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

import atexit
from concurrent.futures import Future, wait
from contextvars import copy_context
from copy import copy
from functools import partial
from logging import handlers
from queue import Queue

import logging
import os
import re
import sys
import threading
import traceback

import plexpy
from plexpy import helpers, users
from plexpy.config import _BLACKLIST_KEYS, _WHITELIST_KEYS


# These settings are for file logging only
FILENAME = "tautulli.log"
FILENAME_API = "tautulli_api.log"
FILENAME_PLEX_WEBSOCKET = "plex_websocket.log"
MAX_SIZE = 5000000  # 5 MB
MAX_FILES = 5

_BLACKLIST_WORDS = set()
_FILTER_USERNAMES = []

# Tautulli logger
logger = logging.getLogger("tautulli")
# Tautulli API logger
logger_api = logging.getLogger("tautulli_api")
# Tautulli websocket logger
logger_plex_websocket = logging.getLogger("plex_websocket")
logger_web = logging.getLogger("uvicorn")

_LOGGERS = (logger, logger_api, logger_plex_websocket, logger_web)
_DEPENDENCY_LOGGERS = tuple(logging.getLogger(name) for name in (
    'anyio', 'apscheduler', 'asyncio', 'httpcore', 'httpx', 'python_multipart', 'starlette', 'websockets',
))
_LOG_QUEUE_CAPACITY = 2048
_LOG_CONTROL_TIMEOUT = 2
_RECONFIGURE = object()
_configure_lock = threading.Lock()
_delivery = None
_attached_outputs = {}
_dependency_propagation = {}


def blacklist_config(config):
    blacklist = set()
    blacklist_keys = ['HOOK', 'APIKEY', 'KEY', 'PASSWORD', 'TOKEN']

    for key, value in config.items():
        if isinstance(value, str) and len(value.strip()) > 5 and \
            key.upper() not in _WHITELIST_KEYS and (key.upper() in blacklist_keys or
                                                    any(bk in key.upper() for bk in _BLACKLIST_KEYS)):
            blacklist.add(value.strip())

    _BLACKLIST_WORDS.update(blacklist)


def filter_usernames(new_users=None):
    global _FILTER_USERNAMES

    if new_users is None:
        new_users = [user['username'] for user in users.Users().get_users(include_deleted=True)]

    for username in new_users:
        if username.lower() not in ('local', 'guest') and len(username) > 3 and username not in _FILTER_USERNAMES:
            _FILTER_USERNAMES.append(username)

    _FILTER_USERNAMES = sorted(_FILTER_USERNAMES, key=len, reverse=True)


class LogLevelFilter(logging.Filter):
    def __init__(self, max_level):
        super(LogLevelFilter, self).__init__()

        self.max_level = max_level

    def filter(self, record):
        return record.levelno <= self.max_level


class NoThreadFilter(logging.Filter):
    """
    Log filter for the current thread
    """
    def __init__(self, threadName):
        super(NoThreadFilter, self).__init__()
        
        self.threadName = threadName

    def filter(self, record):
        return not record.threadName == self.threadName


# Taken from Hellowlol/HTPC-Manager
class BlacklistFilter(logging.Filter):
    """
    Log filter for blacklisted tokens and passwords
    """
    def filter(self, record):
        if not plexpy.CONFIG.LOG_BLACKLIST:
            return True

        for item in _BLACKLIST_WORDS.copy():
            try:
                if item in record.msg:
                    record.msg = record.msg.replace(item, 16 * '*')

                args = []
                for arg in record.args:
                    try:
                        arg_str = str(arg)
                        if item in arg_str:
                            arg_str = arg_str.replace(item, 16 * '*')
                            arg = arg_str
                    except:
                        pass
                    args.append(arg)
                record.args = tuple(args)
            except:
                pass

        return True


class UsernameFilter(logging.Filter):
    """
    Log filter for usernames
    """
    def filter(self, record):
        if not plexpy.CONFIG.LOG_BLACKLIST_USERNAMES:
            return True

        if not plexpy._INITIALIZED:
            return True

        for username in _FILTER_USERNAMES:
            try:
                record.msg = self.replace(record.msg, username)

                args = []
                for arg in record.args:
                    if isinstance(arg, str):
                        arg = self.replace(arg, username)
                    args.append(arg)
                record.args = tuple(args)
            except:
                pass

        return True

    @staticmethod
    def replace(text, match):
        mask = match[:2] + 8 * '*' + match[-1]
        return re.sub(re.escape(match), mask, text, flags=re.IGNORECASE)


class RegexFilter(logging.Filter):
    """
    Base class for regex log filter
    """
    REGEX = re.compile(r'')

    def filter(self, record):
        if not plexpy.CONFIG.LOG_BLACKLIST:
            return True

        try:
            matches = self.REGEX.findall(record.msg)
            for match in matches:
                record.msg = self.replace(record.msg, match)

            args = []
            for arg in record.args:
                try:
                    arg_str = str(arg)
                    matches = self.REGEX.findall(arg_str)
                    if matches:
                        for match in matches:
                            arg_str = self.replace(arg_str, match)
                        arg = arg_str
                except:
                    pass
                args.append(arg)
            record.args = tuple(args)
        except:
            pass

        return True

    def replace(self, text, match):
        return text


class PublicIPFilter(RegexFilter):
    """
    Log filter for public IP addresses
    """
    REGEX = re.compile(
        r'(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)[.]){3}'
        r'(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)'
        r'(?!\d*-[a-z0-9]{6})'
    )

    def replace(self, text, ip):
        if helpers.is_public_ip(ip):
            return text.replace(ip, '.'.join(['***'] * 4))
        return text

    def filter(self, record):
        # A record with a keep_ip extra keeps its client IP.
        if getattr(record, 'keep_ip', False):
            return True
        return super().filter(record)


class PlexDirectIPFilter(RegexFilter):
    """
    Log filter for IP addresses in plex.direct URL
    """
    REGEX = re.compile(
        r'(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)[-]){3}'
        r'(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)'
        r'(?!\d*-[a-z0-9]{6})'
        r'(?=\.[a-z0-9]+\.plex\.direct)'
    )

    def replace(self, text, ip):
        if helpers.is_public_ip(ip.replace('-', '.')):
            return text.replace(ip, '-'.join(['***'] * 4))
        return text


class EmailFilter(RegexFilter):
    """
    Log filter for email addresses
    """
    REGEX = re.compile(
        r'([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)',
        re.IGNORECASE
    )

    def replace(self, text, email):
        email_parts = email.partition('@')
        mask = email_parts[0][:2] + 8 * '*' + email_parts[0][-1] + email_parts[1] + 8 * '*'
        return text.replace(email, mask)


class PlexTokenFilter(RegexFilter):
    """
    Log filter for X-Plex-Token
    """
    REGEX = re.compile(
        r'X-Plex-Token(?:=|%3D)([a-zA-Z0-9\-_]+)'
    )

    def replace(self, text, token):
        return text.replace(token, 16 * '*')


_PRIVACY_FILTERS = (
    BlacklistFilter(), PublicIPFilter(), PlexDirectIPFilter(), EmailFilter(),
    UsernameFilter(), PlexTokenFilter(),
)


def _configured_outputs(console, log_dir):
    outputs = {app_logger.name: [] for app_logger in _LOGGERS}
    # Setup file logger
    if log_dir:
        file_formatter = logging.Formatter('%(asctime)s - %(levelname)-7s :: %(threadName)s : %(message)s', '%Y-%m-%d %H:%M:%S')

        # Main Tautulli logger
        filename = os.path.join(log_dir, FILENAME)
        file_handler = handlers.RotatingFileHandler(filename, maxBytes=MAX_SIZE, backupCount=MAX_FILES, encoding='utf-8')
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(file_formatter)

        outputs[logger.name].append(file_handler)
        outputs[logger_web.name].append(file_handler)

        # Tautulli API logger
        filename = os.path.join(log_dir, FILENAME_API)
        file_handler = handlers.RotatingFileHandler(filename, maxBytes=MAX_SIZE, backupCount=MAX_FILES, encoding='utf-8')
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(file_formatter)

        outputs[logger_api.name].append(file_handler)

        # Tautulli websocket logger
        filename = os.path.join(log_dir, FILENAME_PLEX_WEBSOCKET)
        file_handler = handlers.RotatingFileHandler(filename, maxBytes=MAX_SIZE, backupCount=MAX_FILES, encoding='utf-8')
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(file_formatter)

        outputs[logger_plex_websocket.name].append(file_handler)

    # Setup console logger
    if console:
        console_formatter = logging.Formatter('%(asctime)s - %(levelname)s :: %(threadName)s : %(message)s', '%Y-%m-%d %H:%M:%S')

        stdout_handler = logging.StreamHandler(sys.stdout)
        stdout_handler.setFormatter(console_formatter)
        stdout_handler.setLevel(logging.DEBUG)
        stdout_handler.addFilter(LogLevelFilter(logging.INFO))

        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setFormatter(console_formatter)
        stderr_handler.setLevel(logging.WARNING)

        outputs[logger.name].append(stdout_handler)
        outputs[logger.name].append(stderr_handler)
        outputs[logger_web.name].append(stdout_handler)
        outputs[logger_web.name].append(stderr_handler)

    return outputs


def _close_outputs(outputs):
    for handler in {handler for group in outputs.values() for handler in group}:
        if isinstance(handler, logging.StreamHandler):
            handler.flush()
        handler.close()


def _attach_outputs(outputs):
    global _attached_outputs
    for app_logger in _LOGGERS + _DEPENDENCY_LOGGERS:
        # Handlers attached by other consumers are outside our lifecycle.
        owned = _attached_outputs.get(app_logger.name, ())
        app_logger.handlers = [handler for handler in app_logger.handlers if handler not in owned]
        app_logger.handlers.extend(outputs.get(app_logger.name, ()))
    _attached_outputs = outputs


class _LogDelivery(handlers.QueueHandler):
    def __init__(self, outputs):
        self._capacity = _LOG_QUEUE_CAPACITY
        # Keep a slot for each control message even when record admission is full.
        super().__init__(Queue(maxsize=self._capacity + 2))
        self._outputs = outputs
        self._pending_configuration = None
        self._accepting = True
        self._writer = threading.Thread(target=self._write, name='Tautulli log writer', daemon=True)
        self._writer.start()

    def emit(self, record):
        if self._accepting and self.queue.qsize() < self._capacity:
            super().emit(record)

    def prepare(self, record):
        # Loggers and other handlers can still use the original record.
        # The writer resolves deferred messages and looks up traceback source.
        return partial(copy_context().run, self._format_record, copy(record))

    def _format_record(self, record):
        prepared = super().prepare(record)
        if not plexpy.DEV and plexpy.CONFIG:
            for masker in _PRIVACY_FILTERS:
                masker.filter(prepared)
        return prepared

    def handleError(self, record):
        # Error reporting here would write to stderr from the producer again.
        pass

    def reconfigure(self, console, log_dir):
        configured = Future()
        with self.lock:
            if not self._accepting:
                return
            if self._pending_configuration is None:
                self.queue.put_nowait(_RECONFIGURE)
            else:
                # Reuse the queued marker for the latest settings while output is stalled.
                self._pending_configuration[2].set_result(None)
            self._pending_configuration = (console, log_dir, configured)

        if wait((configured,), timeout=_LOG_CONTROL_TIMEOUT).done:
            configured.result()

    def _write(self):
        try:
            while (entry := self.queue.get()) is not None:
                if entry is _RECONFIGURE:
                    self._replace_outputs()
                    continue

                try:
                    entry = entry()
                except Exception:
                    # A malformed message must neither kill the writer nor
                    # send the original, potentially unmasked record.
                    del entry
                    continue

                outputs = self._outputs.get(entry.name.partition('.')[0], self._outputs[logger.name])
                if not outputs and logging.lastResort:
                    outputs = (logging.lastResort,)
                for handler in outputs:
                    if entry.levelno >= handler.level:
                        try:
                            handler.handle(entry)
                        except Exception:
                            handler.handleError(entry)
        finally:
            _close_outputs(self._outputs)

    def _replace_outputs(self):
        with self.lock:
            console, log_dir, configured = self._pending_configuration
            self._pending_configuration = None

        try:
            _close_outputs(self._outputs)
            self._outputs = {app_logger.name: [] for app_logger in _LOGGERS}
            self._outputs = _configured_outputs(console, log_dir)
        except Exception as exc:
            configured.set_exception(exc)
        else:
            configured.set_result(None)

    def stop(self):
        with self.lock:
            if self._accepting:
                self._accepting = False
                self.queue.put_nowait(None)
        self._writer.join(timeout=_LOG_CONTROL_TIMEOUT)
        return not self._writer.is_alive()


def start_async():
    """Move managed log delivery to a writer thread after daemonization."""
    global _delivery

    with _configure_lock:
        if _delivery is not None:
            return

        outputs = {app_logger.name: _attached_outputs.get(app_logger.name, ()) for app_logger in _LOGGERS}
        for handler in {handler for group in outputs.values() for handler in group}:
            for masker in _PRIVACY_FILTERS:
                handler.removeFilter(masker)

        _delivery = _LogDelivery(outputs)
        _attach_outputs({app_logger.name: [_delivery] for app_logger in _LOGGERS + _DEPENDENCY_LOGGERS})
        for dependency in _DEPENDENCY_LOGGERS:
            _dependency_propagation[dependency] = dependency.propagate
            dependency.propagate = False


def initLogger(console=False, log_dir=False, verbose=False):
    """Configure the destinations and verbosity for the application loggers."""
    with _configure_lock:
        delivery = _delivery
        if delivery is None:
            _close_outputs(_attached_outputs)
            outputs = _configured_outputs(console, log_dir)
            if not plexpy.DEV and plexpy.CONFIG:
                for handler in {handler for group in outputs.values() for handler in group}:
                    for masker in _PRIVACY_FILTERS:
                        handler.addFilter(masker)

            _attach_outputs(outputs)

        for app_logger in _LOGGERS:
            app_logger.propagate = False
            app_logger.setLevel(logging.DEBUG if verbose else logging.INFO)

    if delivery is not None:
        delivery.reconfigure(console, log_dir)

    initHooks()


def initHooks(global_exceptions=True, thread_exceptions=True, pass_original=True):
    """
    This method installs exception catching mechanisms. Any exception caught
    will pass through the exception hook, and will be logged to the logger as
    an error. Additionally, a traceback is provided.

    This is very useful for crashing threads and any other bugs, that may not
    be exposed when running as daemon.

    The default exception hook is still considered, if pass_original is True.
    """

    def excepthook(*exception_info):
        # We should always catch this to prevent loops!
        try:
            message = "".join(traceback.format_exception(*exception_info))
            logger.error("Uncaught exception: %s", message)
        except:
            pass

        # Original excepthook
        if pass_original:
            sys.__excepthook__(*exception_info)

    # Global exception hook
    if global_exceptions:
        sys.excepthook = excepthook

    # Thread exception hook
    if thread_exceptions:
        old_init = threading.Thread.__init__

        def new_init(self, *args, **kwargs):
            old_init(self, *args, **kwargs)
            old_run = self.run

            def new_run(*args, **kwargs):
                try:
                    old_run(*args, **kwargs)
                except (KeyboardInterrupt, SystemExit):
                    raise
                except:
                    excepthook(*sys.exc_info())
            self.run = new_run

        # Monkey patch the run() by monkey patching the __init__ method
        threading.Thread.__init__ = new_init


def _stop_delivery():
    global _delivery

    with _configure_lock:
        delivery = _delivery
    if delivery is None:
        return True
    if not delivery.stop():
        return False
    with _configure_lock:
        if _delivery is delivery:
            _delivery = None
            _attach_outputs({})
            for dependency, propagate in _dependency_propagation.items():
                dependency.propagate = propagate
            _dependency_propagation.clear()
    return True


def shutdown():
    if _stop_delivery():
        logging.shutdown()


# The standard hook acquires every sink's lock, which may still be held by
# an OS-blocked writer after the supervisor's drain budget expires.
atexit.unregister(logging.shutdown)
atexit.register(shutdown)


# Expose logger methods
# Main Tautulli logger
info = logger.info
warn = logger.warning
error = logger.error
debug = logger.debug
warning = logger.warning
exception = logger.exception

# Tautulli API logger
api_info = logger_api.info
api_warn = logger_api.warning
api_error = logger_api.error
api_debug = logger_api.debug
api_warning = logger_api.warning
api_exception = logger_api.exception

# Tautulli websocket logger
websocket_info = logger_plex_websocket.info
websocket_warn = logger_plex_websocket.warning
websocket_error = logger_plex_websocket.error
websocket_debug = logger_plex_websocket.debug
websocket_warning = logger_plex_websocket.warning
websocket_exception = logger_plex_websocket.exception
