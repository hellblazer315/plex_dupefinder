from unittest import mock

import pytest
from conftest import GB, GOOD, PLAIN, episode, media, movie


def test_tracked_file_is_kept(pair):
    assert pair.live() == [2]


def test_movies_use_radarr(world):
    good = media(1, "Film (2000) [WEBDL-1080p]-NTb.mkv")
    world.items = [movie(good, media(2, "Film (2000) [WEBDL-1080p]-EDITH.mkv"))]
    world.track(good)
    assert world.live() == [2]


def test_arr_error_never_falls_back_to_scoring(pair):
    pair.fail = {"episodefile": 500}
    assert pair.live() == []
    assert "HTTP 500" in pair.output


def test_arr_down_at_start_stops_the_run(pair):
    pair.fail = {"system/status": 401}
    assert pair.live() == [] and pair.code == 2


def test_arr_is_not_contacted_when_disabled(pair):
    with mock.patch.object(pair, "get", side_effect=AssertionError("contacted")) as get:
        assert pair.live(arr=False) == [2] and pair.code == 0
        pair.answers = ["b"]
        assert pair.live(arr=False, runtime={"AUTO_DELETE": False}) == [2]
    get.assert_not_called()


def test_arr_down_does_not_stop_runs_that_do_not_use_it(world):
    world.fail = {"system/status": 503}
    world.items = [episode(media(1, GOOD), media(2, PLAIN, size=0, exists=False))]
    assert world.live(runtime={"FIND_UNAVAILABLE": True, "SKIP_OTHER_DUPES": True}) == [2]
    world.items = [episode(media(1, GOOD), media(2, GOOD))]
    assert world.live(runtime={"FIND_DUPLICATE_FILEPATHS_ONLY": True}) == [2]


def test_no_tracked_file_does_not_crash(pair):
    pair.tracked = None
    pair.live()
    assert pair.code == 0


def test_same_title_is_not_lost(world):
    names = ["Film [WEBDL-1080p]-NTb.mkv", "Film [WEBDL-1080p]-EDITH.mkv"]
    world.items = [movie(media(1, names[0]), media(2, names[1]), key="/a"),
                   movie(media(3, names[0]), media(4, names[1]), key="/b")]
    world.items[1].media[1].parts[0].file = "/tv/Other/" + names[1]
    assert world.live(arr=False) == [2, 4]


def test_multi_episode_file_is_deleted_once(world):
    a, b = media(1, "Show S01E01-E02 [WEBDL-1080p]-NTb.mkv"), media(2, "Show S01E01-E02 [WEBDL-1080p]-EDITH.mkv")
    world.items = [episode(a, b), episode(a, b, key="/library/metadata/2", number=2)]
    world.track(a)
    assert world.live() == [2]


def test_removed_ts_is_not_kept_afterwards(world):
    """This used to be able to delete both copies."""
    ts, mkv = media(1, "Show S01E01 [HDTV-1080p].ts", size=9 * GB, bitrate=20000), media(2, PLAIN)
    world.items = [episode(ts, mkv)]
    world.track(ts)
    assert world.live(runtime={"FIND_EXTRA_TS": True}) == [1]


def test_unavailable_copy_is_removed_unless_skipped(world):
    world.items = [episode(media(1, GOOD), media(2, PLAIN, size=0, exists=False))]
    runtime = {"FIND_UNAVAILABLE": True, "SKIP_OTHER_DUPES": True}
    assert world.live(runtime=runtime) == [2]
    assert world.live(runtime=runtime, SKIP_LIST=["EDITH"]) == []


@pytest.mark.parametrize("answer, deleted", [
    ("b", [2]), ("2", [1]), ("r", [2]), ("0", []), ("zzz", []), ("7", [])])
def test_prompt(pair, answer, deleted):
    pair.answers = [answer]
    assert pair.live(runtime={"AUTO_DELETE": False}) == deleted


def test_r_without_a_tracked_file_deletes_nothing(pair):
    """This used to delete every copy."""
    pair.tracked, pair.answers = None, ["r"]
    assert pair.live(runtime={"AUTO_DELETE": False}) == []


def test_no_input_ends_cleanly(pair):
    assert pair.live(runtime={"AUTO_DELETE": False}) == [] and pair.code == 1


def test_token_is_not_shown_when_plex_fails(pair, caplog):
    pair.plex_error = ConnectionError("no route")
    pair.live()
    assert pair.code == 1 and "SECRET" not in pair.output
    assert "http://plex" in caplog.text and "SECRET" not in caplog.text
