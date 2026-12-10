"""Provider-specific ratings in media notification templates."""

import unittest
from unittest.mock import patch
from xml.dom.minidom import parseString

import plexpy
from plexpy import activity_processor, notification_handler, notifiers
from plexpy import pmsconnect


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
)
RATING_TEXT = ('{IMDb <imdb_rating>/10} '
               '{🍅 <rotten_tomatoes_critic_rating>%} '
               '{🍿 <rotten_tomatoes_audience_rating>%}')


class NotificationRatingsTest(unittest.TestCase):
    def setUp(self):
        config = patch.object(
            plexpy, 'CONFIG', plexpy.config.Config(None, is_import=True)
        )
        config.start()
        self.addCleanup(config.stop)

    def movie_parameters(self, attributes='', children=''):
        xml = parseString(f"""
            <MediaContainer size="1" librarySectionTitle="Movies">
                <Video type="movie" ratingKey="42" title="Wildwood"
                       year="2026" {attributes}>
                    {children}
                </Video>
            </MediaContainer>
        """)
        timeline = pmsconnect.PmsConnect().get_metadata_details(
            rating_key='42', metadata_xml=xml
        )
        with patch.object(
            activity_processor.ActivityProcessor, 'get_sessions',
            return_value=[],
        ):
            return notification_handler.build_media_notify_params(
                notify_action='on_created', timeline=timeline
            )

    def test_provider_scores_in_notification_text(self):
        params = self.movie_parameters(
            'audienceRatingImage="imdb://image.rating" audienceRating="5"',
            RATINGS,
        )
        for agent in ('email', 'discord', 'slack', 'telegram'):
            with self.subTest(agent=agent):
                _, body, _ = notification_handler.build_notify_text(
                    body=RATING_TEXT, notify_action='on_created',
                    parameters=params, agent_id=notifiers.AGENT_IDS[agent],
                )
                self.assertEqual(body, 'IMDb 8.6/10 🍅 97% 🍿 96%')

    def test_template_hides_missing_labels_and_keeps_zero(self):
        params = self.movie_parameters(children='''
            <Rating image="rottentomatoes://image.rating.rotten"
                    type="critic" value="0"/>
        ''')
        _, body, _ = notification_handler.build_notify_text(
            body=RATING_TEXT, notify_action='on_created',
            parameters=params, agent_id=notifiers.AGENT_IDS['email'],
        )
        self.assertEqual(body.strip(), '🍅 0%')

    def test_legacy_scores_require_an_identified_provider(self):
        cases = (
            ('ratingImage="imdb://image.rating" rating="7.3"', (7.3, '', '')),
            (
                'ratingImage="rottentomatoes://image.rating.rotten" '
                'rating="3.2" '
                'audienceRatingImage="rottentomatoes://image.rating.spilled" '
                'audienceRating="4.1"',
                ('', 32, 41),
            ),
            (
                'rating="8.6" audienceRatingImage="themoviedb://image.rating" '
                'audienceRating="9.6"',
                ('', '', ''),
            ),
        )
        for attributes, expected in cases:
            with self.subTest(attributes=attributes):
                params = self.movie_parameters(attributes)
                scores = tuple(params[name] for name in RATING_PARAMETERS)
                self.assertEqual(scores, expected)

    def test_missing_invalid_and_nested_ratings_are_omitted(self):
        params = self.movie_parameters(children="""
            <Rating image="rottentomatoes://image.rating.ripe"
                    type="critic" value="bad"/>
            <Rating image="rottentomatoes://image.rating.upright"
                    type="audience" value="11"/>
            <Extras>
                <Video>
                    <Rating image="imdb://image.rating"
                            type="audience" value="7.1"/>
                </Video>
            </Extras>
        """)
        scores = tuple(params[name] for name in RATING_PARAMETERS)
        self.assertEqual(scores, ('', '', ''))
