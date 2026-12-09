"""Provider-specific ratings in media notification templates and Discord cards."""

import unittest
from unittest.mock import patch
from xml.dom.minidom import parseString

import plexpy
from plexpy import activity_processor, notification_handler, notifiers, pmsconnect


RATINGS = """
    <Rating image="imdb://image.rating" type="audience" value="8.6"/>
    <Rating image="rottentomatoes://image.rating.ripe" type="critic" value="9.7"/>
    <Rating image="rottentomatoes://image.rating.upright" type="audience" value="9.6"/>
    <Rating image="themoviedb://image.rating" type="audience" value="8.4"/>
"""
RATING_PARAMETERS = ('imdb_rating', 'rotten_tomatoes_critic_rating', 'rotten_tomatoes_audience_rating')
RATING_TEXT = ('{IMDb <imdb_rating>/10} '
               '{🍅 <rotten_tomatoes_critic_rating>%} '
               '{🍿 <rotten_tomatoes_audience_rating>%}')


class NotificationRatingsTest(unittest.TestCase):
    def setUp(self):
        config = patch.object(plexpy, 'CONFIG', plexpy.config.Config(None, is_import=True))
        config.start()
        self.addCleanup(config.stop)

    def movie_parameters(self, attributes='', children=''):
        xml = parseString(f"""
            <MediaContainer size="1" librarySectionTitle="Movies">
                <Video type="movie" ratingKey="42" title="Wildwood" year="2026" {attributes}>
                    {children}
                </Video>
            </MediaContainer>
        """)
        timeline = pmsconnect.PmsConnect().get_metadata_details(rating_key='42', metadata_xml=xml)
        with patch.object(activity_processor.ActivityProcessor, 'get_sessions', return_value=[]):
            return notification_handler.build_media_notify_params(notify_action='on_created', timeline=timeline)

    def discord_fields(self, parameters, **options):
        discord = notifiers.DISCORD({'incl_card': 1, 'movie_provider': 'plexweb', **options})
        with patch.object(notifiers.PrettyMetadata, 'get_image', return_value=None), \
             patch.object(discord, 'make_request') as request:
            discord.notify(subject='Recently Added', body='Wildwood was added.', parameters=parameters)
        embed = request.call_args.kwargs['json']['embeds'][0]
        return {field['name']: field['value'] for field in embed['fields']}

    def test_provider_scores_in_notification_text(self):
        params = self.movie_parameters('audienceRatingImage="imdb://image.rating" audienceRating="5"', RATINGS)
        for agent in ('email', 'discord', 'slack', 'telegram'):
            with self.subTest(agent=agent):
                _, body, _ = notification_handler.build_notify_text(
                    body=RATING_TEXT, notify_action='on_created', parameters=params, agent_id=notifiers.AGENT_IDS[agent])
                self.assertEqual(body, 'IMDb 8.6/10 🍅 97% 🍿 96%')

    def test_template_hides_missing_labels_and_keeps_zero(self):
        params = self.movie_parameters(children='''
            <Rating image="rottentomatoes://image.rating.rotten" type="critic" value="0"/>
        ''')
        _, body, _ = notification_handler.build_notify_text(
            body=RATING_TEXT, notify_action='on_created', parameters=params, agent_id=notifiers.AGENT_IDS['email'])
        self.assertEqual(body.strip(), '🍅 0%')

    def test_provider_scores_in_card(self):
        params = self.movie_parameters(children=RATINGS)
        options = {'incl_' + name: 1 for name in RATING_PARAMETERS}
        fields = self.discord_fields(params, **options)
        self.assertIn('View Details', fields)
        for score in ('⭐ IMDb **8.6/10**', '🍅 **97%**', '🍿 **96%**'):
            self.assertIn(score, fields['Ratings'])

    def test_legacy_scores_require_an_identified_provider(self):
        cases = (
            ('ratingImage="imdb://image.rating" rating="7.3"', (7.3, '', '')),
            ('ratingImage="rottentomatoes://image.rating.rotten" rating="3.2" '
             'audienceRatingImage="rottentomatoes://image.rating.spilled" audienceRating="4.1"', ('', 32, 41)),
            ('rating="8.6" audienceRatingImage="themoviedb://image.rating" audienceRating="9.6"', ('', '', '')),
        )
        for attributes, expected in cases:
            with self.subTest(attributes=attributes):
                params = self.movie_parameters(attributes)
                self.assertEqual(tuple(params[name] for name in RATING_PARAMETERS), expected)

    def test_missing_invalid_and_nested_ratings_are_omitted(self):
        params = self.movie_parameters(children="""
            <Rating image="rottentomatoes://image.rating.ripe" type="critic" value="bad"/>
            <Rating image="rottentomatoes://image.rating.upright" type="audience" value="11"/>
            <Extras><Video><Rating image="imdb://image.rating" type="audience" value="7.1"/></Video></Extras>
        """)
        self.assertEqual(tuple(params[name] for name in RATING_PARAMETERS), ('', '', ''))
        options = {'incl_' + name: 1 for name in RATING_PARAMETERS}
        self.assertNotIn('Ratings', self.discord_fields(params, **options))

    def test_card_shows_only_selected_scores_including_zero(self):
        params = self.movie_parameters(children=RATINGS.replace('value="9.6"', 'value="0"'))
        self.assertNotIn('Ratings', self.discord_fields(params))
        fields = self.discord_fields(params, incl_rotten_tomatoes_audience_rating=1)
        self.assertEqual(fields['Ratings'], '🍿 **0%**')
