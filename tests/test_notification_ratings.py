"""Provider-specific ratings in Plex metadata and notification templates."""

from xml.dom.minidom import parseString

import pytest

from plexpy import (
    activity_processor,
    notification_handler,
    notifiers,
    pmsconnect,
)

RATINGS = """
    <Rating image="imdb://image.rating" type="audience" value="8.6"/>
    <Rating image="rottentomatoes://image.rating.ripe"
            type="critic" value="9.7"/>
    <Rating image="rottentomatoes://image.rating.upright"
            type="audience" value="9.6"/>
    <Rating image="themoviedb://image.rating" type="audience" value="8.4"/>
"""
RATING_PARAMETERS = (
    'imdb_rating',
    'rotten_tomatoes_critic_rating',
    'rotten_tomatoes_audience_rating',
    'themoviedb_rating',
)
RATING_TEXT = ('{IMDb <imdb_rating>/10} '
               '{🍅 <rotten_tomatoes_critic_rating>%} '
               '{🍿 <rotten_tomatoes_audience_rating>%} '
               '{TMDB <themoviedb_rating>%}')


@pytest.fixture
def movie_parameters(app_config, monkeypatch):
    monkeypatch.setattr(activity_processor.ActivityProcessor, 'get_sessions',
                        lambda self, user_id=None: [])

    def build(attributes='', children=''):
        xml = parseString(f"""
            <MediaContainer size="1" librarySectionTitle="Movies">
                <Video type="movie" ratingKey="42" title="Wildwood"
                       year="2026" {attributes}>
                    {children}
                </Video>
            </MediaContainer>
        """)
        timeline = pmsconnect.PmsConnect().get_metadata_details(
            rating_key='42', metadata_xml=xml)
        return notification_handler.build_media_notify_params(
            notify_action='on_created', timeline=timeline)

    return build


def rating_text(params, agent):
    _, body, _ = notification_handler.build_notify_text(
        body=RATING_TEXT, notify_action='on_created', parameters=params,
        agent_id=notifiers.AGENT_IDS[agent])
    return body.strip()


@pytest.mark.parametrize('agent', ['email', 'discord', 'slack', 'telegram'])
def test_provider_scores_in_notification_text(movie_parameters, agent):
    params = movie_parameters(
        'ratingImage="imdb://image.rating" rating="5" '
        'audienceRatingImage="themoviedb://image.rating" audienceRating="6"',
        RATINGS)
    expected = 'IMDb 8.6/10 🍅 97% 🍿 96% TMDB 84%'
    assert rating_text(params, agent) == expected


@pytest.mark.parametrize('children, expected', [
    ('''<Rating image="themoviedb://image.rating"
                type="audience" value="7.0"/>''', 'TMDB 70%'),
    ('''<Rating image="tmdb://image.rating"
                type="audience" value="7.4"/>''', 'TMDB 74%'),
    ('''<Rating image="rottentomatoes://image.rating.rotten"
                type="critic" value="0"/>''', '🍅 0%'),
    ('''<Rating image="themoviedb://image.rating"
                type="audience" value="0.0"/>''', 'TMDB 0%'),
    ('', ''),
])
def test_template_hides_missing_labels_and_keeps_zero(
        movie_parameters, children, expected):
    params = movie_parameters(children=children)
    assert rating_text(params, 'email') == expected


@pytest.mark.parametrize('attributes, expected', [
    ('ratingImage="imdb://image.rating" rating="7.3"', (7.3, '', '', '')),
    ('''ratingImage="rottentomatoes://image.rating.ripe" rating="9.7"
        audienceRatingImage="rottentomatoes://image.rating.upright"
        audienceRating="9.6"''',
     ('', 97, 96, '')),
    ('''ratingImage="rottentomatoes://image.rating.rotten" rating="3.2"
        audienceRatingImage="rottentomatoes://image.rating.spilled"
        audienceRating="4.1"''',
     ('', 32, 41, '')),
    ('''rating="8.6" audienceRatingImage="themoviedb://image.rating"
        audienceRating="9.6"''',
     ('', '', '', 96)),
    ('''rating="8.6" audienceRatingImage="other://image.rating"
        audienceRating="8.1"''',
     ('', '', '', '')),
])
def test_legacy_scores_require_an_identified_provider(
        movie_parameters, attributes, expected):
    params = movie_parameters(attributes)
    assert tuple(params[name] for name in RATING_PARAMETERS) == expected


def test_legacy_show_tmdb_rating(app_config):
    xml = parseString("""
        <MediaContainer size="1" librarySectionTitle="TV Shows">
            <Directory type="show" ratingKey="42" title="Example"
                       audienceRatingImage="tmdb://image.rating"
                       audienceRating="7.4"/>
        </MediaContainer>
    """)
    metadata = pmsconnect.PmsConnect().get_metadata_details(
        rating_key='42', metadata_xml=xml)
    assert metadata['themoviedb_rating'] == 74


@pytest.mark.parametrize('tag, media_type', [
    ('Video', 'movie'), ('Directory', 'show'), ('Directory', 'season'),
    ('Video', 'episode'), ('Directory', 'artist'), ('Directory', 'album'),
    ('Track', 'track'), ('Directory', 'photo'), ('Photo', 'photo'),
    ('Directory', 'collection'), ('Video', 'clip'),
])
def test_metadata_includes_blank_provider_ratings(app_config, tag, media_type):
    xml = parseString(f"""
        <MediaContainer size="1">
            <{tag} type="{media_type}" ratingKey="42" rating="7.2"/>
        </MediaContainer>
    """)
    metadata = pmsconnect.PmsConnect().get_metadata_details(
        rating_key='42', metadata_xml=xml)
    assert metadata['rating'] == '7.2'
    assert all(metadata[name] == '' for name in RATING_PARAMETERS)


def test_item_lists_keep_zero_and_blank_scores(app_config, monkeypatch):
    xml = parseString("""
        <MediaContainer size="1">
            <Video type="clip" audienceRatingImage="tmdb://image.rating"
                   audienceRating="7.2">
                <Rating image="tmdb://image.rating" type="audience" value="0"/>
            </Video>
        </MediaContainer>
    """)
    pms = pmsconnect.PmsConnect()
    monkeypatch.setattr(pms, 'get_hub_recently_added', lambda *a, **kw: xml)
    monkeypatch.setattr(pms, 'get_metadata_children', lambda *a, **kw: xml)
    metadata = pms.get_metadata_details(metadata_xml=xml)
    recent = pms.get_recently_added_details(media_type='other_video')
    children = pms.get_item_children(rating_key='42')
    for item in (metadata, recent['recently_added'][0],
                 children['children_list'][0]):
        scores = tuple(item[name] for name in RATING_PARAMETERS)
        assert scores == ('', '', '', 0)


def test_cached_metadata_fills_missing_provider_ratings(app_config, tmp_path):
    app_config.CACHE_DIR = str(tmp_path)
    folder = tmp_path / 'session_metadata'
    folder.mkdir()
    (folder / 'metadata-sessionKey-1.json').write_text(
        '{"rating": "7.2", "imdb_rating": 7.2}')
    metadata = pmsconnect.PmsConnect().get_metadata_details(
        cache_key='1', return_cache=True)
    scores = tuple(metadata[name] for name in RATING_PARAMETERS)
    assert scores == (7.2, '', '', '')


def test_invalid_direct_score_uses_legacy_value(movie_parameters):
    params = movie_parameters(
        'audienceRatingImage="themoviedb://image.rating" audienceRating="7.0"',
        '''<Rating image="themoviedb://image.rating"
                   type="audience" value="bad"/>''')
    assert rating_text(params, 'email') == 'TMDB 70%'


def test_invalid_and_nested_ratings_are_omitted(movie_parameters):
    params = movie_parameters(children="""
        <Rating image="rottentomatoes://image.rating.ripe"
                type="critic" value="bad"/>
        <Rating image="rottentomatoes://image.rating.upright"
                type="audience" value="11"/>
        <Rating image="themoviedb://image.rating" type="audience" value="NaN"/>
        <Extras>
            <Video>
                <Rating image="imdb://image.rating"
                        type="audience" value="7.1"/>
                <Rating image="themoviedb://image.rating"
                        type="audience" value="8.4"/>
            </Video>
        </Extras>
    """)
    assert tuple(params[name] for name in RATING_PARAMETERS) == ('', '', '', '')
