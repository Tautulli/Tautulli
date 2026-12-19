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

"""Build and deliver Recently Added newsletters as Discord watchlists."""

import re
from itertools import islice
from pathlib import Path
from urllib.parse import quote

from bs4 import BeautifulSoup

import plexpy
from plexpy import helpers, logger, pmsconnect
from plexpy.lock import TimedLock


_WEBHOOK_LOCK = TimedLock(minimum_delta=1)
_COMPONENTS_V2 = 1 << 15
_TEXT_DISPLAY = 10
_THUMBNAIL = 11
_MEDIA_GALLERY = 12
_SECTION = 9
_CONTAINER = 17
_ARTWORK_ATTEMPTS = 8


def _short(text, limit):
    """Collapse whitespace and truncate to a UTF-16 character budget."""
    text = ' '.join((text or '').split())
    encoded = text.encode('utf-16-le')
    if len(encoded) <= limit * 2:
        return text
    prefix = encoded[:(limit - 3) * 2]
    return prefix.decode('utf-16-le', errors='ignore').rstrip() + '...'


def _count(number, noun):
    """Format a count and pluralize its label when needed."""
    return f"{number} {noun}{'s' if number != 1 else ''}"


def _plain(text):
    """Escape Discord Markdown delimiters in metadata text."""
    return re.sub(r'([\\`*_~|\[\]<>])', r'\\\1', text)


def _metadata(item):
    """Format the available year, runtime, and first two genres."""
    minutes = helpers.cast_to_int(item.get('duration')) // 60000
    hours, remainder = divmod(minutes, 60)
    runtime = (
        f'{hours}h {remainder}m' if hours else f'{minutes}m' if minutes else ''
    )
    genres = ' / '.join((item.get('genres') or [])[:2])
    return ' \u00b7 '.join(filter(None, (
        str(item.get('year') or ''), runtime, genres,
    )))


def _stars(item):
    """Convert the Plex rating to five stars, or omit an invalid rating."""
    try:
        score = item.get('rating') or item.get('audience_rating')
        rating = round(float(score) / 2)
    except (TypeError, ValueError, OverflowError):
        return ''
    return (
        '\u2605' * rating + '\u2606' * (5 - rating) if 0 <= rating <= 5 else ''
    )


def _show_details(show):
    """Return the episode count and season ranges for a show."""
    seasons = show['season']
    ranges = [
        f"S{helpers.cast_to_int(s['media_index']):02d}E{s['episode_range']}"
        for s in seasons
    ]
    count = sum(season['episode_count'] for season in seasons)
    return count, ', '.join(ranges)


def _cards(recently_added, group_tv=False):
    """Yield the category, display fields, poster path, and Plex link key."""
    labels = (
        ('movie', 'Movie'), ('show', 'TV'),
        ('artist', 'Music'), ('other_video', 'Other Video'),
    )
    for kind, label in labels:
        for item in recently_added.get(kind, []):
            details = _metadata(item)
            summary = item.get('tagline') or item.get('summary')
            link_key = item.get('rating_key')
            if kind == 'show':
                seasons = item['season']
                episode_count, ranges = _show_details(item)
                if episode_count == 1:
                    season = seasons[0]
                    episode = season['episode'][0]
                    details = f"{ranges} \u00b7 {episode['title']}"
                    summary = episode.get('tagline') or episode.get('summary')
                    link_key = episode.get('rating_key') or link_key
                else:
                    count = _count(episode_count, 'episode')
                    details = f"{count} \u00b7 {ranges}"
            elif kind == 'artist':
                albums = item['album']
                titles = ', '.join(album['title'] for album in albums)
                tracks = sum(album['track_count'] for album in albums)
                album_count = _count(len(albums), 'album')
                details = (
                    f"{album_count} / {_count(tracks, 'track')} \u00b7 {titles}"
                )

            grouped = kind == 'show' and group_tv
            metadata = _short(details, 85) if grouped else ' \u00b7 '.join(
                filter(None, (_short(details, 300), _stars(item)))
            )
            card = {
                'title': _short(item['title'], 72 if grouped else 256) or label,
                'metadata': metadata,
                'summary': '' if grouped else _short(summary, 80),
            }
            yield kind, card, item.get('thumb'), link_key


def _heading(newsletter, displayed):
    """Format the date range, media totals, title limits, and custom intro."""
    params = newsletter.parameters
    counts = []
    if params['movie_count']:
        counts.append(_count(params['movie_count'], 'movie'))
    if params['show_count']:
        shows = _count(params['show_count'], 'show')
        episodes = _count(params['episode_count'], 'episode')
        counts.append(f'{shows} / {episodes}')
    if params['album_count']:
        counts.append(_count(params['album_count'], 'album'))
    if params['other_video_count']:
        counts.append(_count(params['other_video_count'], 'other video'))
    name = _plain(_short(params['server_name'], 120))
    start = _plain(_short(str(params['start_date']), 120))
    end = _plain(_short(str(params['end_date']), 120))
    totals = ' \u00b7 '.join(counts)
    heading = f"## Recently Added to {name}\n-# {start} - {end} \u00b7 {totals}"
    limited = []
    for kind in ('movie', 'show'):
        shown = len(displayed[kind])
        total = params[f'{kind}_count']
        if shown < total:
            limited.append(f'{shown} of {_count(total, kind)}')
    if limited:
        heading += '\n-# Showing ' + ' \u00b7 '.join(limited)
    message = newsletter.message_formatted
    if '<' in message and '>' in message:
        html = BeautifulSoup(message, 'html.parser')
        for tag in html.find_all(('br', 'div', 'li', 'p')):
            tag.insert_after(' ')
        message = html.get_text()
    message = _short(message, 500)
    if message:
        heading += '\n\n' + _plain(message)
    return heading


def _text(content):
    """Wrap Markdown in a Discord Text Display component."""
    return {'type': _TEXT_DISPLAY, 'content': content}


def _newsletter_banner(files):
    filename = 'newsletter-header.png'
    if not plexpy.PROG_DIR:
        return None
    path = Path(plexpy.PROG_DIR, 'data', 'interfaces', 'default', 'images', 'newsletter', filename)
    try:
        content = path.read_bytes()
    except OSError:
        return None
    files['files[0]'] = (filename, content, 'image/png')
    return {'type': _MEDIA_GALLERY, 'items': [{
        'media': {'url': f'attachment://{filename}'},
        'description': 'Tautulli Newsletter',
    }]}


def _poster_image(server, thumb):
    """Fetch a small PNG only from a Plex metadata thumbnail path."""
    if not thumb or not re.fullmatch(
        r'/library/metadata/\d+/thumb(?:/\d+)?', thumb
    ):
        return None
    image = server.get_image(img=thumb, width=180, height=270)
    if not image:
        return None
    content, content_type = image[0], image[1]
    if not content or content_type != 'image/png' or len(content) > 1024 ** 2:
        return None
    return content


def _attach_poster(files, content, title):
    """Register a multipart file and return its page-local media reference."""
    index = len(files)
    filename = f'poster_{index}.png'
    files[f'files[{index}]'] = (filename, content, 'image/png')
    return {
        'media': {'url': f'attachment://{filename}'},
        'description': _short(title, 80),
    }


def _poster(server, files, thumb, title):
    """Attach the poster if Plex returned usable image data."""
    content = _poster_image(server, thumb)
    if content:
        return _attach_poster(files, content, title)


def _poster_gallery(server, files, items):
    """Build a native gallery with up to four posters from eight candidates."""
    posters = []
    for item in islice(items, _ARTWORK_ATTEMPTS):
        poster = _poster(server, files, item.get('thumb'), item['title'])
        if poster:
            posters.append(poster)
            if len(posters) == 4:
                break
    if posters:
        return {'type': _MEDIA_GALLERY, 'items': posters}


def _card_line(card, link_key, plex_web_url, identifier):
    """Format an item row with an optional Plex link and muted synopsis."""
    title = _plain(card['title'])
    if plex_web_url and identifier and link_key:
        key = quote(f'/library/metadata/{link_key}', safe='')
        server = quote(identifier, safe='')
        url = f'{plex_web_url}#!/server/{server}/details?key={key}'
        title = f'[{title}]({url})'
    prefix = '' if card['summary'] else '- '
    line = f'{prefix}**{title}**'
    if card['metadata']:
        line += f" \u2014 {_plain(card['metadata'])}"
    if card['summary']:
        line += f"\n-# *{_plain(card['summary'])}*"
    return line


def _pages(newsletter, include_links):
    """Yield one Discord message at a time as components and local files.

    Start grouped TV on a fresh page after movies to keep its gallery
    together. Check budgets before adding a row, with headroom below
    Discord's limits for section headings, nested components, artwork
    descriptions, and attachments added with the row.
    """
    server = pmsconnect.PmsConnect()
    identifier = newsletter.parameters.get('pms_identifier')
    plex_web_url = (
        newsletter.parameters.get('pms_web_url') if include_links else None
    )
    if plex_web_url:
        plex_web_url = quote(plex_web_url, safe=':/?&=%@+,$;[]')
    displayed = dict(newsletter.data['recently_added'])
    for kind in ('movie', 'show'):
        limit = newsletter.config[f'discord_{kind}_limit']
        stop = 10 if limit < 0 else limit or None
        displayed[kind] = displayed.get(kind, [])[:stop]
    components = [_text(_heading(newsletter, displayed))]
    files = {}
    length = len(components[0]['content'].encode('utf-16-le')) // 2
    banner = _newsletter_banner(files)
    if banner:
        components.insert(0, banner)
    galleries_added = set()
    kind_labels = {
        'movie': '\U0001f3ac Recently Added Movies', 'show': '\U0001f4fa Recently Added TV Shows',
        'artist': '\U0001f3b5 Recently Added Music', 'other_video': '\U0001f4f9 Recently Added Videos',
    }
    last_kind = None
    page = 1

    group_tv = newsletter.config['discord_group_tv']
    for kind, card, thumb, link_key in _cards(displayed, group_tv=group_tv):
        grouped_tv = kind == 'show' and group_tv
        line = _card_line(card, link_key, plex_web_url, identifier)
        size = len(line.encode('utf-16-le')) // 2 + 2
        start_tv_page = grouped_tv and last_kind == 'movie'
        page_full = (
            length + size > 3000 or len(components) >= 16 or len(files) >= 8
        )
        if last_kind and (start_tv_page or page_full):
            yield components, files
            page += 1
            continuation = _text(f'-# Watchlist \u00b7 continued {page}')
            components = [] if start_tv_page else [continuation]
            length = len(components[0]['content']) if components else 0
            files = {}
            last_kind = None

        if kind != last_kind:
            heading = f"### {kind_labels[kind]}"
            components.append(_text(heading))
            length += len(heading.encode('utf-16-le')) // 2
            last_kind = kind

        use_gallery = kind == 'movie' or grouped_tv
        if use_gallery and kind not in galleries_added:
            galleries_added.add(kind)
            gallery = _poster_gallery(server, files, displayed[kind])
            if gallery:
                components.append(gallery)
        poster = None
        if not use_gallery:
            poster = _poster(server, files, thumb, card['title'])
        if poster:
            components.append({
                'type': _SECTION,
                'components': [_text(line)],
                'accessory': {'type': _THUMBNAIL, **poster},
            })
        elif (
            components[-1]['type'] == _TEXT_DISPLAY
            and not components[-1]['content'].startswith('### ')
        ):
            separator = '\n\n' if card['summary'] else '\n'
            components[-1]['content'] += separator + line
        else:
            components.append(_text(line))
        length += size

    if last_kind:
        yield components, files


def send(newsletter, notifier):
    """Post the digest in order and return True after all pages are sent.

    False means nothing was sent or delivery stopped before all pages
    were confirmed. Earlier pages remain in Discord; a new send starts
    from the beginning and can duplicate them.
    """
    color = notifier.embed_color()
    sent = 0
    try:
        include_links = notifier.config['incl_pmslink']
        for components, files in _pages(newsletter, include_links):
            panel = {'type': _CONTAINER, 'components': components}
            if color is not None:
                panel['accent_color'] = color
            data = {
                'flags': _COMPONENTS_V2,
                'allowed_mentions': {'parse': []},
                'components': [panel],
            }
            if files:
                data['attachments'] = [
                    {'id': i, 'filename': file[0]}
                    for i, file in enumerate(files.values())
                ]
            with _WEBHOOK_LOCK:
                success = notifier.send_webhook(
                    data, files, with_components=True,
                )
            if not success:
                break
            sent += 1
        else:
            return bool(sent)
    except Exception:
        logger.exception(
            "Tautulli Newsletters :: Discord digest error for newsletter %s.",
            newsletter.newsletter_id,
        )
    logger.error(
        "Tautulli Newsletters :: Discord digest stopped at message %s for "
        "newsletter %s (%s confirmed sent). Sending again can duplicate "
        "delivered messages.",
        sent + 1, newsletter.newsletter_id, sent,
    )
    return False
