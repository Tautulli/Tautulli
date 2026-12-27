"""Duration graphs credit each history row to its own bucket.

One movie play by one user resumes on another device. Both rows share
reference_id 20. Row 1 direct plays on Chrome at 1080 for 300 s. Row 2
transcodes on Roku from a 4k file to 720 for 500 s. Durations must not
depend on grouping. Play counts still do.
"""

import pytest

from plexpy import graphs, libraries

from tests.test_history_table import insert_history_row


@pytest.fixture
def resumed_play(app_db, monkeypatch):
    app_db.action("INSERT INTO users (user_id, username, friendly_name) VALUES (1, 'alice', 'Alice')")
    insert_history_row(app_db, 1, 20, 1, "alice", 1000, 1300, 100, "Movie", "movie", platform="Chrome")
    insert_history_row(app_db, 2, 20, 1, "alice", 1400, 1900, 100, "Movie", "movie", platform="Roku")
    app_db.action("UPDATE session_history SET transcode_decision = 'transcode' WHERE id = 2")
    app_db.action("UPDATE session_history_media_info SET video_full_resolution = '1080', "
                  "stream_video_full_resolution = '1080' WHERE id = 1")
    app_db.action("UPDATE session_history_media_info SET transcode_decision = 'transcode', "
                  "video_full_resolution = '4k', stream_video_full_resolution = '720' WHERE id = 2")
    monkeypatch.setattr(libraries, "has_library_type", lambda section_type: True)


def buckets(result):
    return {(category, s["name"]): s["data"][i]
            for s in result["series"] if s["name"] != "Total"
            for i, category in enumerate(result["categories"]) if s["data"][i]}


GRAPHS = {
    "get_total_plays_by_top_10_platforms": {("Chrome", "Movies"): 300, ("Roku", "Movies"): 500},
    "get_total_plays_per_stream_type": {("1970-01-01", "Direct Play"): 300, ("1970-01-01", "Transcode"): 500},
    "get_total_plays_by_source_resolution": {("1080", "Direct Play"): 300, ("4K", "Transcode"): 500},
    "get_total_plays_by_stream_resolution": {("1080", "Direct Play"): 300, ("720", "Transcode"): 500},
    "get_stream_type_by_top_10_platforms": {("Chrome", "Direct Play"): 300, ("Roku", "Transcode"): 500},
    "get_stream_type_by_top_10_users": {("Alice", "Direct Play"): 300, ("Alice", "Transcode"): 500},
}


@pytest.mark.parametrize("grouping", [0, 1])
@pytest.mark.parametrize("name", GRAPHS)
def test_duration_split_per_row(resumed_play, name, grouping):
    result = getattr(graphs.Graphs(), name)(time_range=36500, y_axis="duration", grouping=grouping)

    assert buckets(result) == GRAPHS[name]


@pytest.mark.parametrize("name", GRAPHS)
def test_plays_follow_grouping(resumed_play, name):
    def plays(grouping):
        result = getattr(graphs.Graphs(), name)(time_range=36500, y_axis="plays", grouping=grouping)
        return sum(buckets(result).values())

    assert plays(0) == 2
    assert plays(1) == 1
