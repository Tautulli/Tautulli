"""Provider-specific ratings in media notification templates and filters."""

import json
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


def rating_notifier(conditions, logic=''):
    notifier_id = notifiers.add_notifier_config(
        agent_id=notifiers.AGENT_IDS['email'])
    assert notifiers.set_notifier_config(
        notifier_id=notifier_id, custom_conditions=json.dumps(conditions),
        custom_conditions_logic=logic)
    return notifier_id


@pytest.mark.parametrize('parameter', RATING_PARAMETERS)
@pytest.mark.parametrize('operator, value', [
    ('is', '0'),
    ('is less than', '5'),
])
def test_rating_filters_distinguish_missing_from_zero(
        app_db, parameter, operator, value):
    notifier_id = rating_notifier([
        {'parameter': parameter, 'operator': operator, 'value': [value]},
    ])
    matches = notification_handler.notify_custom_conditions
    assert matches(notifier_id, {parameter: ''}) is False
    assert matches(notifier_id, {parameter: None}) is False
    assert matches(notifier_id, {parameter: 0}) is True
    assert matches(notifier_id, {parameter: 8}) is False


def test_missing_rating_only_fails_its_own_condition(app_db):
    notifier_id = rating_notifier([
        {'parameter': 'themoviedb_rating', 'operator': 'is not',
         'value': ['50']},
        {'parameter': 'media_type', 'operator': 'is', 'value': ['movie']},
    ], logic='{1} or {2}')
    matches = notification_handler.notify_custom_conditions
    assert matches(notifier_id, {'media_type': 'movie'}) is True
    assert matches(notifier_id, {'media_type': 'show'}) is False


@pytest.mark.parametrize('parameter', ['imdb_rating', 'themoviedb_rating'])
@pytest.mark.parametrize('operator, values, expected', [
    ('is', ['~'], (True, False, False)),
    ('is not', ['~'], (False, True, True)),
    ('is', ['~', '8'], (True, False, True)),
    ('is not', ['~', '8'], (False, True, False)),
    ('is greater than', ['~'], (False, False, False)),
])
def test_rating_filters_handle_explicit_empty_values(
        app_db, parameter, operator, values, expected):
    notifier_id = rating_notifier([
        {'parameter': parameter, 'operator': operator, 'value': values},
    ])
    matches = notification_handler.notify_custom_conditions
    assert tuple(matches(notifier_id, {parameter: score})
                 for score in ('', 0, 8)) == expected
