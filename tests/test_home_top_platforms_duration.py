"""The top_platforms home card sums duration per history row.

In duration mode each row keeps its own platform, and grouping changes only
the play count. In the first fixture one movie play resumes on another device.
Both rows share reference_id 20. Row 1 plays on Chrome for 300 s. Row 2 plays
on Roku for 500 s.
"""

import pytest

from plexpy import datafactory

from tests.test_history_table import insert_history_row


@pytest.fixture
def resumed_play(app_db):
    app_db.action("INSERT INTO users (user_id, username, friendly_name) VALUES (1, 'alice', 'Alice')")
    insert_history_row(app_db, 1, 20, 1, "alice", 1000, 1300, 100, "Movie", "movie", platform="Chrome")
    insert_history_row(app_db, 2, 20, 1, "alice", 1400, 1900, 100, "Movie", "movie", platform="Roku")


@pytest.mark.parametrize("stats_type, grouping, expected", [
    ("duration", 0, [("Roku", 1, 500), ("Chrome", 1, 300)]),
    ("duration", 1, [("Roku", 1, 500), ("Chrome", 1, 300)]),
    ("plays", 0, [("Roku", 1, 500), ("Chrome", 1, 300)]),
    ("plays", 1, [("Chrome", 1, 800)]),
])
def test_top_platforms_split_duration_per_row(resumed_play, stats_type, grouping, expected):
    # The rows are from 1970, so anchor the stats window at the epoch.
    stats = datafactory.DataFactory().get_home_stats(stats_cards=["top_platforms"], after="1970-01-01",
                                                     stats_type=stats_type, grouping=grouping)

    rows = [(row["platform"], row["total_plays"], row["total_duration"]) for row in stats[0]["rows"]]
    assert rows == expected


@pytest.fixture
def same_platform_resume(app_db):
    app_db.action("INSERT INTO users (user_id, username, friendly_name) VALUES (1, 'alice', 'Alice')")
    insert_history_row(app_db, 1, 20, 1, "alice", 1000, 1300, 100, "Movie", "movie", platform="Roku")
    insert_history_row(app_db, 2, 20, 1, "alice", 1400, 1900, 100, "Movie", "movie", platform="Roku")


@pytest.mark.parametrize("stats_type, grouping, expected", [
    ("plays", 0, [("Roku", 2, 800)]),
    ("plays", 1, [("Roku", 1, 800)]),
    ("duration", 0, [("Roku", 2, 800)]),
    ("duration", 1, [("Roku", 1, 800)]),
])
def test_top_platforms_count_grouped_plays(same_platform_resume, stats_type, grouping, expected):
    # With grouping on, a play resumed on the same Roku counts once in both modes.
    stats = datafactory.DataFactory().get_home_stats(stats_cards=["top_platforms"], after="1970-01-01",
                                                     stats_type=stats_type, grouping=grouping)

    rows = [(row["platform"], row["total_plays"], row["total_duration"]) for row in stats[0]["rows"]]
    assert rows == expected
