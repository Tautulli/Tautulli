# -*- coding: utf-8 -*-

# This file is part of PlexPy.
#
#  PlexPy is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  PlexPy is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with PlexPy.  If not, see <http://www.gnu.org/licenses/>.

import asyncio
from functools import partial
from http.cookiejar import DefaultCookiePolicy
from multiprocessing.dummy import Pool as ThreadPool
from urllib.parse import urljoin

import requests
import requests.adapters
import urllib3

import plexpy
from plexpy import helpers
from plexpy import logger
from plexpy.request import decode_response, request_response2_async


_MAX_ORIGIN_REQUESTS = 10


# One shared session so every PMS/plex.tv operation reuses pooled
# TCP/TLS connections instead of paying a fresh handshake per call.
# Authentication is per-request via the X-Plex-Token header; cookie
# storage is disabled so requests are fully independent.
_session = requests.Session()
_session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
_adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=25)
_session.mount('http://', _adapter)
_session.mount('https://', _adapter)


class HTTPHandler(object):
    """
    Retrieve data from Plex Server
    """

    def __init__(self, urls, headers=None, token=None, timeout=10, ssl_verify=True, silent=False):
        self._valid_request_types = {'GET', 'POST', 'PUT', 'DELETE'}
        self._silent = silent

        if isinstance(urls, str):
            self.urls = urls.split() or urls.split(',')
        else:
            self.urls = urls

        if headers:
            self.headers = dict(headers)
        else:
            self.headers = {
                'X-Plex-Product': plexpy.common.PRODUCT,
                'X-Plex-Version': plexpy.common.RELEASE,
                'X-Plex-Client-Identifier': plexpy.CONFIG.PMS_CLIENT_ID or plexpy.CONFIG.PMS_UUID,
                'X-Plex-Platform': plexpy.common.PLATFORM,
                'X-Plex-Platform-Version': plexpy.common.PLATFORM_RELEASE,
                'X-Plex-Device': '{} {}'.format(plexpy.common.PLATFORM,
                                                plexpy.common.PLATFORM_RELEASE),
                'X-Plex-Device-Name': '{} ({})'.format(plexpy.common.PLATFORM_DEVICE_NAME,
                                                       plexpy.common.PRODUCT),
                'X-Plex-Language': plexpy.CONFIG.PMS_LANGUAGE or plexpy.SYS_LANGUAGE
            }

        self.token = token
        if self.token:
            self.headers['X-Plex-Token'] = self.token

        self._default_timeout = timeout
        self.timeout = timeout
        # verify=True lets requests reuse its preloaded default SSL context
        # (same certifi bundle); passing the bundle path forces the CA PEM
        # to be re-parsed for every new connection
        self.ssl_verify = bool(ssl_verify)
        if not self.ssl_verify:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        self.uri = None
        self.data = None
        self.request_type = 'GET'
        self.output_format = 'raw'
        self.return_response = False
        self.return_type = False
        self.callback = None
        self.raise_errors = True
        self.request_kwargs = {}
        self.request_headers = self.headers

    def _request_urls(self, uri):
        return [urljoin(str(url), str(uri)) for url in self.urls]

    def _request_headers(self, headers, no_token):
        request_headers = requests.structures.CaseInsensitiveDict(self.headers)
        if no_token:
            request_headers.pop('X-Plex-Token', None)
        if headers:
            request_headers.update(headers)
        return request_headers

    def make_request(self,
                     uri=None,
                     headers=None,
                     data=None,
                     request_type='GET',
                     output_format='raw',
                     return_response=False,
                     return_type=False,
                     no_token=False,
                     timeout=None,
                     callback=None,
                     raise_errors=True,
                     **request_kwargs):
        """
        Handle the HTTP requests.

        Output: list
        """

        self.uri = str(uri)
        self.data = data
        self.request_type = request_type.upper()
        self.output_format = output_format.lower()
        self.return_response = return_response
        self.return_type = return_type
        self.callback = callback
        self.raise_errors = raise_errors
        self.timeout = timeout or self._default_timeout
        self.request_kwargs = request_kwargs

        if self.request_type not in self._valid_request_types:
            logger.warn("HTTP request made but unsupported request type given.")
            return None

        if uri:
            request_urls = self._request_urls(self.uri)

            self.request_headers = self._request_headers(headers, no_token)

            responses = []
            for r in self._http_requests_pool(request_urls):
                responses.append(r)

            return responses[0]

        else:
            logger.warn("HTTP request made but no uri endpoint provided.")
            return None

    async def make_request_async(self, client, uri=None, headers=None, data=None, request_type='GET',
                                 output_format='raw', return_response=False, return_type=False,
                                 no_token=False, timeout=None, callback=None, raise_errors=True,
                                 silent=None, **request_kwargs):
        """Send a Plex request within the caller's async HTTP budget.

        Each call owns its options so one handler can serve concurrent callers.
        """
        method = request_type.upper()
        if method not in self._valid_request_types:
            logger.warn("HTTP request made but unsupported request type given.")
            return None
        if not uri:
            logger.warn("HTTP request made but no uri endpoint provided.")
            return None

        silent = self._silent if silent is None else silent
        headers = self._request_headers(headers, no_token)
        output_format = output_format.lower()
        fetch = partial(request_response2_async, client, method=method, auto_raise=raise_errors,
                        verify=self.ssl_verify, timeout=timeout or self._default_timeout,
                        headers=headers, data=data, **request_kwargs)

        async def send(url):
            result, error, details = await fetch(url)
            if error is not None:
                if not silent:
                    logger.error("Failed to access uri endpoint %s. %s", uri, error)
                    if details:
                        logger.debug("Server responded with message: %s", details)
                return None
            format_response = partial(self._response_output, result, uri=uri, output_format=output_format,
                                      return_response=return_response, return_type=return_type,
                                      callback=callback, silent=silent)
            if not return_response and (callback or output_format in ('text', 'dict', 'json', 'xml')):
                return await decode_response(format_response, http_response=result)
            return format_response()

        urls = self._request_urls(uri)
        if len(urls) == 1:
            return await send(urls[0])

        first_result = []
        remaining = iter(urls)

        async def send_remaining():
            for url in remaining:
                output = await send(url)
                if not first_result:
                    first_result.append(output)

        # Callers expect each origin to receive the request and observe the
        # first completed result. A bounded set of tasks drains the origins.
        async with asyncio.TaskGroup() as group:
            for _ in range(min(len(urls), _MAX_ORIGIN_REQUESTS)):
                group.create_task(send_remaining())

        return first_result[0] if first_result else None

    def _http_requests_pool(self, urls, workers=_MAX_ORIGIN_REQUESTS, chunk=None):
        """Generator function to request urls in chunks"""
        # From cpython
        if chunk is None:
            chunk, extra = divmod(len(urls), workers * 4)
            if extra:
                chunk += 1
            if len(urls) == 0:
                chunk = 0

        if len(urls) == 1:
            yield self._http_requests_single(urls[0])
        else:
            pool = ThreadPool(workers)

            try:
                for work in pool.imap_unordered(self._http_requests_single, urls, chunk):
                    yield work
            except Exception as e:
                if not self._silent:
                    logger.exception("Failed to yield request: %s" % e)
            finally:
                pool.close()
                pool.join()

    def _http_requests_single(self, url):
        """Request the data from the url"""
        err = False
        error_msg = "Failed to access uri endpoint %s. " % self.uri
        try:
            r = _session.request(self.request_type, url, headers=self.request_headers, data=self.data,
                                 timeout=self.timeout, verify=self.ssl_verify, **self.request_kwargs)
            if self.raise_errors:
                r.raise_for_status()
        except requests.exceptions.Timeout as e:
            err = True
            if not self._silent:
                logger.error(error_msg + "Request timed out: %s", e)
        except requests.exceptions.SSLError as e:
            err = True
            if not self._silent:
                logger.error(error_msg + "Is your server maybe accepting SSL connections only? %s", e)
        except requests.exceptions.HTTPError as e:
            err = True
            if not self._silent:
                logger.error(error_msg + "Status code %s", e)
        except requests.exceptions.ConnectionError as e:
            err = True
            if not self._silent:
                logger.error(error_msg + "Connection error: %s", e)
        except requests.exceptions.RequestException as e:
            err = True
            if not self._silent:
                logger.error(error_msg + "Uncaught exception: %s", e)

        if not err:
            return self._response_output(r, uri=self.uri, output_format=self.output_format,
                                         return_response=self.return_response, return_type=self.return_type,
                                         callback=self.callback, silent=self._silent)

    @staticmethod
    def _response_output(result, *, uri, output_format, return_response, return_type, callback, silent):
        if return_response:
            return result
        if result.status_code not in (200, 201):
            return None

        try:
            content = result.content
            if output_format == 'text':
                output = content.decode('utf-8', 'ignore')
            elif output_format == 'dict':
                output = helpers.convert_xml_to_dict(content)
            elif output_format == 'json':
                output = helpers.convert_xml_to_json(content)
            elif output_format == 'xml':
                output = helpers.parse_xml(content)
            else:
                output = content

            if callback:
                return callback(output)
            if return_type:
                return output, result.headers['Content-Type']
            return output

        except Exception as e:
            if not silent:
                logger.warn("Failed format response from uri %s to %s error %s", uri, output_format, e)
            return None
