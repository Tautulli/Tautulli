import json
from pathlib import Path

import pytest
from mako.lookup import TemplateLookup

import plexpy
from plexpy import discord_newsletter, newsletter_handler, newsletters, notifiers
from plexpy.lock import FakeLock


@pytest.fixture
def newsletter(app_db, monkeypatch):
    monkeypatch.setattr(plexpy, 'PROG_DIR', str(Path(__file__).resolve().parents[1]))
    agent = newsletters.RecentlyAdded(start_date='2026-04-27', end_date='2026-05-04')
    agent.parameters = {'server_name': 'Stillmatic', 'pms_identifier': 'test-server',
                        'pms_web_url': 'https://plex.example.test/web',
                        'start_date': '27/04/2026', 'end_date': '04/05/2026',
                        'movie_count': 1, 'show_count': 1, 'episode_count': 3,
                        'album_count': 0, 'other_video_count': 0}
    agent.data['recently_added'] = {
        'movie': [{
            'title': 'Movie',
            'rating_key': '1',
            'thumb': '/library/metadata/1/thumb/2',
            'tagline': 'A compact tagline.',
            'summary': '@everyone A short synopsis.',
            'year': 2006,
            'duration': '6540000',
            'genres': ['Comedy', 'Drama'],
            'rating': '8',
        }],
        'show': [{
            'title': 'Show',
            'rating_key': '3',
            'thumb': 'https://not-plex.invalid/poster',
            'season': [{'media_index': '5', 'episode_count': 3, 'episode_range': '01,04-05'}],
        }],
    }
    monkeypatch.setattr(discord_newsletter, '_WEBHOOK_LOCK', FakeLock())
    return agent


@pytest.fixture
def poster_png():
    return b'\x89PNG\r\n\x1a\n'


def test_sends_movie_and_tv_galleries_on_separate_pages(newsletter, monkeypatch, poster_png):
    shows = newsletter.data['recently_added']['show']
    shows[0]['thumb'] = '/library/metadata/30/thumb'
    shows.extend(dict(shows[0], title=f'Show {i}', thumb=f'/library/metadata/{i}/thumb')
                 for i in (31, 32, 33, 34))
    movies = newsletter.data['recently_added']['movie']
    movies.extend({'title': f'Movie {i}', 'thumb': f'/library/metadata/{i}/thumb', 'summary': 'x' * 1000}
                  for i in range(2, 8))
    newsletter.parameters.update(movie_count=7, show_count=5, episode_count=15)
    images = []
    sent = []

    def get_image(self, img, **kwargs):
        images.append(img)
        return poster_png, 'image/png'

    def send(self, url, **kwargs):
        sent.append(kwargs)
        return True

    monkeypatch.setattr(discord_newsletter.pmsconnect.PmsConnect, 'get_image', get_image)
    monkeypatch.setattr(notifiers.DISCORD, 'make_request', send)
    notifier = notifiers.DISCORD(config={'hook': 'https://discord.invalid', 'username': 'Media',
                                        'color': '#abc', 'incl_pmslink': 1})

    assert discord_newsletter.send(newsletter, notifier)
    assert len(sent) == 2
    assert sent[0]['params']['with_components'] == 'true'
    files = sent[0]['files']
    first = json.loads(files['payload_json'][1])
    assert first['flags'] == 1 << 15
    assert 'embeds' not in first and 'content' not in first
    assert first['allowed_mentions'] == {'parse': []}
    assert first['username'] == 'Media'
    panel, = first['components']
    assert panel['accent_color'] == 0xaabbcc
    banner, intro, movie_heading, gallery, movies, movie_total = panel['components']
    tv_payload = json.loads(sent[1]['files']['payload_json'][1])
    tv_heading, tv_gallery, shows, tv_total = tv_payload['components'][0]['components']
    assert intro['content'] == '-# 27/04/2026 - 04/05/2026'
    assert movie_total['content'] == '-# 7 movies'
    assert tv_total['content'] == '-# 5 shows / 15 episodes'
    assert movie_heading['content'] == '### \U0001f3ac Recently Added Movies'
    assert tv_heading['content'] == '### \U0001f4fa Recently Added TV Shows'
    assert banner == {'type': 12, 'items': [{
        'media': {'url': 'attachment://newsletter-header.png'}, 'description': 'Tautulli Newsletter',
    }]}
    assert files['files[0]'][0] == 'newsletter-header.png'
    assert files['files[0]'][1].startswith(poster_png)
    assert gallery['type'] == 12
    urls = [f'attachment://poster_{i}.png' for i in range(4)]
    assert [item['description'] for item in gallery['items']] == ['Movie', 'Movie 2', 'Movie 3', 'Movie 4']
    assert [item['media']['url'] for item in gallery['items']] == [f'attachment://poster_{i}.png' for i in range(1, 5)]
    assert '1h 49m' in movies['content'] and 'A compact tagline.' in movies['content']
    assert '\u2605\u2605\u2605\u2605\u2606' in movies['content']
    assert 'https://plex.example.test/web#!/server/test-server/details?key=%2Flibrary%2Fmetadata%2F1' in movies['content']
    assert tv_gallery['type'] == 12
    assert [item['description'] for item in tv_gallery['items']] == ['Show', 'Show 31', 'Show 32', 'Show 33']
    assert [item['media']['url'] for item in tv_gallery['items']] == urls
    expected_attachments = [{'id': i, 'filename': f'poster_{i}.png'} for i in range(4)]
    assert first['attachments'] == [{'id': 0, 'filename': 'newsletter-header.png'}] + [
        {'id': i, 'filename': f'poster_{i}.png'} for i in range(1, 5)]
    assert tv_payload['attachments'] == expected_attachments
    for submission, start in zip(sent, (1, 0)):
        assert [submission['files'][f'files[{i}]'][1] for i in range(start, start + 4)] == [poster_png] * 4
    assert images == ['/library/metadata/1/thumb/2', '/library/metadata/2/thumb',
                      '/library/metadata/3/thumb', '/library/metadata/4/thumb',
                      '/library/metadata/30/thumb', '/library/metadata/31/thumb',
                      '/library/metadata/32/thumb', '/library/metadata/33/thumb']
    assert 'Show 34' in shows['content']
    assert 'S05E01,04-05' in shows['content']
    assert movies['content'].splitlines()[1:5] == [
        '-# *A compact tagline.*', '', '**Movie 2**', '-# *' + 'x' * 77 + '...*']


def test_artwork_lookup_budget_lets_text_send_without_images(newsletter, monkeypatch):
    newsletter.config = dict(newsletter.config, discord_movie_limit=0)
    newsletter.data['recently_added'] = {'movie': [
        {'title': f'Movie {i:03d}', 'thumb': f'/library/metadata/{i}/thumb'} for i in range(500)]}
    newsletter.parameters.update(movie_count=500, show_count=0, episode_count=0)
    lookups, posts = [], []
    def get_image(self, img, **kwargs):
        lookups.append(img)
        return None

    monkeypatch.setattr(discord_newsletter.pmsconnect.PmsConnect, 'get_image', get_image)
    notifier = notifiers.DISCORD()
    monkeypatch.setattr(notifier, 'send_webhook', lambda data, files, **kwargs: posts.append(data) or True)

    assert discord_newsletter.send(newsletter, notifier)
    assert len(lookups) == 8
    assert posts[0]['attachments'] == [{'id': 0, 'filename': 'newsletter-header.png'}]
    assert all('attachments' not in post for post in posts[1:])
    text = '\n'.join(part['content'] for post in posts for part in post['components'][0]['components']
                     if part['type'] == 10)
    assert '- **Movie 000**' in text and '- **Movie 499**' in text


def test_digest_stops_after_second_page_failure(newsletter, monkeypatch, caplog):
    pages = []
    attempted = []

    def build_pages(*args):
        for i in range(1, 4):
            pages.append(i)
            yield [{'type': 10, 'content': str(i)}], {}

    monkeypatch.setattr(discord_newsletter, '_pages', build_pages)
    notifier = notifiers.DISCORD(config={'color': None})

    def post(data, files, **kwargs):
        panel, = data['components']
        assert 'accent_color' not in panel
        attempted.append(panel['components'][0]['content'])
        return len(attempted) == 1

    monkeypatch.setattr(notifier, 'send_webhook', post)
    assert not discord_newsletter.send(newsletter, notifier)
    assert pages == [1, 2] and attempted == ['1', '2']
    assert 'stopped at message 2' in caplog.text and '1 confirmed sent' in caplog.text


def test_regular_discord_card_accepts_null_color_without_files(monkeypatch):
    monkeypatch.setattr(notifiers.PrettyMetadata, 'get_image', lambda self: None)
    notifier = notifiers.DISCORD(config={'color': None, 'incl_card': 1, 'username': 'Media',
                                        'avatar_url': 'https://example.test/avatar.png'})
    calls = []
    monkeypatch.setattr(notifier, 'make_request', lambda url, **kwargs: calls.append(kwargs) or True)
    params = {'media_type': 'movie', 'utctime': 'now', 'title': 'Movie',
              'year': 2026, 'summary': 'Overview', 'plex_url': 'https://plex.example.test/web'}
    assert notifier.notify(subject='Subject', body='Body', parameters=params)
    call, = calls
    assert call['params'] == {'wait': True} and 'files' not in call
    assert call['json']['username'] == 'Media'
    assert call['json']['avatar_url'] == 'https://example.test/avatar.png'
    assert 'color' not in call['json']['embeds'][0]


def test_mixed_markdown_and_thumbnails_stay_within_page_budgets(newsletter, monkeypatch, poster_png):
    newsletter.config = dict(newsletter.config, discord_group_tv=0, discord_show_limit=0)
    sample = newsletter.data['recently_added']['show'][0]
    newsletter.data['recently_added'] = {'show': [
        dict(sample, title=f'Show {i:02d}: ' + '\U0001f3ac*[]' * 40, rating_key=str(i + 100),
             thumb=f'/library/metadata/{i}/thumb', summary='A short summary.')
        for i in range(24)]}
    newsletter.parameters.update(movie_count=0, show_count=24, episode_count=72)
    monkeypatch.setattr(discord_newsletter, '_poster_image', lambda *args: poster_png)
    seen = []

    for parts, files in discord_newsletter._pages(newsletter, include_links=True):
        sections = [part for part in parts if part['type'] == 9]
        assert sections and len(parts) + 2 * len(sections) + 1 <= 40
        texts = [part['content'] for part in parts if part['type'] == 10]
        texts.extend(section['components'][0]['content'] for section in sections)
        assert sum(len(line.encode('utf-16-le')) // 2 for line in texts) <= 4000
        references = {section['accessory']['media']['url'] for section in sections}
        assert references == {f'attachment://{file[0]}' for file in files.values()
                              if file[0] != 'newsletter-header.png'}
        for section in sections:
            line = section['components'][0]['content']
            assert '\\*\\[\\]' in line and 'https://plex.example.test/web' in line
            seen.append(line.split(': ', 1)[0].split('Show ')[1])

    assert seen == [f'{i:02d}' for i in range(24)]


@pytest.mark.parametrize('movie_limit, show_limit, expected_movies, expected_shows', [
    (None, None, 10, 10),
    (0, 3, 12, 3),
])
def test_discord_limits_and_groups_tv(newsletter, monkeypatch, movie_limit, show_limit,
                                     expected_movies, expected_shows):
    if movie_limit is not None:
        newsletter.config = dict(newsletter.config, discord_movie_limit=movie_limit, discord_show_limit=show_limit)
    recent = newsletter.data['recently_added']
    recent['movie'] = [{'title': f'Movie {i}'} for i in range(12)]
    recent['show'] = [dict(recent['show'][0], title=f'Show {i}:') for i in range(12)]
    newsletter.parameters.update(movie_count=12, show_count=13, episode_count=52)
    posts = []
    notifier = notifiers.DISCORD()
    monkeypatch.setattr(notifier, 'send_webhook', lambda data, files, **kwargs: posts.append(data) or True)

    assert discord_newsletter.send(newsletter, notifier)
    _, intro, _, movies, movie_total = posts[0]['components'][0]['components']
    tv_heading, shows, tv_total = posts[1]['components'][0]['components']
    assert tv_heading['content'] == '### \U0001f4fa Recently Added TV Shows'
    assert movies['content'].splitlines() == [f'- **Movie {i}**' for i in range(expected_movies)]
    lines = shows['content'].splitlines()
    assert len(lines) == expected_shows
    assert all(f'Show {i}:' in line and 'S05E01,04-05' in line for i, line in enumerate(lines))
    assert intro['content'] == '-# 27/04/2026 - 04/05/2026'
    assert movie_total['content'] == ('-# Showing 10 of 12 movies' if expected_movies == 10 else '-# 12 movies')
    assert tv_total['content'] == f'-# Showing {expected_shows} of 13 shows / 52 episodes'
    assert len(recent['movie']) == len(recent['show']) == 12


def test_section_totals_precede_next_category_on_same_page(newsletter):
    newsletter.config['discord_group_tv'] = 0
    newsletter.parameters.update(episode_count=8)
    newsletter.data['recently_added']['movie'][0].pop('thumb')
    [(parts, _)] = list(discord_newsletter._pages(newsletter, include_links=False))
    _, intro, _, movie, movie_total, tv_heading, show, tv_total = parts
    assert intro['content'] == '-# 27/04/2026 - 04/05/2026'
    assert '**Movie**' in movie['content'] and '**Show**' in show['content']
    assert movie_total['content'] == '-# 1 movie'
    assert tv_heading['content'] == '### \U0001f4fa Recently Added TV Shows'
    assert tv_total['content'] == '-# 1 show / 8 episodes'


def test_single_episode_uses_episode_title_summary_and_link_key():
    show = {'title': 'Show', 'rating_key': '10', 'summary': 'Show overview',
            'season': [{'media_index': '4', 'episode_range': '03', 'episode_count': 1,
                        'episode': [{'title': 'Latest Episode', 'rating_key': '12', 'summary': 'Episode overview'}]}]}
    [(_, card, _, key)] = discord_newsletter._cards({'show': [show]})
    assert 'S04E03' in card['metadata'] and 'Latest Episode' in card['metadata']
    assert card['summary'] == 'Episode overview'
    assert key == '12'


def test_long_watchlist_keeps_all_titles_without_repeating_the_intro(newsletter, monkeypatch):
    newsletter.config = dict(newsletter.config, discord_movie_limit=0)
    newsletter.subject, newsletter.body = 'Subject', 'Body'
    newsletter.message = "<p>Here's what's new on <strong>{server_name}</strong>!</p>"
    newsletter.data['recently_added'] = {
        'movie': [{'title': f'Movie {i:02d}: ' + '\u2605' * 180, 'summary': 'x' * 80}
                  for i in range(25)]
    }
    newsletter.parameters.update(movie_count=25, show_count=0, episode_count=0)
    _, _, newsletter.message_formatted = newsletter.build_text()
    posts = []
    notifier = notifiers.DISCORD()
    monkeypatch.setattr(notifier, 'send_webhook', lambda data, files, **kwargs: posts.append(data) or True)

    assert discord_newsletter.send(newsletter, notifier)
    panels = [post['components'][0]['components'] for post in posts]
    assert len(panels) > 1
    assert panels[0][1]['content'] == "-# 27/04/2026 - 04/05/2026\n\nHere's what's new on Stillmatic!"
    assert panels[-1][-1]['content'] == '-# 25 movies'
    assert not any(part.get('content') == '-# 25 movies' for panel in panels[:-1] for part in panel)
    assert all(f'continued {i}' in panel[0]['content'] and
               not any("Here's what's new" in part.get('content', '') for part in panel)
               for i, panel in enumerate(panels[1:], 2))
    lines = [line for panel in panels for part in panel if part['type'] == 10 for line in part['content'].splitlines()
             if line.startswith('**Movie')]
    assert [line.split(':', 1)[0] for line in lines] == [f'**Movie {i:02d}' for i in range(25)]


def test_discord_is_opt_in_and_does_not_change_email_success(newsletter, monkeypatch):
    sent = []
    monkeypatch.setattr(newsletters.Newsletter, '_send', lambda self: sent.append('email') or True)
    monkeypatch.setattr(notifiers, 'get_notifier_config',
                        lambda *args, **kwargs: {'agent_name': 'discord', 'config': {'hook': 'https://discord.invalid'}})
    monkeypatch.setattr(discord_newsletter, 'send', lambda *args: sent.append('discord') or False)
    newsletter.config = dict(newsletter.config, discord_notifier_id=0)

    assert newsletter._send() is True
    assert sent == ['email']
    newsletter.config['discord_notifier_id'] = 7
    assert newsletter._send() is True
    assert sent == ['email', 'email', 'discord']


def test_save_only_does_not_post_to_discord(newsletter, monkeypatch):
    newsletter.config = dict(newsletter.config, save_only=1, discord_notifier_id=7)
    monkeypatch.setattr(newsletter, '_generate_newsletter', lambda: 'html')
    monkeypatch.setattr(newsletter, '_save', lambda: None)
    monkeypatch.setattr(discord_newsletter, 'send', lambda *_: pytest.fail('Save only posted to Discord'))

    assert newsletter.send() is True


def test_email_thread_skips_discord_only_delivery_and_survives_discord_error(app_db, monkeypatch):
    newsletter_id = newsletters.add_newsletter_config(agent_id=0)
    monkeypatch.setattr(newsletter_handler, 'schedule_newsletters', lambda **kwargs: None)
    monkeypatch.setattr(newsletters.RecentlyAdded, 'retrieve_data_and_build_text', lambda self: None)
    monkeypatch.setattr(newsletters.RecentlyAdded, '_generate_newsletter', lambda self: 'html')
    monkeypatch.setattr(newsletters.RecentlyAdded, '_has_data', lambda self: True)
    monkeypatch.setattr(newsletters.RecentlyAdded, '_save', lambda self: None)
    monkeypatch.setattr(notifiers, 'get_notifier_config',
                        lambda *args, **kwargs: {'agent_name': 'discord', 'config': {'hook': 'https://discord.invalid'}})
    emails = []
    monkeypatch.setattr(newsletters.EMAIL, 'notify', lambda self, **kwargs: emails.append(kwargs) or True)

    def send_discord(agent, notifier):
        if agent.config['formatted']:
            raise RuntimeError('Discord send failed')
        return True

    monkeypatch.setattr(discord_newsletter, 'send', send_discord)
    assert newsletters.set_newsletter_config(newsletter_id, newsletter_config_threaded=1,
                                             newsletter_config_discord_notifier_id=7)
    for formatted in (1, 0, 1):
        assert newsletters.set_newsletter_config(newsletter_id, newsletter_config_formatted=formatted)
        assert newsletter_handler.notify(newsletter_id=newsletter_id, notify_action='test')

    assert len(emails) == 2
    assert emails[0]['reply_msg_id'] is None
    assert emails[1]['reply_msg_id'] == emails[0]['msg_id']
    rows = app_db.select('SELECT success, email_msg_id FROM newsletter_log ORDER BY id')
    assert [row['success'] for row in rows] == [1, 1, 1]
    assert [row['email_msg_id'] for row in rows] == [emails[0]['msg_id'], None, emails[1]['msg_id']]


@pytest.mark.parametrize('raises', [False, True], ids=['returns-false', 'raises'])
def test_discord_success_does_not_mask_email_failure_or_change_thread(app_db, monkeypatch, raises, caplog):
    newsletter_id = newsletters.add_newsletter_config(agent_id=0)
    monkeypatch.setattr(newsletter_handler, 'schedule_newsletters', lambda **kwargs: None)
    monkeypatch.setattr(newsletters.RecentlyAdded, 'retrieve_data_and_build_text', lambda self: None)
    monkeypatch.setattr(newsletters.RecentlyAdded, '_generate_newsletter', lambda self: 'html')
    monkeypatch.setattr(newsletters.RecentlyAdded, '_has_data', lambda self: True)
    monkeypatch.setattr(newsletters.RecentlyAdded, '_save', lambda self: None)
    monkeypatch.setattr(notifiers, 'get_notifier_config',
                        lambda *args, **kwargs: {'agent_name': 'discord', 'config': {'hook': 'https://discord.invalid'}})
    emails, digests = [], []

    def send_email(self, **kwargs):
        emails.append(kwargs)
        if raises and len(emails) == 2:
            raise RuntimeError('SMTP connection closed during cleanup')
        return len(emails) != 2

    monkeypatch.setattr(newsletters.EMAIL, 'notify', send_email)
    monkeypatch.setattr(discord_newsletter, 'send', lambda agent, _: digests.append(agent.uuid) or True)
    assert newsletters.set_newsletter_config(newsletter_id, newsletter_config_formatted=1,
                                             newsletter_config_threaded=1, newsletter_config_discord_notifier_id=7)

    assert newsletter_handler.notify(newsletter_id=newsletter_id, notify_action='test')
    assert not newsletter_handler.notify(newsletter_id=newsletter_id, notify_action='test')
    assert newsletter_handler.notify(newsletter_id=newsletter_id, notify_action='test')

    first_email, failed_email, last_email = emails
    rows = app_db.select('SELECT uuid, success, email_msg_id FROM newsletter_log ORDER BY id')
    assert digests == [row['uuid'] for row in rows]
    assert [row['success'] for row in rows] == [1, 0, 1]
    assert [row['email_msg_id'] for row in rows] == [first_email['msg_id'], None, last_email['msg_id']]
    assert failed_email['reply_msg_id'] == last_email['reply_msg_id'] == first_email['msg_id']
    if raises:
        assert 'Primary delivery failed' in caplog.text


def test_discord_agent_selection_is_saved_and_rendered(app_db, monkeypatch):
    newsletter_id = newsletters.add_newsletter_config(agent_id=0)
    monkeypatch.setattr(newsletters.newsletter_handler, 'schedule_newsletters', lambda **kwargs: None)
    agents = [
        {'id': 7, 'agent_label': 'Discord', 'agent_name': 'discord', 'friendly_name': 'Test Channel'},
        {'id': 8, 'agent_label': 'Other', 'agent_name': 'email', 'friendly_name': ''},
    ]
    monkeypatch.setattr(notifiers, 'get_notifiers', lambda: agents)

    assert newsletters.set_newsletter_config(newsletter_id, newsletter_config_discord_notifier_id='7',
                                             newsletter_config_discord_movie_limit='6',
                                             newsletter_config_discord_show_limit='0',
                                             newsletter_config_discord_group_tv='0')
    assert not newsletters.set_newsletter_config(newsletter_id, newsletter_config_discord_movie_limit='-1')
    config = newsletters.get_newsletter_config(newsletter_id)
    assert config['config']['discord_movie_limit'] == 6
    assert config['config']['discord_show_limit'] == config['config']['discord_group_tv'] == 0
    template_dir = Path(__file__).resolve().parents[1] / 'data' / 'interfaces' / 'default'
    template = TemplateLookup(directories=[str(template_dir)], default_filters=['unicode', 'h'])
    html = template.get_template('newsletter_config.html').render(newsletter=config, http_root='/')
    discord_select = html.split('id="newsletter_discord_agent"', 1)[1].split('</select>', 1)[0]
    assert '<option value="7" selected>Test Channel (7)</option>' in discord_select
    assert 'value="8"' not in discord_select
    assert 'Maximum Movies in Discord' in html and 'Group TV Shows in Discord' in html
