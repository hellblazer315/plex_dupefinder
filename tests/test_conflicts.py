import json
import runpy
import sys
from types import SimpleNamespace as NS
from unittest import mock

import pytest
from conftest import GOOD, PLAIN, episode, media

from arr import recover_group
from conflicts import best_copy, compare, different_titles, episode_span, resolution_tier

REVIEW = {1: "review", 2: "review"}
RESOLVED = {1: "keep", 2: "would_delete"}


def tracked_and(world, other, **tracked):
    """Copy 1 is tracked, copy 2 is not."""
    first = media(1, **{"name": PLAIN, **tracked})
    world.items = [episode(first, media(2, **other))]
    world.track(first)
    return world


def test_score_and_group_are_reported(pair):
    pair.dry()
    assert (pair.files[0]["release_group"], pair.files[0]["arr_custom_format_score"]) == ("NTb", 1700)


def test_old_style_group_is_recovered(world):
    tracked_and(world, {"name": PLAIN}, name="Show S01E01 [WEBDL-1080p, FLUX].mkv")
    assert world.dry() == RESOLVED
    first = world.files[0]
    assert (first["release_group"], first["group_source"], first["arr_custom_format_score"]) == ("FLUX", "filename", 1700)


def test_unknown_group_is_not_penalised(world):
    """An old file without a group must not lose to a tracked one with half the bitrate."""
    tracked_and(world, {"name": "Show S01E01 [WEBDL-1080p].mkv", "bitrate": 8000}, bitrate=3000)
    assert world.live() == [] and world.actions == REVIEW
    assert "looks better" in world.output
    assert [f["recommended_keep"] for f in world.files] == [False, True]


def test_untracked_better_score_goes_to_review(world):
    assert tracked_and(world, {"name": GOOD}).dry() == REVIEW


def test_known_bad_group_stays_bad(world):
    assert tracked_and(world, {"name": "Show S01E01 [WEBDL-1080p, RARBG].mkv"}).dry() == RESOLVED


@pytest.mark.parametrize("change, reason", [
    ({"duration": 3000000}, "runtimes differ"),
    ({"duration": None}, "runtime unknown"),
    ({"name": "Show S01E01-E02 [WEBDL-1080p]-EDITH.mkv"}, "different episodes"),
    ({"name": GOOD, "folder": "Alias"}, "same name and size"),
    ({"folder": "Other (1997) {tvdb-9}"}, "folder names point to different titles (tvdb 8 vs 9)"),
])
@pytest.mark.parametrize("arr", [True, False])
def test_unsafe_pairs_go_to_review(world, change, reason, arr):
    tracked_and(world, {"name": PLAIN, **change}, name=GOOD, folder="Show (2014) {tvdb-8}")
    assert world.live(arr=arr) == [] and reason in world.output
    if "folder" in change:  # still a review when the tracked file is always kept
        assert world.live(arr=arr, rules={"ALWAYS_KEEP_TRACKED": True}) == []


@pytest.mark.parametrize("a, b, label", [
    ("/m/I Am Soldier (2014) {tmdb-259453}/a.mkv", "/m/I Know (1997) {tmdb-3597}/b.mkv", "tmdb"),
    ("/m/Film (2014) [tmdbid-1]/a.mkv", "/m/Film (2014) {tmdb-2}/b.mkv", "tmdb"),
    ("/m/Film [imdbid=tt1]/a.mkv", "/m/Film [imdb-tt2]/b.mkv", "imdb"),
    ("/m/Film (2014)/a.mkv", "/m/Film (1997) {tmdb-2}/b.mkv", "year"),
    ("/m/Film (2014).mkv", "/m/Film (1997).mkv", "year"),
    (r"D:\m\Film (2014)\a.mkv", r"D:\m\Film (1997)\b.mkv", "year"),
    # the same title, or nothing to go by
    ("/m/Film (2014) {tmdb-1}/a.mkv", "/m/stage/Film (2014) {tmdb-1}/b.mkv", None),
    ("/m/Film (2014) {tmdb-1}/a.mkv", "/4k/Film (2015) {tmdb-1}/b.mkv", None),
    ("/m/Film (2014) {tmdb-1}/a.mkv", "/m/Film (2014) {imdb-tt1}/b.mkv", None),
    ("/m/Film/a.mkv", "/m/Film (2014) {tmdb-1}/b.mkv", None),
    ("/tv/Show (2010) {tvdb-1}/Season 01/a.mkv", "/tv/Show (2010) {tvdb-1}/Show/Season 01/b.mkv", None),
    ("/tv/Show (2010)/Season 01 (2010)/a.mkv", "/tv/Show (2010)/Season 01 (2011)/b.mkv", None),
    ("/tv/Show (2010)/S01E01 (1985).mkv", "/tv/Show (2010)/Show (2010) S01E01.mkv", None),
])
def test_folder_names(a, b, label):
    found = different_titles([{"file": [a]}, {"file": [b]}])
    assert found is None if label is None else "(%s " % label in found


@pytest.mark.parametrize("better, rule, reason", [
    ({"bitrate": 11000}, {"REVIEW_BITRATE_RATIO": 0}, "bitrate"),
    ({"channels": 6}, {"REVIEW_SURROUND_LOSS": False}, "surround")])
def test_winner_that_loses_quality_goes_to_review(world, better, rule, reason):
    tracked_and(world, {"name": PLAIN, "channels": 2, **better}, name=GOOD, channels=2)
    assert world.dry() == REVIEW and reason in world.output
    assert world.dry(rules=rule) == RESOLVED


def test_untracked_titles_can_use_the_score(pair):
    pair.tracked = None
    assert pair.dry() == REVIEW and "has no file" in pair.output
    assert pair.dry(rules={"UNTRACKED_USES_SCORE": True}) == RESOLVED
    pair.fail = {"episodefile": 500}  # an error is still never a reason to fall back
    assert pair.dry(rules={"UNTRACKED_USES_SCORE": True}) == REVIEW


def test_always_keep_tracked(world):
    plain, good = media(1, PLAIN, bitrate=2000), media(2, GOOD, bitrate=9000)
    world.items = [episode(plain, good)]
    world.track(plain)
    assert world.live() == []
    assert world.live(rules={"ALWAYS_KEEP_TRACKED": True}) == [2]
    good.duration *= 2  # may be something else, so still a review
    assert world.live(rules={"ALWAYS_KEEP_TRACKED": True}) == []


def test_unknown_group_format_name_is_configurable(world):
    tracked_and(world, {"name": "Show S01E01 [WEBDL-1080p].mkv"})
    world.dry(rules={"UNKNOWN_GROUP_FORMATS": []})
    assert world.files[1]["arr_custom_format_score"] == -10000


def test_old_config_gets_new_settings_once(pair):
    pair.run()
    path = pair.dir / "config.json"
    old = json.loads(path.read_text())
    del old["SCORING"]["CONFLICTS"]["SOURCE_RANKS"]
    old["SCORING"]["CONFLICTS"]["PLACEHOLDER_GROUPS"] = []
    path.write_text(json.dumps(old))
    with mock.patch.object(sys, "argv", [str(pair.dir / "plex_dupefinder.py")]), pytest.raises(SystemExit):
        runpy.run_path(str(pair.dir / "config.py"))
    new = json.loads(path.read_text())["SCORING"]["CONFLICTS"]
    assert new["SOURCE_RANKS"]["remux"] == 5 and new["PLACEHOLDER_GROUPS"] == []


@pytest.mark.parametrize("name, group", [
    ("Bluey (2018) S03E46 - Slide [WEBDL-1080p, NTb].mkv", "NTb"),
    ("Show S01E01 [WEBDL-1080p, MiXED].mkv", None),
    ("65 (2023) - [Bluray-1080p, WiKi].mkv", "WiKi"),
    ("Show S01E01 [WEBDL-1080p, Sonarr].mkv", None),
    ("Show S01E01 [WEBDL-1080p, x264].mkv", None),
    ("Show S01E01 [one, two].mkv", None),
    ("101 Dalmatians (1996).mkv", None)])
def test_recover_group(name, group):
    scoring_name, found = recover_group(name, ["Sonarr", "mixed"])
    assert found == group
    assert scoring_name.endswith("]-%s.mkv" % group) if group else scoring_name == name


@pytest.mark.parametrize("name, span", [
    ("Show S01E01 x.mkv", (1, 1, 1)), ("Show S06E01-E04 - x.mkv", (6, 1, 4)), ("Show S01E01E02.mkv", (1, 1, 2)),
    ("Show S01E01-02.mkv", (1, 1, 2)), ("Show S01E01-1080p.mkv", (1, 1, 1)), ("Show 2020-01-02.mkv", None)])
def test_episode_span(name, span):
    assert episode_span(name) == span


@pytest.mark.parametrize("w, h, tier", [(1920, 804, 1080), (1440, 1080, 1080), (1280, 542, 720), (3840, 1600, 2160),
                                        (640, 480, 480), (0, 0, None)])
def test_resolution_tier(w, h, tier):
    assert resolution_tier({"video_width": w, "video_height": h}) == tier


def copy(cf=0, height=1080, group=True, **changes):
    return dict({"video_width": height * 16 // 9, "video_height": height, "video_codec": "h264", "video_bitrate": 5000,
                 "main_audio_channels": 6, "score": 100, "rating": {
                     "custom_format_score": cf, "group_known": group, "quality": "WEBDL-%dp" % height}}, **changes)


RULES = {"SOURCE_RANKS": {"bluray": 4, "web": 3}, "BITRATE_MARGIN_PERCENT": 25}


@pytest.mark.parametrize("a, b, verdict, reason", [
    # a negative score loses, whatever the resolution
    (copy(-10000, 1080), copy(0, 720), "other", "not negative (0 vs -10000)"),
    (copy(-10000, 1080), copy(0, 720, group=False), "other", "release group unknown"),
    (copy(1600, 1080), copy(-1, 2160), "first", "not negative (1600 vs -1)"),
    # otherwise the resolution comes first
    (copy(0, 1080), copy(1700, 720), "first", "higher resolution"),
    (copy(1700, 720), copy(0, 1080), "other", "higher resolution"),
    (copy(-10000, 1080), copy(-10, 720), "unclear", "both scores are negative"),
    # then the custom format score, then the file itself, then the dupefinder score
    (copy(0), copy(1700), "other", "higher custom format score"),
    (copy(video_bitrate=9000), copy(score=999), "first", "better bitrate"),
    (copy(video_bitrate=9000, main_audio_channels=2), copy(score=999), "other", "higher dupefinder score (999 vs 100)"),
    (copy(video_bitrate=9000, main_audio_channels=2, score=999), copy(), "first", "higher dupefinder score (999 vs 100)"),
    (copy(video_bitrate=9000, main_audio_channels=2), copy(), "unclear", "tied dupefinder scores"),
    (copy(), copy(score=999), "first", "no meaningful difference"),
])
def test_order_of_comparison(a, b, verdict, reason):
    found = compare(a, b, RULES)
    assert found[0] == verdict and reason in found[1]


@pytest.mark.parametrize("copies, best", [
    ((copy(-10000), copy(0), copy(1700)), 3),  # both others are better than the tracked one
    ((copy(-10000), copy(1700), copy(1700)), None),  # equally good, so either will do
    ((copy(1700), copy(0), copy(-10000)), 1),
    ((copy(0), copy(0), copy(1700)), 3),
])
def test_best_of_three(copies, best):
    parts = dict(enumerate(copies, 1))
    found = best_copy(parts, 1, RULES)[0]
    assert found == best if best else found in (2, 3)


@pytest.mark.parametrize("arr", [True, False])
def test_runtime_tolerance(world, arr):
    tracked_and(world, {"name": PLAIN, "duration": 2400000 * 0.94}, name=GOOD, bitrate=6000)
    assert world.dry(arr=arr) == RESOLVED and "runtimes differ by 6.0% (40.0 vs 37.6 min)" in world.output
    assert world.dry(arr=arr, rules={"RUNTIME_TOLERANCE_PERCENT": 5}) == REVIEW


def test_two_files_with_the_tracked_name(world):
    """The size tells which one is tracked."""
    tracked_and(world, {"name": GOOD, "folder": "stage", "size": 5, "bitrate": 1000}, name=GOOD)
    assert world.live() == [2] and [f["arr_tracked"] for f in world.files] == [True, False]
    world.tracked = NS(file=world.tracked.file, size=7)
    assert world.live() == [] and "more than one copy matches" in world.output


@pytest.mark.parametrize("plex, sonarr, found", [
    (["tvdb://123"], {}, True),
    (["imdb://tt5", "tmdb://6"], {"imdbId": "tt5", "path": "/data/Elsewhere"}, True),  # no TVDB id in Plex
    (["tmdb://6"], {"tmdbId": 6, "path": "/data/Elsewhere"}, True),
    ([], {}, True),  # no ids at all, but the files are in the folder Sonarr has for the show
    (["tmdb://6"], {"tmdbId": 0}, True),
    ([], {"path": "/data/Elsewhere"}, False),
    (["tvdb://9"], {}, False),  # the same folder, but Plex says it is another show
    (["imdb://tt5", "tmdb://6"], {"imdbId": "tt5", "tmdbId": 7}, False),
])
def test_finding_the_show(pair, plex, sonarr, found):
    pair.show_ids, pair.series = plex, sonarr
    assert pair.dry() == (RESOLVED if found else REVIEW)
    if not found:
        reason = pair.report["titles"][0]["reason"]
        assert "sonarr does not have this show" in reason
        assert all(i.split("://")[1] in reason for i in plex)


def test_episode_that_sonarr_does_not_have(pair):
    pair.items[0].parentIndex = 14
    first = "Plex lists these files as Show season 14 episode 1, but in sonarr there is no season 14 (the last one is 1)"
    pair.parsed_series = {"id": 6, "title": "Show (2023)"}
    pair.parsed_episodes = [{"seasonNumber": 1, "episodeNumber": 1, "hasFile": True}]
    assert pair.dry(rules={"IMPORT_KEPT_FILE": True}) == REVIEW
    reason = pair.report["titles"][0]["reason"]
    assert first in reason and "Show (2023) season 1 episode 1, which already has another file" in reason and "leftovers" in reason
    pair.parsed_episodes[0]["hasFile"] = False
    pair.dry()
    assert "has no file yet. If so, move the best copy" in pair.report["titles"][0]["reason"]
    pair.parsed_episodes = []
    pair.dry()
    assert "Refresh the show in sonarr" in pair.report["titles"][0]["reason"]
    pair.items[0].parentIndex, pair.items[0].index = 1, 12
    pair.dry()
    assert "season 1 has no episode 12" in pair.report["titles"][0]["reason"]
