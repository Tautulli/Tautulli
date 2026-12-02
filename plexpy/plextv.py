# -*- coding: utf-8 -*-

# This file is part of Tautulli.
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
import json
from urllib.parse import unquote

import plexpy
from plexpy import common
from plexpy import helpers
from plexpy import http_handler
from plexpy import logger
from plexpy import users
from plexpy import pmsconnect
from plexpy import session
from plexpy.request import decode_response


_FRIENDS_URI = '/api/users'
_USER_DETAILS_URI = '/users/account'
_SERVER_LIST_URI = '/pms/servers.xml'
_SYNC_LISTS_URI = '/servers/%s/sync_lists'
_LOCAL_PLEX_URL = 'http://127.0.0.1:32400'
_PING_URI = '/api/v2/ping'
_GEOIP_URI = '/api/v2/geoip?ip_address=%s'


def _server_info():
    return {'pms_name': helpers.pms_name(),
           'pms_version': plexpy.CONFIG.PMS_VERSION,
           'pms_platform': plexpy.CONFIG.PMS_PLATFORM,
           'pms_ip': plexpy.CONFIG.PMS_IP,
           'pms_port': plexpy.CONFIG.PMS_PORT,
           'pms_ssl': plexpy.CONFIG.PMS_SSL,
           'pms_url': plexpy.CONFIG.PMS_URL,
           'pms_url_manual': plexpy.CONFIG.PMS_URL_MANUAL,
           'pms_identifier': plexpy.CONFIG.PMS_IDENTIFIER,
           'pms_plexpass': plexpy.CONFIG.PMS_PLEXPASS
           }


def _server_resource_options(overrides, return_presence):
    if not return_presence:
        logger.info("Tautulli PlexTV :: Requesting resources for server...")

    server = _server_info()
    if overrides:
        server.update(overrides)
        for key in ('pms_ssl', 'pms_url_manual'):
            server[key] = int(server[key])
    return server


def get_server_resources(return_presence=False, return_server=False, return_info=False, **kwargs):
    if return_info:
        return _server_info()

    server = _server_resource_options(kwargs, return_presence)
    plex_tv = PlexTV()
    connections = plex_tv.get_server_connections(pms_identifier=server['pms_identifier'],
                                                  pms_ip=server['pms_ip'], pms_port=server['pms_port'],
                                                  include_https=server['pms_ssl'])
    plexpass = None if return_presence else plex_tv.get_plexpass_status()
    return _apply_server_resources(server, connections, plexpass, return_presence, return_server)


async def get_server_resources_async(client, *, return_presence=False, return_server=False, return_info=False, **kwargs):
    if return_info:
        return _server_info()

    server = _server_resource_options(kwargs, return_presence)
    plex_tv = PlexTV()
    connections = await plex_tv.get_server_connections_async(client, pms_identifier=server['pms_identifier'],
                                                              pms_ip=server['pms_ip'], pms_port=server['pms_port'],
                                                              include_https=server['pms_ssl'])
    plexpass = None if return_presence else await plex_tv.get_plexpass_status_async(client)
    if return_presence or return_server:
        return _apply_server_resources(server, connections, plexpass, return_presence, return_server)
    await asyncio.to_thread(_apply_server_resources, server, connections, plexpass, False, False)


def _apply_server_resources(server, result, plexpass, return_presence, return_server):
    scheme = 'https' if server['pms_url_manual'] and server['pms_ssl'] else 'http'
    if result:
        connections = result.pop('connections', [])
        server.update(result)
        presence = server.pop('pms_presence', 0)
    else:
        connections = []
        presence = 0

    if return_presence:
        return presence

    server['pms_plexpass'] = int(plexpass)

    fallback_url = '{}://{}:{}'.format(scheme, server['pms_ip'], server['pms_port'])

    # Only need to retrieve PMS_URL if using SSL
    if not server['pms_url_manual'] and server['pms_ssl']:
        if connections:
            # Get connection with matching address, otherwise return first connection
            connection = next(
                (c for c in connections if c['address'] == server['pms_ip'] and c['port'] == str(server['pms_port'])),
                connections[0]
            )
            server['pms_url'] = connection['uri']
            server['pms_is_remote'] = int(connection['local'] == '0')
            logger.info("Tautulli PlexTV :: Server URL retrieved.")

        # get_server_urls() failed or PMS_URL not found, fallback url doesn't use SSL
        if not server['pms_url']:
            server['pms_url'] = fallback_url
            server['pms_is_remote'] = 0
            logger.warn("Tautulli PlexTV :: Unable to retrieve server URLs. Using user-defined value without SSL.")

    # Not using SSL
    else:
        server['pms_url'] = fallback_url
        server['pms_is_remote'] = 0
        logger.info("Tautulli PlexTV :: Using user-defined URL.")

    if return_server:
        return server

    logger.info("Tautulli PlexTV :: Selected server: %s (%s) (%s - Version %s)",
                server['pms_name'], server['pms_url'], server['pms_platform'], server['pms_version'])

    plexpy.CONFIG.process_kwargs(server)
    plexpy.CONFIG.write()


def notify_token_expired():
    token = plexpy.CONFIG.PMS_TOKEN
    _record_token_check(token, PlexTV().check_token())


async def notify_token_expired_async(client):
    token = plexpy.CONFIG.PMS_TOKEN
    _record_token_check(token, await PlexTV(token=token).check_token_async(client))


def _record_token_check(token, token_valid):
    if token_valid is False:
        plexpy.PLEXTV_BAD_TOKEN = token
        plexpy.NOTIFY_QUEUE.put({'notify_action': 'on_tokenexpired'})
    elif token_valid:
        plexpy.PLEXTV_BAD_TOKEN = None


class PlexTV(object):
    """
    Plex.tv authentication
    """

    def __init__(self, username=None, password=None, token=None, headers=None):
        self.username = username
        self.password = password
        self.token = token

        self.urls = 'https://plex.tv'
        self.timeout = plexpy.CONFIG.PMS_TIMEOUT
        self.ssl_verify = plexpy.CONFIG.VERIFY_SSL_CERT

        if self.username is None and self.password is None:
            if not self.token:
                # Check if we should use the admin token, or the guest server token
                if session.get_session_user_id():
                    user_data = users.Users()
                    user_tokens = user_data.get_tokens(user_id=session.get_session_user_id())
                    self.token = user_tokens['server_token']
                else:
                    self.token = plexpy.CONFIG.PMS_TOKEN

            if not self.token:
                logger.error("Tautulli PlexTV :: PlexTV called, but no token provided.")

        self.request_handler = http_handler.HTTPHandler(urls=self.urls,
                                                        token=self.token,
                                                        timeout=self.timeout,
                                                        ssl_verify=self.ssl_verify,
                                                        headers=headers)

    async def get_server_token(self, client):
        servers = await self.get_plextv_resources_async(client, output_format='xml')
        server_token = ''

        try:
            xml_head = servers.getElementsByTagName('Device')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse XML for get_server_token: %s." % e)
            return None

        for a in xml_head:
            if helpers.get_xml_attr(a, 'clientIdentifier') == plexpy.CONFIG.PMS_IDENTIFIER \
                    and 'server' in helpers.get_xml_attr(a, 'provides'):
                server_token = helpers.get_xml_attr(a, 'accessToken')
                break

        return server_token

    def get_plextv_pin(self, pin='', output_format=''):
        if pin:
            uri = '/api/v2/pins/' + pin
            request = self.request_handler.make_request(uri=uri,
                                                        request_type='GET',
                                                        output_format=output_format,
                                                        no_token=True)
        else:
            uri = '/api/v2/pins?strong=true'
            request = self.request_handler.make_request(uri=uri,
                                                        request_type='POST',
                                                        output_format=output_format,
                                                        no_token=True)
        return request

    def get_pin(self, pin=''):
        plextv_response = self.get_plextv_pin(pin=pin,
                                              output_format='xml')

        if plextv_response:
            try:
                xml_head = plextv_response.getElementsByTagName('pin')
                if xml_head:
                    pin = {'id': xml_head[0].getAttribute('id'),
                           'code': xml_head[0].getAttribute('code'),
                           'token': xml_head[0].getAttribute('authToken')
                           }
                    return pin
                else:
                    logger.error("Tautulli PlexTV :: Could not get Plex authentication pin.")
                    return None

            except Exception as e:
                logger.warn("Tautulli PlexTV :: Unable to parse XML for get_pin: %s." % e)
                return None

        else:
            return None

    def get_plextv_friends(self, output_format=''):
        return self.request_handler.make_request(_FRIENDS_URI, output_format=output_format)

    async def get_plextv_friends_async(self, client, output_format=''):
        return await self.request_handler.make_request_async(client, _FRIENDS_URI, output_format=output_format)

    def get_plextv_user_details(self, output_format=''):
        return self.request_handler.make_request(_USER_DETAILS_URI, output_format=output_format)

    async def get_plextv_user_details_async(self, client, output_format=''):
        return await self.request_handler.make_request_async(client, _USER_DETAILS_URI, output_format=output_format)

    def get_plextv_devices_list(self, output_format=''):
        uri = '/devices.xml'
        request = self.request_handler.make_request(uri=uri,
                                                    request_type='GET',
                                                    output_format=output_format)

        return request

    def get_plextv_server_list(self, output_format=''):
        return self.request_handler.make_request(_SERVER_LIST_URI, output_format=output_format)

    async def get_plextv_server_list_async(self, client, output_format=''):
        return await self.request_handler.make_request_async(client, _SERVER_LIST_URI, output_format=output_format)

    def get_plextv_shared_servers(self, machine_id='', output_format=''):
        return self.request_handler.make_request(self._shared_servers_uri(machine_id), output_format=output_format)

    async def get_plextv_shared_servers_async(self, client, machine_id='', output_format=''):
        return await self.request_handler.make_request_async(client, self._shared_servers_uri(machine_id),
                                                             output_format=output_format)

    @staticmethod
    def _shared_servers_uri(machine_id):
        return '/api/servers/%s/shared_servers' % machine_id

    def get_plextv_sync_lists(self, machine_id='', output_format=''):
        return self.request_handler.make_request(_SYNC_LISTS_URI % machine_id, output_format=output_format)

    async def get_plextv_sync_lists_async(self, client, machine_id='', output_format=''):
        return await self.request_handler.make_request_async(client, _SYNC_LISTS_URI % machine_id, output_format=output_format)

    def get_plextv_resources(self, include_https=False, output_format=''):
        return self.request_handler.make_request(self._resources_uri(include_https), output_format=output_format)

    async def get_plextv_resources_async(self, client, include_https=False, output_format=''):
        return await self.request_handler.make_request_async(
            client, self._resources_uri(include_https), output_format=output_format)

    @staticmethod
    def _resources_uri(include_https):
        return '/api/resources?includeHttps=1' if include_https else '/api/resources'

    def get_plextv_downloads(self, plexpass=False, output_format=''):
        return self.request_handler.make_request(uri=self._plex_downloads_uri(plexpass), output_format=output_format)

    @staticmethod
    def _plex_downloads_uri(plexpass):
        uri = '/api/downloads/5.json'
        return uri + '?channel=plexpass' if plexpass else uri

    def delete_plextv_device(self, device_id='', output_format=''):
        uri = '/devices/%s.xml' % device_id
        request = self.request_handler.make_request(uri=uri,
                                                    request_type='DELETE',
                                                    output_format=output_format)

        return request

    def delete_plextv_device_sync_lists(self, client_id='', output_format=''):
        uri = '/devices/%s/sync_items' % client_id
        request = self.request_handler.make_request(uri=uri,
                                                    request_type='GET',
                                                    output_format=output_format)

        return request

    async def get_public_ip_async(self, client):
        return await self.request_handler.make_request_async(client, '/:/ip', output_format='text')

    def get_plextv_geoip(self, ip_address='', output_format=''):
        uri = _GEOIP_URI % ip_address
        request = self.request_handler.make_request(uri=uri,
                                                    request_type='GET',
                                                    output_format=output_format)

        return request

    def ping_plextv(self, return_response=False, output_format=''):
        request = self.request_handler.make_request(uri=_PING_URI,
                                                    request_type='GET',
                                                    return_response=return_response,
                                                    output_format=output_format,
                                                    raise_errors=False)
        return request

    def get_full_users_list(self):
        own_account = self.get_plextv_user_details(output_format='xml')
        friends_list = self.get_plextv_friends(output_format='xml')
        shared_servers = self.get_plextv_shared_servers(machine_id=plexpy.CONFIG.PMS_IDENTIFIER,
                                                        output_format='xml')
        return self._parse_full_users_list(own_account, friends_list, shared_servers)

    async def get_full_users_list_async(self, client):
        own_account = await self.get_plextv_user_details_async(client, output_format='xml')
        friends_list = await self.get_plextv_friends_async(client, output_format='xml')
        shared_servers = await self.get_plextv_shared_servers_async(client, machine_id=plexpy.CONFIG.PMS_IDENTIFIER,
                                                                    output_format='xml')
        return self._parse_full_users_list(own_account, friends_list, shared_servers)

    @staticmethod
    def _parse_full_users_list(own_account, friends_list, shared_servers):
        users_list = []

        try:
            xml_head = own_account.getElementsByTagName('user')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse own account XML for get_full_users_list: %s." % e)
            return []

        for a in xml_head:
            own_details = {"user_id": helpers.get_xml_attr(a, 'id'),
                           "username": helpers.get_xml_attr(a, 'username'),
                           "title": helpers.get_xml_attr(a, 'title'),
                           "thumb": helpers.get_xml_attr(a, 'thumb'),
                           "email": helpers.get_xml_attr(a, 'email'),
                           "is_active": 1,
                           "is_admin": 1,
                           "is_home_user": helpers.get_xml_attr(a, 'home'),
                           "is_allow_sync": 1,
                           "is_restricted": helpers.get_xml_attr(a, 'restricted'),
                           "filter_all": helpers.get_xml_attr(a, 'filterAll'),
                           "filter_movies": helpers.get_xml_attr(a, 'filterMovies'),
                           "filter_tv": helpers.get_xml_attr(a, 'filterTelevision'),
                           "filter_music": helpers.get_xml_attr(a, 'filterMusic'),
                           "filter_photos": helpers.get_xml_attr(a, 'filterPhotos'),
                           "user_token": helpers.get_xml_attr(a, 'authToken'),
                           "server_token": helpers.get_xml_attr(a, 'authToken'),
                           "shared_libraries": None,
                           }

            users_list.append(own_details)

        try:
            xml_head = friends_list.getElementsByTagName('User')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse friends list XML for get_full_users_list: %s." % e)
            return []

        for a in xml_head:
            friend = {"user_id": helpers.get_xml_attr(a, 'id'),
                      "username": helpers.get_xml_attr(a, 'username'),
                      "title": helpers.get_xml_attr(a, 'title'),
                      "thumb": helpers.get_xml_attr(a, 'thumb'),
                      "email": helpers.get_xml_attr(a, 'email'),
                      "is_active": 1,
                      "is_admin": 0,
                      "is_home_user": helpers.get_xml_attr(a, 'home'),
                      "is_allow_sync": helpers.get_xml_attr(a, 'allowSync'),
                      "is_restricted": helpers.get_xml_attr(a, 'restricted'),
                      "filter_all": helpers.get_xml_attr(a, 'filterAll'),
                      "filter_movies": helpers.get_xml_attr(a, 'filterMovies'),
                      "filter_tv": helpers.get_xml_attr(a, 'filterTelevision'),
                      "filter_music": helpers.get_xml_attr(a, 'filterMusic'),
                      "filter_photos": helpers.get_xml_attr(a, 'filterPhotos')
                      }

            users_list.append(friend)

        try:
            xml_head = shared_servers.getElementsByTagName('SharedServer')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse shared server list XML for get_full_users_list: %s." % e)
            return []

        user_map = {}
        for a in xml_head:
            user_id = helpers.get_xml_attr(a, 'userID')
            server_token = helpers.get_xml_attr(a, 'accessToken')

            sections = a.getElementsByTagName('Section')
            shared_libraries = [helpers.get_xml_attr(s, 'key')
                                for s in sections if helpers.get_xml_attr(s, 'shared') == '1']

            user_map[user_id] = {'server_token': server_token,
                                 'shared_libraries': shared_libraries}

        for u in users_list:
            d = user_map.get(u['user_id'], {})
            u.update(d)

        return users_list

    async def get_synced_items_async(self, client, database, machine_id=None, client_id_filter=None,
                                     user_id_filter=None, rating_key_filter=None, sync_id_filter=None):

        if not machine_id:
            machine_id = plexpy.CONFIG.PMS_IDENTIFIER

        if isinstance(rating_key_filter, list):
            rating_key_filter = [str(k) for k in rating_key_filter]
        elif rating_key_filter:
            rating_key_filter = [str(rating_key_filter)]

        if isinstance(user_id_filter, list):
            user_id_filter = [str(k) for k in user_id_filter]
        elif user_id_filter:
            user_id_filter = [str(user_id_filter)]

        sync_list = await self.get_plextv_sync_lists_async(client, machine_id, output_format='xml')
        user_data = users.Users()

        synced_items = []

        try:
            xml_head = sync_list.getElementsByTagName('SyncList')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse XML for get_synced_items: %s." % e)
            return {}

        for a in xml_head:
            client_id = helpers.get_xml_attr(a, 'clientIdentifier')

            # Filter by client_id
            if client_id_filter and str(client_id_filter) != client_id:
                continue

            sync_list_id = helpers.get_xml_attr(a, 'id')
            sync_device = a.getElementsByTagName('Device')

            for device in sync_device:
                device_user_id = helpers.get_xml_attr(device, 'userID')
                try:
                    details = await user_data.get_details_async(client, database, user_id=device_user_id)
                    device_username = details['username']
                    device_friendly_name = details['friendly_name']
                except Exception:
                    device_username = ''
                    device_friendly_name = ''
                device_name = helpers.get_xml_attr(device, 'name')
                device_product = helpers.get_xml_attr(device, 'product')
                device_product_version = helpers.get_xml_attr(device, 'productVersion')
                device_platform = helpers.get_xml_attr(device, 'platform')
                device_platform_version = helpers.get_xml_attr(device, 'platformVersion')
                device_type = helpers.get_xml_attr(device, 'device')
                device_model = helpers.get_xml_attr(device, 'model')
                device_last_seen = helpers.get_xml_attr(device, 'lastSeenAt')

            # Filter by user_id
            if user_id_filter and device_user_id not in user_id_filter:
                continue

            for synced in a.getElementsByTagName('SyncItems'):
                sync_item = synced.getElementsByTagName('SyncItem')
                for item in sync_item:

                    sync_media_type = None
                    rating_key = None
                    for location in item.getElementsByTagName('Location'):
                        location_uri = unquote(helpers.get_xml_attr(location, 'uri'))

                        if location_uri.startswith('library://'):
                            if 'collection' in location_uri:
                                sync_media_type = 'collection'
                            clean_uri = location_uri.split('/')
                            rating_key = next((j for i, j in zip(clean_uri[:-1], clean_uri[1:])
                                              if i in ('metadata', 'collections')), None)

                        elif location_uri.startswith('playlist://'):
                            sync_media_type = 'playlist'
                            tokens = await database(user_data.get_tokens, user_id=device_user_id)
                            if tokens['server_token']:
                                pms = pmsconnect.PmsConnect(token=tokens['server_token'])
                                playlist_key = await pms.get_sync_playlist_rating_key(client, location_uri)
                                if playlist_key is not None:
                                    rating_key = playlist_key

                    # Filter by rating_key
                    if rating_key_filter and rating_key not in rating_key_filter:
                        continue

                    sync_id = helpers.get_xml_attr(item, 'id')

                    # Filter by sync_id
                    if sync_id_filter and str(sync_id_filter) != sync_id:
                        continue

                    sync_version = helpers.get_xml_attr(item, 'version')
                    sync_root_title = helpers.get_xml_attr(item, 'rootTitle')
                    sync_title = helpers.get_xml_attr(item, 'title')
                    sync_metadata_type = helpers.get_xml_attr(item, 'metadataType')
                    sync_content_type = helpers.get_xml_attr(item, 'contentType')

                    for status in item.getElementsByTagName('Status'):
                        status_failure_code = helpers.get_xml_attr(status, 'failureCode')
                        status_failure = helpers.get_xml_attr(status, 'failure')
                        status_state = helpers.get_xml_attr(status, 'state')
                        status_item_count = helpers.get_xml_attr(status, 'itemsCount')
                        status_item_complete_count = helpers.get_xml_attr(status, 'itemsCompleteCount')
                        status_item_downloaded_count = helpers.get_xml_attr(status, 'itemsDownloadedCount')
                        status_item_ready_count = helpers.get_xml_attr(status, 'itemsReadyCount')
                        status_item_successful_count = helpers.get_xml_attr(status, 'itemsSuccessfulCount')
                        status_total_size = helpers.get_xml_attr(status, 'totalSize')
                        status_item_download_percent_complete = helpers.get_percent(
                            status_item_downloaded_count, status_item_count)

                    for settings in item.getElementsByTagName('MediaSettings'):
                        settings_video_bitrate = helpers.get_xml_attr(settings, 'maxVideoBitrate')
                        settings_video_quality = helpers.get_xml_attr(settings, 'videoQuality')
                        settings_video_resolution = helpers.get_xml_attr(settings, 'videoResolution')
                        settings_audio_boost = helpers.get_xml_attr(settings, 'audioBoost')
                        settings_audio_bitrate = helpers.get_xml_attr(settings, 'musicBitrate')
                        settings_photo_quality = helpers.get_xml_attr(settings, 'photoQuality')
                        settings_photo_resolution = helpers.get_xml_attr(settings, 'photoResolution')

                    sync_details = {"device_name": device_name,
                                    "platform": device_platform,
                                    "user_id": device_user_id,
                                    "user": device_friendly_name,
                                    "username": device_username,
                                    "root_title": sync_root_title,
                                    "sync_title": sync_title,
                                    "metadata_type": sync_metadata_type,
                                    "content_type": sync_content_type,
                                    "rating_key": rating_key,
                                    "state": status_state,
                                    "item_count": status_item_count,
                                    "item_complete_count": status_item_complete_count,
                                    "item_downloaded_count": status_item_downloaded_count,
                                    "item_downloaded_percent_complete": status_item_download_percent_complete,
                                    "video_bitrate": settings_video_bitrate,
                                    "audio_bitrate": settings_audio_bitrate,
                                    "photo_quality": settings_photo_quality,
                                    "video_quality": settings_video_quality,
                                    "total_size": status_total_size,
                                    "failure": status_failure,
                                    "client_id": client_id,
                                    "sync_id": sync_id,
                                    "sync_media_type": sync_media_type
                                    }

                    synced_items.append(sync_details)

        return session.filter_session_info(synced_items, filter_key='user_id')

    async def delete_sync_async(self, client, client_id, sync_id):
        logger.info("Tautulli PlexTV :: Deleting sync item '%s'.", sync_id)
        uri = '/devices/%s/sync_items/%s' % (client_id, sync_id)
        response = await self.request_handler.make_request_async(client, uri, request_type='DELETE',
                                                                 return_response=True)
        if response is None:
            raise ConnectionError('Plex did not return a sync deletion response')
        return response.status_code < 400

    def get_server_connections(self, pms_identifier='', pms_ip='', pms_port=32400, include_https=True):

        if not pms_identifier:
            logger.error("Tautulli PlexTV :: Unable to retrieve server connections: no pms_identifier provided.")
            return {}

        plextv_resources = self.get_plextv_resources(include_https=include_https,
                                                     output_format='xml')
        return self._parse_server_connections(plextv_resources, pms_identifier, pms_ip, pms_port)

    async def get_server_connections_async(self, client, pms_identifier='', pms_ip='', pms_port=32400,
                                           include_https=True):
        if not pms_identifier:
            logger.error("Tautulli PlexTV :: Unable to retrieve server connections: no pms_identifier provided.")
            return {}

        resources = await self.get_plextv_resources_async(client, include_https=include_https, output_format='xml')
        return self._parse_server_connections(resources, pms_identifier, pms_ip, pms_port)

    @staticmethod
    def _parse_server_connections(plextv_resources, pms_identifier, pms_ip, pms_port):
        try:
            xml_head = plextv_resources.getElementsByTagName('Device')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse XML for get_server_urls: %s." % e)
            return {}

        # Function to get all connections for a device
        def get_connections(device):
            conn = []
            connections = device.getElementsByTagName('Connection')

            server = {'pms_identifier': helpers.get_xml_attr(device, 'clientIdentifier'),
                      'pms_name': helpers.get_xml_attr(device, 'name'),
                      'pms_version': helpers.get_xml_attr(device, 'productVersion'),
                      'pms_platform': helpers.get_xml_attr(device, 'platform'),
                      'pms_presence': helpers.get_xml_attr(device, 'presence')
                      }

            for c in connections:
                server_details = {'protocol': helpers.get_xml_attr(c, 'protocol'),
                                  'address': helpers.get_xml_attr(c, 'address'),
                                  'port': helpers.get_xml_attr(c, 'port'),
                                  'uri': helpers.get_xml_attr(c, 'uri'),
                                  'local': helpers.get_xml_attr(c, 'local')
                                  }
                conn.append(server_details)

            server['connections'] = conn
            return server

        server = {}

        # Try to match the device
        for a in xml_head:
            if helpers.get_xml_attr(a, 'clientIdentifier') == pms_identifier:
                server = get_connections(a)
                break

        # Else no device match found
        if not server:
            # Try to match the PMS_IP and PMS_PORT
            for a in xml_head:
                if helpers.get_xml_attr(a, 'provides') == 'server':
                    connections = a.getElementsByTagName('Connection')

                    for connection in connections:
                        if helpers.get_xml_attr(connection, 'address') == pms_ip and \
                                helpers.get_xml_attr(connection, 'port') == str(pms_port):
                            server = get_connections(a)
                            break

                    if server.get('connections'):
                        break

        # A token copied from the server's Preferences.xml makes plex.tv store Tautulli's version on the server.
        # plex.tv echoes the caller's token as an owned server's accessToken, so a token compare cannot detect it.
        if server.get('pms_version') == common.RELEASE:
            logger.error("Tautulli PlexTV :: plex.tv lists Plex Media Server '%s' with Tautulli's version %s. "
                         "The Plex token in Tautulli is probably the server's own token (PlexOnlineToken). "
                         "Use Settings > Plex Media Server > Fetch New Token to give Tautulli its own token.",
                         server['pms_name'], common.RELEASE)

        return server

    def get_server_times(self):
        servers = self.get_plextv_server_list(output_format='xml')
        server_times = {}

        try:
            xml_head = servers.getElementsByTagName('Server')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse XML for get_server_times: %s." % e)
            return {}

        for a in xml_head:
            if helpers.get_xml_attr(a, 'machineIdentifier') == plexpy.CONFIG.PMS_IDENTIFIER:
                server_times = {"created_at": helpers.get_xml_attr(a, 'createdAt'),
                                "updated_at": helpers.get_xml_attr(a, 'updatedAt'),
                                "version": helpers.get_xml_attr(a, 'version')
                                }
                break

        return server_times

    async def discover(self, client, all_servers=False):
        """ Query plex for all servers online. Returns the ones you own in a selectize format """

        # Try to discover localhost server
        local_machine_identifier = None
        request_handler = http_handler.HTTPHandler(urls=_LOCAL_PLEX_URL, timeout=1,
                                                   ssl_verify=False, silent=True)
        request = await request_handler.make_request_async(client, '/identity', output_format='xml')
        if request:
            xml_head = request.getElementsByTagName('MediaContainer')[0]
            local_machine_identifier = xml_head.getAttribute('machineIdentifier')

        local_server = {'httpsRequired': '0',
                        'clientIdentifier': local_machine_identifier,
                        'label': 'Local',
                        'ip': '127.0.0.1',
                        'port': '32400',
                        'uri': _LOCAL_PLEX_URL,
                        'local': '1',
                        'value': '127.0.0.1:32400',
                        }

        servers = await self.get_plextv_resources_async(client, include_https=True, output_format='xml')
        clean_servers = []

        try:
            xml_head = servers.getElementsByTagName('MediaContainer')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Failed to get servers from plex: %s." % e)
            return []

        for a in xml_head:
            if a.getAttribute('size'):
                if a.getAttribute('size') == '0':
                    return []

            if a.getElementsByTagName('Device'):
                devices = a.getElementsByTagName('Device')

                for d in devices:
                    if helpers.get_xml_attr(d, 'presence') == '1' and \
                            helpers.get_xml_attr(d, 'owned') == '1' and \
                            helpers.get_xml_attr(d, 'provides') == 'server':

                        connections = d.getElementsByTagName('Connection')

                        for c in connections:
                            if not all_servers:
                                # If this is a remote server don't show any local IPs.
                                if helpers.get_xml_attr(d, 'publicAddressMatches') == '0' and \
                                        helpers.get_xml_attr(c, 'local') == '1':
                                    continue

                                # If this is a local server don't show any remote IPs.
                                if helpers.get_xml_attr(d, 'publicAddressMatches') == '1' and \
                                        helpers.get_xml_attr(c, 'local') == '0':
                                    continue

                            if helpers.get_xml_attr(d, 'clientIdentifier') == local_machine_identifier:
                                local_server['httpsRequired'] = helpers.get_xml_attr(d, 'httpsRequired')
                                local_server['label'] = helpers.get_xml_attr(d, 'name')
                                clean_servers.append(local_server)
                                local_machine_identifier = None

                            server = {'httpsRequired': helpers.get_xml_attr(d, 'httpsRequired'),
                                      'clientIdentifier': helpers.get_xml_attr(d, 'clientIdentifier'),
                                      'label': helpers.get_xml_attr(d, 'name'),
                                      'ip': helpers.get_xml_attr(c, 'address'),
                                      'port': helpers.get_xml_attr(c, 'port'),
                                      'uri': helpers.get_xml_attr(c, 'uri'),
                                      'local': helpers.get_xml_attr(c, 'local'),
                                      'value': helpers.get_xml_attr(c, 'address') + ':' + helpers.get_xml_attr(c, 'port'),
                                      }
                            clean_servers.append(server)

            if local_machine_identifier:
                clean_servers.append(local_server)

        clean_servers.sort(key=lambda s: (s['label'], -int(s['local']), s['ip']))

        return clean_servers

    def get_plex_downloads(self, update_channel):
        return self._parse_plex_downloads(self.get_plextv_downloads(plexpass=(update_channel == 'beta')))

    async def get_plex_downloads_async(self, client, update_channel):
        response = await self.request_handler.make_request_async(client, self._plex_downloads_uri(update_channel == 'beta'))
        return await decode_response(self._parse_plex_downloads, response, body_size=len(response or b''))

    @staticmethod
    def _parse_plex_downloads(plex_downloads):
        try:
            return json.loads(plex_downloads)
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to load JSON for get_plex_updates: %s", e)
            return {}

    async def get_plex_update_async(self, client, filesystem, pms_connect):
        logger.debug("Tautulli PlexTV :: Retrieving current server version.")

        await pms_connect.set_server_version_async(client, filesystem)
        update_channel = await pms_connect.get_server_update_channel_async(client)

        logger.debug("Tautulli PlexTV :: Plex update channel is %s.", update_channel)
        return self._plex_update_info(await self.get_plex_downloads_async(client, update_channel))

    @staticmethod
    def _plex_update_info(available_downloads):
        if not available_downloads:
            return {}

        # Get the updates for the platform
        pms_platform = common.PMS_PLATFORM_NAME_OVERRIDES.get(plexpy.CONFIG.PMS_PLATFORM, plexpy.CONFIG.PMS_PLATFORM)
        platform_downloads = available_downloads.get('computer').get(pms_platform) or \
            available_downloads.get('nas').get(pms_platform)

        if not platform_downloads:
            logger.error("Tautulli PlexTV :: Unable to retrieve Plex updates: Could not match server platform: %s."
                         % pms_platform)
            return {}

        v_old = helpers.cast_to_int("".join(v.zfill(4) for v in plexpy.CONFIG.PMS_VERSION.split('-')[0].split('.')[:4]))
        v_new = helpers.cast_to_int("".join(v.zfill(4) for v in platform_downloads.get('version', '').split('-')[0].split('.')[:4]))

        if not v_old:
            logger.error("Tautulli PlexTV :: Unable to retrieve Plex updates: Invalid current server version: %s."
                         % plexpy.CONFIG.PMS_VERSION)
            return {}
        if not v_new:
            logger.error("Tautulli PlexTV :: Unable to retrieve Plex updates: Invalid new server version: %s."
                         % platform_downloads.get('version'))
            return {}

        # Get proper download
        releases = platform_downloads.get('releases', [{}])
        release = next((r for r in releases if r['distro'] == plexpy.CONFIG.PMS_UPDATE_DISTRO and
                        r['build'] == plexpy.CONFIG.PMS_UPDATE_DISTRO_BUILD), releases[0])

        download_info = {'update_available': v_new > v_old,
                         'platform': platform_downloads.get('name'),
                         'release_date': platform_downloads.get('release_date'),
                         'version': platform_downloads.get('version'),
                         'requirements': platform_downloads.get('requirements'),
                         'extra_info': platform_downloads.get('extra_info'),
                         'changelog_added': platform_downloads.get('items_added'),
                         'changelog_fixed': platform_downloads.get('items_fixed'),
                         'label': release.get('label'),
                         'distro': release.get('distro'),
                         'distro_build': release.get('build'),
                         'download_url': release.get('url'),
                         }

        return download_info

    def get_plexpass_status(self):
        return self._parse_plexpass_status(self.get_plextv_user_details(output_format='xml'))

    async def get_plexpass_status_async(self, client):
        return self._parse_plexpass_status(await self.get_plextv_user_details_async(client, output_format='xml'))

    @staticmethod
    def _parse_plexpass_status(account_data):
        try:
            subscription = account_data.getElementsByTagName('subscription')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse XML for get_plexpass_status: %s." % e)
            return False

        if subscription and helpers.get_xml_attr(subscription[0], 'active') == '1':
            return True
        else:
            logger.debug("Tautulli PlexTV :: Plex Pass subscription not found.")
            return False

    def get_devices_list(self):
        devices = self.get_plextv_devices_list(output_format='xml')

        try:
            xml_head = devices.getElementsByTagName('Device')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse XML for get_devices_list: %s." % e)
            return []

        devices_list = []
        for a in xml_head:
            device = {"device_name": helpers.get_xml_attr(a, 'name'),
                      "product": helpers.get_xml_attr(a, 'product'),
                      "product_version": helpers.get_xml_attr(a, 'productVersion'),
                      "platform": helpers.get_xml_attr(a, 'platform'),
                      "platform_version": helpers.get_xml_attr(a, 'platformVersion'),
                      "device": helpers.get_xml_attr(a, 'device'),
                      "model": helpers.get_xml_attr(a, 'model'),
                      "vendor": helpers.get_xml_attr(a, 'vendor'),
                      "provides": helpers.get_xml_attr(a, 'provides'),
                      "device_identifier": helpers.get_xml_attr(a, 'clientIdentifier'),
                      "device_id": helpers.get_xml_attr(a, 'id'),
                      "token": helpers.get_xml_attr(a, 'token')
                      }
            devices_list.append(device)

        return devices_list

    async def get_plex_account_details(self, client):
        account_data = await self.get_plextv_user_details_async(client, output_format='xml')

        try:
            xml_head = account_data.getElementsByTagName('user')
        except Exception as e:
            logger.warn("Tautulli PlexTV :: Unable to parse XML for get_plex_account_details: %s." % e)
            return None

        for a in xml_head:
            account_details = {"user_id": helpers.get_xml_attr(a, 'id'),
                               "username": helpers.get_xml_attr(a, 'username'),
                               "thumb": helpers.get_xml_attr(a, 'thumb'),
                               "email": helpers.get_xml_attr(a, 'email'),
                               "is_home_user": helpers.get_xml_attr(a, 'home'),
                               "is_restricted": helpers.get_xml_attr(a, 'restricted'),
                               "filter_all": helpers.get_xml_attr(a, 'filterAll'),
                               "filter_movies": helpers.get_xml_attr(a, 'filterMovies'),
                               "filter_tv": helpers.get_xml_attr(a, 'filterTelevision'),
                               "filter_music": helpers.get_xml_attr(a, 'filterMusic'),
                               "filter_photos": helpers.get_xml_attr(a, 'filterPhotos'),
                               "user_token": helpers.get_xml_attr(a, 'authToken')
                               }
            return account_details

    def get_geoip_lookup(self, ip_address=''):
        if not ip_address or not helpers.is_valid_ip(ip_address):
            return

        return self._parse_geoip_lookup(self.get_plextv_geoip(ip_address=ip_address, output_format='xml'))

    async def get_geoip_lookup_async(self, client, ip_address=''):
        if not ip_address or not helpers.is_valid_ip(ip_address):
            return

        return await self.request_handler.make_request_async(client, _GEOIP_URI % ip_address, output_format='xml',
                                                             callback=self._parse_geoip_lookup)

    @staticmethod
    def _parse_geoip_lookup(geoip_data):
        try:
            xml_head = geoip_data.getElementsByTagName('location')
        except Exception as e:
            logger.warn(u"Tautulli PlexTV :: Unable to parse XML for get_geoip_lookup: %s." % e)
            return None

        for a in xml_head:
            coordinates = helpers.get_xml_attr(a, 'coordinates').split(',')
            latitude = longitude = None
            if len(coordinates) == 2:
                latitude, longitude = [helpers.cast_to_float(c) for c in coordinates]

            geo_info = {"city": helpers.get_xml_attr(a, 'city') or None,
                        "code": helpers.get_xml_attr(a, 'code') or None,
                        "continent": helpers.get_xml_attr(a, 'continent_code') or None,
                        "country": helpers.get_xml_attr(a, 'country') or None,
                        "latitude": latitude,
                        "longitude": longitude,
                        "postal_code": helpers.get_xml_attr(a, 'postal_code') or None,
                        "region": helpers.get_xml_attr(a, 'subdivisions') or None,
                        "timezone": helpers.get_xml_attr(a, 'time_zone') or None,
                        "accuracy": None   # keep for backwards compatibility with GeoLite2
                        }

            return geo_info

    def ping(self):
        logger.info(u"Tautulli PlexTV :: Pinging Plex.tv to refresh token.")

        pong = self.ping_plextv(output_format='xml')

        try:
            xml_head = pong.getElementsByTagName('pong')
        except Exception as e:
            logger.warn(u"Tautulli PlexTV :: Unable to parse XML for ping: %s." % e)
            return None
        
        if xml_head:
            return helpers.bool_true(xml_head[0].firstChild.nodeValue)
        return False

    def check_token(self):
        return self._token_status(self.ping_plextv(return_response=True))

    async def check_token_async(self, client):
        response = await self.request_handler.make_request_async(
            client, _PING_URI, return_response=True, raise_errors=False)
        return self._token_status(response)

    @staticmethod
    def _token_status(response):
        if response is not None:
            if response.status_code == 401:
                return False
            if 200 <= response.status_code < 300:
                return True
