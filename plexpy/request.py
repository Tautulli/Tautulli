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

import collections
from collections.abc import Mapping
from contextlib import suppress
from functools import partial
from http.cookiejar import DefaultCookiePolicy
import ssl
from urllib.parse import urlencode
from xml.dom import minidom

from anyio import CapacityLimiter, to_thread
from anyio.lowlevel import RunVar
from bs4 import BeautifulSoup
import httpx
import requests
from requests.packages import urllib3

import plexpy
from plexpy import lock
from plexpy import logger
from plexpy.executor import WorkAdmission, WorkerBusy


# Dictionary with last request times, for rate limiting.
last_requests = collections.defaultdict(int)
fake_lock = lock.FakeLock()

# Shared session so repeated requests to the same host reuse the TCP/TLS
# connection instead of paying a fresh handshake per call. Cookie storage
# is disabled: the session is shared by unrelated notifier/newsletter/
# versioncheck calls (previously each used a fresh request), and the
# cookie jar is not safe for concurrent mutation anyway.
_session = requests.Session()
_session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))

# Default (connect, read) timeout so a hung remote endpoint cannot block
# a worker thread forever; callers may override via kwargs
DEFAULT_TIMEOUT = (10, 60)
_RESPONSE_WORKERS = 8
_RESPONSE_PENDING = 24
_DECODE_BODY_BUDGET = 64 * 1024 * 1024
_response_workers = RunVar('http_response_workers')


async def decode_response(decode, /, *args, body_size=0, http_response=None, **kwargs):
    # Keep upstream decoding independent of filesystem and rendering work.
    # Interactive and background loops own separate worker budgets.
    workers = _response_workers.get(None)
    if workers is None:
        workers = (CapacityLimiter(_RESPONSE_WORKERS), WorkAdmission(_RESPONSE_WORKERS + _RESPONSE_PENDING),
                   WorkAdmission(_DECODE_BODY_BUDGET))
        _response_workers.set(workers)
    limiter, admission, body_budget = workers
    # Each waiting decode can hold an entire HTTP body after the connection
    # has been returned to its pool, including redirects and auth challenges.
    if http_response is not None:
        body_size += len(http_response.content) + sum(len(previous.content) for previous in http_response.history)
    with admission.admit(), body_budget.admit(max(1, body_size)):
        return await to_thread.run_sync(partial(decode, *args, **kwargs), limiter=limiter)


def request_response(url, method="get", auto_raise=True,
                     whitelist_status_code=None, lock=fake_lock, **kwargs):
    """
    Convenient wrapper for `requests.get', which will capture the exceptions
    and log them. On success, the Response object is returned. In case of a
    exception, None is returned.

    Additionally, there is support for rate limiting. To use this feature,
    supply a tuple of (lock, request_limit). The lock is used to make sure no
    other request with the same lock is executed. The request limit is the
    minimal time between two requests (and so 1/request_limit is the number of
    requests per seconds).
    """

    # Convert whitelist_status_code to a list if needed
    if whitelist_status_code and type(whitelist_status_code) != list:
        whitelist_status_code = [whitelist_status_code]

    # Disable verification of SSL certificates if requested. Note: this could
    # pose a security issue!
    kwargs["verify"] = bool(plexpy.CONFIG.VERIFY_SSL_CERT)
    if not kwargs['verify']:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)

    # Map method to the session.XXX method. This is a simple hack, but it
    # allows requests to apply more magic per method. See lib/requests/api.py.
    request_method = getattr(_session, method.lower())

    try:
        # Request URL and wait for response
        with lock:
            logger.debug(
                "Requesting URL via %s method: %s", method.upper(), url)
            response = request_method(url, **kwargs)

        # If status code != OK, then raise exception, except if the status code
        # is white listed.
        if whitelist_status_code and auto_raise:
            if response.status_code not in whitelist_status_code:
                try:
                    response.raise_for_status()
                except:
                    logger.debug(
                        "Response status code %d is not white "
                        "listed, raised exception", response.status_code)
                    raise
        elif auto_raise:
            response.raise_for_status()

        return response
    except requests.exceptions.SSLError as e:
        if kwargs["verify"]:
            logger.error(
                "Unable to connect to remote host because of a SSL error. "
                "It is likely that your system cannot verify the validity"
                "of the certificate. The remote certificate is either "
                "self-signed, or the remote server uses SNI. See the docs for "
                "more information on this topic.")
        else:
            logger.error(
                "SSL error raised during connection, with certificate "
                "verification turned off: %s", e)
    except requests.ConnectionError:
        logger.error(
            "Unable to connect to remote host. Check if the remote "
            "host is up and running.")
    except requests.Timeout:
        logger.error(
            "Request timed out. The remote host did not respond timely.")
    except requests.HTTPError as e:
        if e.response is not None:
            if e.response.status_code >= 500:
                cause = "remote server error"
            elif e.response.status_code >= 400:
                cause = "local client error"
            else:
                # I don't think we will end up here, but for completeness
                cause = "unknown"

            logger.error(
                "Request raise HTTP error with status code %d (%s).",
                e.response.status_code, cause)

            # Debug response
            if plexpy.VERBOSE:
                server_message(e.response)
        else:
            logger.error("Request raised HTTP error.")
    except requests.RequestException as e:
        logger.error("Request raised exception: %s", e)


def request_response2(url, method="get", auto_raise=True,
                      whitelist_status_code=None, lock=fake_lock, **kwargs):
    """
    Convenient wrapper for `requests.get', which will capture the exceptions
    and log them. On success, the Response object is returned. In case of a
    exception, None is returned.

    Additionally, there is support for rate limiting. To use this feature,
    supply a tuple of (lock, request_limit). The lock is used to make sure no
    other request with the same lock is executed. The request limit is the
    minimal time between two requests (and so 1/request_limit is the number of
    requests per seconds).
    """

    # Convert whitelist_status_code to a list if needed
    if whitelist_status_code and type(whitelist_status_code) != list:
        whitelist_status_code = [whitelist_status_code]

    # Disable verification of SSL certificates if requested. Note: this could
    # pose a security issue!
    # A caller can pass verify to require it for a single request regardless.
    kwargs.setdefault('verify', bool(plexpy.CONFIG.VERIFY_SSL_CERT))
    if not kwargs['verify']:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    kwargs.setdefault('timeout', DEFAULT_TIMEOUT)

    # Map method to the session.XXX method. This is a simple hack, but it
    # allows requests to apply more magic per method. See lib/requests/api.py.
    request_method = getattr(_session, method.lower())

    response = None
    err_msg = req_msg = None

    try:
        with lock:
            response = request_method(url, **kwargs)

        # If status code != OK, then raise exception, except if the status code
        # is white listed.
        if whitelist_status_code and auto_raise:
            if response.status_code not in whitelist_status_code:
                try:
                    response.raise_for_status()
                except:
                    raise
        elif auto_raise:
            response.raise_for_status()

    except requests.exceptions.SSLError as e:
        if kwargs["verify"]:
            err_msg = "Unable to connect to remote host because of a SSL error."
        else:
            err_msg = "Unable to connect to remote host because of a SSL error, " \
                "with certificate verification turned off: {}".format(e)

    except requests.ConnectionError:
        err_msg = "Unable to connect to remote host. Check if the remote host is up and running."

    except requests.Timeout:
        err_msg = "Request to the remote host timed out."

    except requests.HTTPError as e:
        if e.response is not None:
            err_msg = _response_error(e.response.status_code, e.response.reason)

            if plexpy.VERBOSE:
                req_msg = server_message(e.response, return_msg=True)

        else:
            err_msg = "Request raised a HTTP error: Unknown response."

    except requests.RequestException as e:
        err_msg = "Request raised an exception: {}".format(e)

    return response, err_msg, req_msg


def _response_error(status_code, reason):
    if status_code < 400:
        return "Request raised a HTTP error: Unknown HTTP error."
    cause = "remote server error" if status_code >= 500 else "local client error"
    return f"Request raised a HTTP error: [{status_code}] {reason} ({cause})."


def _encode_parameters(values):
    if isinstance(values, bytes):
        return values
    if isinstance(values, str):
        return values.encode('utf-8')

    pairs = []
    for key, value in values.items() if isinstance(values, Mapping) else values:
        items = value if isinstance(value, (tuple, list)) else (value,)
        pairs.extend((key, item) for item in items if item is not None)
    return urlencode(pairs).encode('ascii')


async def request_response2_async(client, url, method="get", auto_raise=True,
                                  whitelist_status_code=None, *, verify=None,
                                  timeout=DEFAULT_TIMEOUT, allow_redirects=None, params=None, data=None, **kwargs):
    """Return an HTTPX response, error message and optional diagnostic body.

    The caller supplies its workload's bounded AsyncHTTPClient. Multipart
    uploads must provide in-memory file contents or prepare them asynchronously
    before sending.
    """
    verify = bool(plexpy.CONFIG.VERIFY_SSL_CERT) if verify is None else verify
    method = method.upper()
    follow_redirects = method != 'HEAD' if allow_redirects is None else allow_redirects
    if isinstance(timeout, tuple):
        connect, read = timeout
        timeout = httpx.Timeout(read, connect=connect, pool=None)
    else:
        timeout = httpx.Timeout(timeout, pool=None)

    if data and not kwargs.get('files'):
        # HTTPX converts bytes and booleans in form fields differently. Encode
        # the fields before handing them over so integrations retain their wire format.
        if not isinstance(data, (bytes, str)):
            headers = requests.structures.CaseInsensitiveDict(kwargs.pop('headers', None))
            headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
            kwargs['headers'] = headers
        kwargs['content'] = _encode_parameters(data)
        data = None

    try:
        if params:
            url = httpx.URL(url)
            # Keep existing query fields as well as newly supplied parameters.
            query = _encode_parameters(params)
            if query:
                url = url.copy_with(query=b'&'.join(filter(None, (url.query, query))))
        response = await client.request(method, url, verify=verify, timeout=timeout,
                                        follow_redirects=follow_redirects, data=data, **kwargs)
    except httpx.TimeoutException:
        return None, "Request to the remote host timed out.", None
    except httpx.ConnectError as exc:
        cause = exc.__cause__
        while cause is not None and not isinstance(cause, ssl.SSLError):
            cause = cause.__cause__
        if cause is not None:
            if verify:
                return None, "Unable to connect to remote host because of a SSL error.", None
            error = "Unable to connect to remote host because of a SSL error, with certificate verification turned off"
            return None, f"{error}: {exc}", None
        return None, "Unable to connect to remote host. Check if the remote host is up and running.", None
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        return None, f"Request raised an exception: {exc}", None

    if isinstance(whitelist_status_code, int):
        whitelist_status_code = (whitelist_status_code,)
    if auto_raise and response.is_error and response.status_code not in (whitelist_status_code or ()):
        message = _response_error(response.status_code, response.reason_phrase)
        details = None
        if plexpy.VERBOSE:
            with suppress(WorkerBusy):
                details = await decode_response(server_message, response, return_msg=True, http_response=response)
        return response, message, details
    return response, None, None


async def _request_response_async(client, url, **kwargs):
    response, error, details = await request_response2_async(client, url, **kwargs)
    if error is not None:
        logger.error("%s", error)
        if details:
            logger.debug("Server responded with message: %s", details)
        return None
    return response


async def request_json_async(client, url, *, validator=None, **kwargs):
    """Send an asynchronous request and decode a successful JSON response."""
    response = await _request_response_async(client, url, **kwargs)
    if response is not None:
        return await decode_response(_response_json, response, validator, http_response=response)


async def request_content_async(client, url, **kwargs):
    """Send an asynchronous request and return its successful response body."""
    response = await _request_response_async(client, url, **kwargs)
    if response is not None:
        return response.content


def request_soup(url, **kwargs):
    """
    Wrapper for `request_response', which will return a BeatifulSoup object if
    no exceptions are raised.
    """

    parser = kwargs.pop("parser", "html5lib")
    response = request_response(url, **kwargs)

    if response is not None:
        return BeautifulSoup(response.content, parser)


def request_minidom(url, **kwargs):
    """
    Wrapper for `request_response', which will return a Minidom object if no
    exceptions are raised.
    """

    response = request_response(url, **kwargs)

    if response is not None:
        return minidom.parseString(response.content)


def request_json(url, **kwargs):
    """
    Wrapper for `request_response', which will decode the response as JSON
    object and return the result, if no exceptions are raised.

    As an option, a validator callback can be given, which should return True
    if the result is valid.
    """

    validator = kwargs.pop("validator", None)
    response = request_response(url, **kwargs)
    return _response_json(response, validator)


def _response_json(response, validator):
    if response is not None:
        try:
            result = response.json()

            if validator and not validator(result):
                logger.error("JSON validation result failed")
            else:
                return result
        except ValueError:
            logger.error("Response returned invalid JSON data")

            # Debug response
            if plexpy.VERBOSE:
                server_message(response)


def request_content(url, **kwargs):
    """
    Wrapper for `request_response', which will return the raw content.
    """

    response = request_response(url, **kwargs)

    if response is not None:
        return response.content


def server_message(response, return_msg=False):
    """
    Extract server message from response and log in to logger with DEBUG level.

    Some servers return extra information in the result. Try to parse it for
    debugging purpose. Messages are limited to 150 characters, since it may
    return the whole page in case of normal web page URLs
    """

    message = None

    # First attempt is to 'read' the response as HTML
    if "text/html" in response.headers.get("content-type", ""):
        try:
            soup = BeautifulSoup(response.content, "html5lib")
        except Exception:
            soup = None

        if soup:
            # Find body and cleanup common tags to grab content, which probably
            # contains the message.
            message = soup.find("body")
            elements = ("header", "script", "footer", "nav", "input", "textarea")

            for element in elements:
                for tag in soup.find_all(element):
                    tag.replaceWith("")

            message = message.text if message else soup.text
            message = message.strip()

    # Second attempt is to just take the response
    if message is None:
        message = response.content.strip()

    if message:
        try:
            message = message.decode('utf-8', errors='replace')
        except (UnicodeDecodeError, AttributeError):
            pass

        # Truncate message if it is too long.
        if len(message) > 150:
            message = message[:150] + "..."

        if return_msg:
            return message

        logger.debug("Server responded with message: %s", message)
