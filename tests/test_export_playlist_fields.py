"""get_export_fields offers the child fields of every type in sub_media_type.

A show with a sub_media_type lost its seasons and episodes fields. A playlist
with several types kept only the first type's fields. The user page exports
playlists as video,audio,photo, so its picker had no track or photo fields.
"""

import pytest

from plexpy import exporter


def fields(media_type, sub_media_type=None):
    result = exporter.get_custom_fields(media_type, sub_media_type)
    return {f['field'] for f in result['metadata_fields'] + result['media_info_fields']}


@pytest.mark.parametrize('sub_media_type', ['video', 'video,audio,photo'])
def test_show_ignores_sub_media_type(sub_media_type):
    assert fields('show', sub_media_type) == fields('show')
    assert any(f.startswith('seasons.episodes.') for f in fields('show', sub_media_type))


def test_playlist_with_all_types_offers_the_fields_of_each_type():
    single = fields('playlist', 'video') | fields('playlist', 'audio') | fields('playlist', 'photo')

    assert fields('playlist', 'video,audio,photo') == single
    assert 'items.hasSonicAnalysis' in single
    assert 'items.media.aperture' in single


@pytest.mark.parametrize('sub_media_type, field, absent', [
    ('video', 'items.media.videoResolution', 'items.hasSonicAnalysis'),
    ('audio', 'items.hasSonicAnalysis', 'items.media.videoResolution'),
    ('photo', 'items.media.aperture', 'items.hasSonicAnalysis'),
])
def test_playlist_with_one_type_offers_only_that_type(sub_media_type, field, absent):
    offered = fields('playlist', sub_media_type)

    assert field in offered
    assert absent not in offered


@pytest.mark.parametrize('sub_media_type', ['movie', 'show', 'artist', 'album', 'photoalbum'])
def test_collection_keeps_its_sub_media_type(sub_media_type):
    assert any(f.startswith('items.') for f in fields('collection', sub_media_type))
