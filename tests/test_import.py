import csv
from unittest import mock

import pytest
from conftest import GOOD, episode, media, movie

from arr import ArrClient, ArrError

OLD = "Show S01E01 [WEBDL-1080p, FLUX].mkv"
IMPORT = {"IMPORT_KEPT_FILE": True}


@pytest.fixture
def swap(world):
    """Sonarr tracks copy 1. The person keeps copy 2 instead."""
    first, second = media(1, GOOD), media(2, OLD)
    world.items = [episode(first, second)]
    world.track(first)
    return world


def apply(world, *args, kind=episode, rules=IMPORT, marks=("delete", "keep", "keep"), **kwargs):
    path = world.dir / "plan.csv"
    world.run("--auto", "--csv", str(path), arr=False)
    with open(path, encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.DictReader(fp))
    for row in rows:
        row["action"] = marks[int(row["plex_media_id"]) - 1]
    with open(path, "w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    world.calls = []
    world.run("--apply", str(path), *args, rules=rules, **kwargs)
    return [c[1] if c[0] == "DELETE" else c[1]["name"] for c in world.calls]


def test_import_then_delete_then_rescan(swap):
    assert apply(swap, "--delete") == ["ManualImport", 1, "RescanSeries"]
    command = swap.calls[0][1]
    assert command["importMode"] == "copy" and command["files"] == [{
        "path": "/data/Show/Season 01/" + OLD, "seriesId": 5, "episodeIds": [101, 102], "releaseGroup": "FLUX",
        "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": [{"id": 1}], "indexerFlags": 0}]
    assert {f["plex_media_id"]: f["arr_tracked"] for f in swap.files} == {1: False, 2: True}


def test_radarr(world):
    first, second = media(1, "Film a.mkv", folder="."), media(2, "Film b.mkv", folder=".")
    for copy in (first, second):
        copy.parts[0].file = copy.parts[0].file.replace("/./", "/")
    world.items = [movie(first, second)]
    world.track(first)
    assert apply(world, "--delete") == ["ManualImport", 1, "RescanMovie"]
    assert world.calls[0][1]["files"][0]["movieId"] == 5 and world.calls[2][1]["movieId"] == 5


def test_preview_changes_nothing(swap):
    assert apply(swap) == [] and "would import the kept file into sonarr first" in swap.output
    swap.candidate = {"size": 1}
    assert apply(swap) == [] and "Not applied: sonarr does not see the kept file" in swap.output


def test_off_by_default(swap):
    assert apply(swap, "--delete", rules={}) == [1] and "may download the title again" in swap.output


def test_not_used_without_sonarr(swap):
    assert apply(swap, "--delete", arr=False) == [1]


def test_nothing_to_import_when_the_tracked_file_stays(swap):
    assert apply(swap, "--delete", marks=("keep", "delete")) == [2]


@pytest.mark.parametrize("candidate, reason", [
    ({"size": 1}, "does not see the kept file"),
    ({"series": {"id": 6}}, "another title"),
    ({"series": None}, "another title"),
    ({"quality": {"quality": {"name": "Unknown"}}}, "cannot tell the quality"),
    ({"episodes": [{"id": 101}]}, "all episodes"),
])
def test_doubtful_imports_are_not_made(swap, candidate, reason):
    swap.candidate = candidate
    assert apply(swap, "--delete") == [] and reason in swap.output


@pytest.mark.parametrize("name, imported", [(OLD, True), ("Show S01E02 [WEBDL-1080p, FLUX].mkv", False)])
def test_file_that_sonarr_already_has_a_record_of(swap, name, imported):
    """Manual import then answers without quality, series or episodes."""
    path = "/data/Show/Season 01/" + name
    swap.items[0].media[1].parts[0].file = "/tv/Show/Season 01/" + name
    swap.candidate = {"quality": None, "series": None, "episodes": None}
    swap.known = [{"id": 4, "path": path, "relativePath": "Season 01/" + name, "languages": [{"id": 1}],
                   "quality": {"quality": {"name": "WEBDL-1080p"}}, "releaseGroup": "FLUX"}]
    swap.episode_files = {2: 0}
    calls = apply(swap, "--delete")
    assert calls == (["ManualImport", 1, "RescanSeries"] if imported else [])
    if imported:
        assert swap.calls[0][1]["files"][0]["episodeIds"] == [101]


def test_failed_import_deletes_nothing(swap):
    swap.fail = {"command": 500}
    assert 1 not in apply(swap, "--delete") and "Not applied: sonarr returned HTTP 500" in swap.output


def test_import_without_effect_deletes_nothing(swap):
    swap.obeys = False
    assert apply(swap, "--delete") == ["ManualImport"] and "did not switch" in swap.output


def test_two_kept_copies(swap):
    swap.items[0].media.append(media(3, "Show S01E01 other.mkv"))
    assert apply(swap, "--delete") == [] and "more than one copy is marked keep" in swap.output


@pytest.mark.parametrize("plex, folder, expected", [
    ("/storage/TV/Show/Season 01/a.mkv", "/data/Show", "/data/Show/Season 01/a.mkv"),
    ("/storage/TV/Show/Season 01/a.mkv", "/data/Show/", "/data/Show/Season 01/a.mkv"),
    ("/storage/TV/Show/a.mkv", "D:\\TV\\Show", "D:\\TV\\Show\\a.mkv"),
    ("/storage/TV/Other/a.mkv", "/data/Show", None),  # would count as a new download
    ("/storage/Show/Show/a.mkv", "/data/Show", None),  # not clear which folder is meant
])
def test_path_in_sonarr(plex, folder, expected):
    if expected:
        assert ArrClient._own_path(plex, folder) == expected
    else:
        with pytest.raises(ArrError):
            ArrClient._own_path(plex, folder)


@pytest.fixture
def better(world):
    """Sonarr tracks copy 1, but copy 2 has the better score."""
    first, second = media(1, "Show S01E01 [WEBDL-1080p]-EDITH.mkv"), media(2, OLD)
    world.items = [episode(first, second)]
    world.track(first)
    return world


def test_automatic_run_imports_the_better_copy_first(better):
    assert better.dry(rules=IMPORT) == {1: "would_delete", 2: "keep"} and better.calls == []
    assert "score (1700 vs 0); would import the kept file into sonarr first" in better.report["titles"][0]["reason"]
    assert better.live(rules=IMPORT) == [1]
    assert [c[1] if c[0] == "DELETE" else c[1]["name"] for c in better.calls] == ["ManualImport", 1, "RescanSeries"]
    assert {f["plex_media_id"]: f["arr_tracked"] for f in better.files} == {1: False, 2: True}


def test_automatic_run_leaves_it_for_review_by_default(better):
    assert better.live() == [] and better.calls == [] and "import it into sonarr before" in better.output


def test_automatic_run_with_a_doubtful_import(better):
    better.candidate = {"size": 1}
    for run in (better.dry, better.live):
        assert not run(rules=IMPORT) or better.actions == {1: "review", 2: "review"}
        assert "cannot be imported: sonarr does not see the kept file" in better.report["titles"][0]["reason"]
    assert better.calls == [] and [f["recommended_keep"] for f in better.files] == [False, True]


@pytest.mark.parametrize("change", [{"obeys": False}, {"fail": {"command": 500}}])
def test_automatic_run_with_a_failed_import_deletes_nothing(better, change):
    vars(better).update(change)
    assert better.live(rules=IMPORT) == [] and better.actions == {1: "review", 2: "review"}


def test_automatic_run_does_not_import_when_the_tracked_file_is_skipped(better):
    assert better.live(rules=IMPORT, SKIP_LIST=["EDITH"]) == [] and better.calls == []


def test_automatic_run_without_sonarr_imports_nothing(better):
    better.live(arr=False, rules=IMPORT)
    assert all(kind == "DELETE" for kind, _ in better.calls)


def rated(name, episodes=((1, 1),)):
    client = ArrClient("sonarr", "http://s", "k", {})
    client._parsed[name] = {"series": {"id": 5}, "parsedEpisodeInfo": {"quality": {"quality": {"name": "WEBDL-1080p"}}},
                            "episodes": [{"seasonNumber": s, "episodeNumber": e} for s, e in episodes]}
    client._episodes[5] = {(1, 1): {"id": 3}, (1, 2): {"id": 4}}
    client.full = []
    client.import_candidate = lambda part, *_: client.full.append(part["file"][0])
    return client


TITLE = {"id": 5, "path": "/data/Show"}


def check(client, name, folder="/tv/Show"):
    client.expect_import({"file": ["%s/%s" % (folder, name)], "file_size": 1, "season_number": 1, "episode_number": 1}, TITLE, {"id": 3})
    return len(client.full)


def test_one_full_check_per_title_in_a_dry_run():
    client = rated("a.mkv")
    assert [check(client, "a.mkv") for _ in range(3)] == [1, 1, 1]


@pytest.mark.parametrize("change", [
    {"series": {"id": 6}}, {"series": None}, {"parsedEpisodeInfo": None}, {"episodes": []},
    {"episodes": [{"seasonNumber": 1, "episodeNumber": 2}]}])
def test_doubt_about_the_name_means_a_full_check(change):
    client = rated("a.mkv")
    check(client, "a.mkv")
    client._parsed["a.mkv"].update(change)
    assert check(client, "a.mkv") == 2


def test_a_failed_full_check_does_not_count():
    client = rated("a.mkv")
    client.import_candidate = mock.Mock(side_effect=ArrError("no"))
    for _ in range(2):
        with pytest.raises(ArrError):
            check(client, "a.mkv")
    assert client.import_candidate.call_count == 2


def test_quick_check_still_wants_the_folder_of_the_title():
    client = rated("a.mkv")
    check(client, "a.mkv")
    with pytest.raises(ArrError):
        check(client, "a.mkv", "/tv/Other")


def test_preview_and_real_run_check_every_file(swap):
    path = swap.dir / "p.csv"
    swap.dry("--csv", str(path), rules=IMPORT)
    text = path.read_text(encoding="utf-8-sig").replace(",keep,", ",X,").replace(",would_delete,", ",keep,").replace(",X,", ",delete,")
    path.write_text(text, encoding="utf-8")
    with mock.patch.object(ArrClient, "expect_import", side_effect=AssertionError):
        swap.run("--apply", str(path), rules=IMPORT)
        assert "would import" in swap.output and swap.full_checks == 1
        swap.run("--apply", str(path), "--delete", rules=IMPORT)
        assert swap.full_checks == 2 and swap.deleted == [1]


@pytest.fixture
def no_file(better):
    """Sonarr knows the episode but has no file for it."""
    better.tracked = None
    better.episode_files = {1: 0, 2: 0}
    return better


def test_title_without_a_file_gets_the_best_copy(no_file):
    assert no_file.dry(rules=IMPORT) == {1: "would_delete", 2: "keep"} and no_file.calls == []
    reason = no_file.report["titles"][0]["reason"]
    assert reason.startswith("sonarr has no file yet; higher custom format score (1700 vs 0)") and "would import" in reason
    assert no_file.live(rules=IMPORT) == [1]
    assert [c[1] if c[0] == "DELETE" else c[1]["name"] for c in no_file.calls] == ["ManualImport", 1, "RescanSeries"]


def test_title_without_a_file_is_a_review_when_imports_are_off(no_file):
    assert no_file.live() == [] and "sonarr has no file for this title" in no_file.output


def test_title_without_a_file_does_not_take_over_another_episode(no_file):
    """The copy also holds episode 2, which has its own file."""
    no_file.episode_files = {1: 0, 2: 9}
    assert no_file.live(rules=IMPORT) == [] and "holds an episode that has another file" in no_file.output


def test_quick_check_without_a_tracked_file():
    client = rated("a.mkv", ((1, 1), (1, 2)))
    check(client, "a.mkv")
    part = {"file": ["/tv/Show/a.mkv"], "file_size": 1, "season_number": 1, "episode_number": 1}
    client.expect_import(part, TITLE, None)
    assert len(client.full) == 2  # both episodes have a file, so the name alone is not enough
    client._episodes[5] = {(1, 1): None, (1, 2): None}
    client.expect_import(part, TITLE, None)
    assert len(client.full) == 2


def test_nothing_is_imported_for_an_unknown_show(no_file):
    no_file.show_ids, no_file.series = ["tvdb://9"], {"path": "/data/Other"}
    no_file.live(rules=dict(IMPORT, UNTRACKED_USES_SCORE=True))
    assert all(kind == "DELETE" for kind, _ in no_file.calls)
