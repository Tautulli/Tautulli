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
from http.cookiejar import DefaultCookiePolicy
from multiprocessing.dummy import Pool as ThreadPool
from urllib.parse import urljoin

import httpx
import requests
import requests.adapters
import urllib3

import plexpy
from plexpy.async_http import AsyncHTTPClient
from plexpy import helpers
from plexpy import logger


# One shared session so every PMS/plex.tv operation reuses pooled
# TCP/TLS connections instead of paying a fresh handshake per call.
# Authentication is per-request via the X-Plex-Token header; cookie
# storage is disabled so requests are fully independent.
_session = requests.Session()
_session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
_adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=25)
_session.mount('http://', _adapter)
_session.mount('https://', _adapter)


class AsyncPlexClient:
    """Pool outbound Plex connections for one ASGI application lifetime."""

    def __init__(self):
        self._http = AsyncHTTPClient()

    async def aclose(self):
        await self._http.aclose()

    async def get(self, handler, uri):
        urls = handler._request_urls(uri)
        timeout = httpx.Timeout(handler._default_timeout, pool=None)

        def fetch(url):
            return self._http.request('GET', url, headers=handler.headers, timeout=timeout,
                                      verify=handler.ssl_verify, follow_redirects=True)

        if len(urls) == 1:
            return await fetch(urls[0])

        tasks = [asyncio.create_task(fetch(url)) for url in urls]
        try:
            return await next(iter(asyncio.as_completed(tasks)))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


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
            self.headers = headers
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

            # Build the headers per request instead of mutating the
            # handler's base headers (no_token would otherwise remove the
            # token for all later requests on this handler)
            request_headers = dict(self.headers)
            if no_token:
                request_headers.pop('X-Plex-Token', None)
            if headers:
                request_headers.update(headers)
            self.request_headers = request_headers

            responses = []
            for r in self._http_requests_pool(request_urls):
                responses.append(r)

            return responses[0]

        else:
            logger.warn("HTTP request made but no uri endpoint provided.")
            return None

    def _http_requests_pool(self, urls, workers=10, chunk=None):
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

        if not err and self.return_response:
            return r
        elif err:
            return None

        response_status = r.status_code
        response_content = r.content
        response_headers = r.headers

        if response_status in (200, 201):
            return self._http_format_output(response_content, response_headers)

    def _http_format_output(self, response_content, response_headers):
        """Formats the request response to the desired type"""
        try:
            if self.output_format == 'text':
                output = response_content.decode('utf-8', 'ignore')
            elif self.output_format == 'dict':
                output = helpers.convert_xml_to_dict(response_content)
            elif self.output_format == 'json':
                output = helpers.convert_xml_to_json(response_content)
            elif self.output_format == 'xml':
                output = helpers.parse_xml(response_content)
            else:
                output = response_content

            if self.callback:
                return self.callback(output)

            if self.return_type:
                return output, response_headers['Content-Type']

            return output

        except Exception as e:
            if not self._silent:
                logger.warn("Failed format response from uri %s to %s error %s" % (self.uri, self.output_format, e))
            return None
