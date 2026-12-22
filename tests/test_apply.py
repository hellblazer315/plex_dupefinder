import csv
import json

import pytest
from conftest import GOOD, episode, media, movie

from plan import PlanError, plan_servers, read_plan


@pytest.fixture
def edit(world):
    """Write a report of the current items, change it, and return its path."""
    def go(change=None, kind="csv", **actions):
        """actions: a3='delete' marks copy 3 on all of its rows."""
        path = world.dir / ("plan." + kind)
        world.run("--auto", "--" + kind, str(path))
        if kind == "json":
            data = json.loads(path.read_text(encoding="utf-8"))
            rows = [f for t in data["titles"] for f in t["files"]]
        else:
            with open(path, encoding="utf-8-sig", newline="") as fp:
                rows = list(csv.DictReader(fp))
        for row in rows:
            row["action"] = actions.get("a%s" % row["plex_media_id"], row["action"])
        if change:
            rows = change(rows) or rows
        if kind == "json":
            path.write_text(json.dumps(data), encoding="utf-8")
        else:
            with open(path, "w", encoding="utf-8-sig", newline="") as fp:
                writer = csv.DictWriter(fp, list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
        return str(path)
    return go


@pytest.mark.parametrize("kind", ["csv", "json"])
def test_edits_are_carried_out(pair, edit, kind):
    """The tool would keep 1. The person decided otherwise, in a sheet that may use any case."""
    path = edit(kind=kind, a1="Delete", a2=" keep ")
    assert pair.dry("--apply", path) == {1: "would_delete", 2: "keep"} and pair.deleted == []
    pair.run("--apply", path, "--delete")
    assert pair.deleted == [1] and pair.actions == {1: "deleted", 2: "keep"}
    assert "sonarr tracks this file and may download" in pair.output


def test_works_without_sonarr(pair, edit):
    path = edit(a1="delete", a2="keep")
    pair.run("--apply", path, "--delete", arr=False)
    assert pair.deleted == [1] and "tracks this file" not in pair.output


def test_both_locks_still_apply(pair, edit):
    path = edit()
    for args, runtime in (((), {}), (("--delete",), {"DRY_RUN": True}), (("--delete", "--dry-run"), {})):
        pair.run("--apply", path, *args, runtime=runtime)
        assert pair.deleted == [] and pair.actions == {1: "keep", 2: "would_delete"}


def test_only_edited(pair, edit):
    path = edit()
    pair.run("--apply", path, "--only-edited", "--delete")
    assert pair.deleted == []
    path = edit(a2="delete")
    pair.run("--apply", path, "--only-edited", "--delete")
    assert pair.deleted == [2]


@pytest.mark.parametrize("actions, change", [
    ({"a2": "review"}, None),
    ({"a2": ""}, None),
    ({}, lambda rows: rows[:1]),  # the row was removed
])
def test_unmarked_copies_are_left_alone(pair, edit, actions, change):
    pair.run("--apply", edit(change, **actions), "--delete")
    assert pair.deleted == []


def unchanged(world):
    pass


def bigger(copy):
    def go(world):
        world.items[0].media[copy].parts[0].size += 1
    return go


def missing(world):
    world.items[0].media[0].parts[0].exists = False


def unreadable(world):
    world.items[0].media[1].parts[0].accessible = False


def replaced(world):
    """The kept copy disappears between the scan and the deletion."""
    item = world.items[0]
    both = item.media

    def reload(timeout):
        item.media = both[1:]
    item.reload = reload


def unreachable(world):
    def reload(timeout):
        raise OSError("timeout")
    world.items[0].reload = reload


@pytest.mark.parametrize("after, actions, reason", [
    (unchanged, {"a1": "delete"}, "no copy is marked keep"),
    (unchanged, {"a1": "review"}, "no copy is marked keep"),
    (bigger(0), {}, "marked keep has changed"),
    (bigger(1), {}, "marked delete has changed"),
    (unreadable, {}, "cannot be read"),
    (missing, {}, "missing"),
    (replaced, {}, "changed during this run"),
    (unreachable, {}, "could not check"),
])
def test_nothing_is_deleted_when_in_doubt(pair, edit, after, actions, reason):
    path = edit(**actions)
    after(pair)
    pair.run("--apply", path, "--delete")
    assert pair.deleted == [] and reason in pair.output
    assert pair.report["titles"][0]["outcome"] == "not_applied"


def test_one_file_reached_by_two_paths(world, edit):
    world.items = [episode(media(1, GOOD), media(2, GOOD, folder="Alias"))]
    world.run("--apply", edit(a1="keep", a2="delete"), "--delete")
    assert world.deleted == [] and "two paths" in world.output


def test_a_copy_plex_added_later_is_kept_but_does_not_count_as_the_kept_one(pair, edit):
    path = edit()
    pair.items = [episode(pair.items[0].media[1], media(3, "Show S01E01 new.mkv"))]
    pair.run("--apply", path, "--delete")
    assert pair.deleted == [] and "no copy is marked keep" in pair.output


def test_titles_plex_merged_after_the_report(world, edit):
    films = [media(i, "Film %d.mkv" % i, folder="F", size=i * 10 ** 9) for i in (1, 2, 3, 4)]
    world.items = [movie(*films[:2], key="/library/metadata/1", title="A"),
                   movie(*films[2:], key="/library/metadata/2", title="B")]
    path = edit(a1="keep", a2="review", a3="delete", a4="keep")
    world.items = [movie(films[0], films[2], key="/library/metadata/1", title="A")]
    world.run("--apply", path, "--delete", arr=False)
    assert world.deleted == [] and "different titles" in world.output


def test_no_longer_a_duplicate(pair, edit):
    path = edit()
    pair.items = []
    pair.run("--apply", path, "--delete")
    assert pair.code == 0 and pair.deleted == [] and "no longer a duplicate" in pair.output


def test_skip_list(pair, edit):
    pair.run("--apply", edit(), "--delete", SKIP_LIST=["EDITH"])
    assert pair.deleted == [] and "in SKIP_LIST" in pair.output


def test_sonarr_error_stops_only_that_title(pair, edit):
    path = edit()
    pair.fail = {"series": 500}
    pair.run("--apply", path, "--delete")
    assert pair.deleted == [] and "HTTP 500" in pair.output


def double(world, second=True):
    """One file holds episodes 1 and 2. Each also has a file of its own."""
    both = media(1, "Show S01E01-E02.mkv")
    world.items = [episode(both, media(2, "Show S01E01.mkv"))]
    if second:
        world.items.append(episode(both, media(3, "Show S01E02.mkv"), key="/library/metadata/2", number=2))


@pytest.mark.parametrize("marks, deleted", [
    ({"a1": "delete", "a2": "keep", "a3": "keep"}, [1]),
    ({"a1": "delete", "a2": "keep", "a3": "review"}, []),  # episode 2 would be lost
])
def test_file_with_two_episodes(world, edit, marks, deleted):
    double(world)
    world.run("--apply", edit(**marks), "--delete", arr=False)
    assert world.deleted == deleted


def test_file_with_two_episodes_marked_differently(world, edit):
    double(world)

    def change(rows):
        for row, action in zip(rows, ("delete", "keep", "keep", "delete")):
            row["action"] = action
    world.run("--apply", edit(change), "--delete", arr=False)
    assert world.deleted == [] and "not marked delete on all of its rows" in world.output


def test_file_with_an_episode_that_has_no_other_copy(world, edit):
    double(world, second=False)
    world.run("--apply", edit(a1="delete", a2="keep"), "--delete", arr=False)
    assert world.deleted == [] and "no other copy" in world.output


def test_both_files_hold_the_same_two_episodes(world, edit):
    world.items = [episode(media(1, "Show S01E01-02 a.mkv"), media(2, "Show S01E01-E02 b.mkv"))]
    world.run("--apply", edit(a1="keep", a2="delete"), "--delete", arr=False)
    assert world.deleted == [2]


def rename(rows):
    return [{("path" if k == "file" else k): v for k, v in r.items()} for r in rows]


@pytest.mark.parametrize("change, actions, reason", [
    (None, {"a2": "remove"}, "unknown action 'remove'"),
    (rename, {}, "missing columns: file"),
    (lambda rows: rows + rows[:1], {}, "same title and file"),
    (lambda rows: [dict(r, size_bytes="2.1E+09") for r in rows], {}, "not a whole number"),
])
def test_bad_files_are_refused(pair, edit, change, actions, reason):
    path = edit(change, **actions)
    pair.deleted = []
    pair.run("--apply", path, "--delete")
    assert pair.code != 0 and pair.deleted == [] and reason in str(pair.code)


def test_spreadsheet_formats(tmp_path):
    path = tmp_path / "p.csv"
    text = "library;title;action;file;size_bytes;plex_key\nTV;'=Café;keep;/a;5;/k\n;;;;;\n"
    path.write_text(text, encoding="utf-8-sig")
    assert [(r["title"], r["size"]) for r in read_plan(str(path))] == [("=Café", 5)]
    path.write_text(text, encoding="cp1252")
    with pytest.raises(PlanError, match="CSV UTF-8"):
        read_plan(str(path))


def test_report_is_not_overwritten(pair, edit):
    path = edit()
    pair.run("--apply", path, "--csv", path)
    assert "would overwrite" in str(pair.code)


def test_options_that_do_not_combine(pair, edit):
    path = edit()
    pair.run("--only-edited")
    assert pair.code == 2
    pair.run("--apply", path, runtime={"FIND_DUPLICATE_FILEPATHS_ONLY": True})
    assert "FIND_DUPLICATE_FILEPATHS_ONLY" in str(pair.code)


def test_plan_servers():
    rows = [{"server_group": "a", "mark": "keep"}, {"server_group": "b", "mark": "delete"}]
    assert plan_servers(rows, ["b", "a", "c"], None) == ["b", "a"]
    assert plan_servers(rows, ["b", "a"], ["a"]) == ["a"]
    assert plan_servers(rows[:1], [], None) == []
    for configured in ([], ["a"]):
        with pytest.raises(PlanError):
            plan_servers(rows, configured, None)
    with pytest.raises(PlanError):
        plan_servers([{"server_group": "", "mark": "keep"}], ["a", "b"], None)


def test_reports_with_the_old_column_names_still_work(tmp_path):
    old = {"server": "one", "library": "Lib", "title": "Film", "action": "delete", "file": "/a.mkv", "size_bytes": 5, "plex_key": "k"}
    with open(tmp_path / "old.csv", "w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, list(old))
        writer.writeheader()
        writer.writerow(old)
    (tmp_path / "old.json").write_text(json.dumps({"meta": {"server": "one"}, "titles": [
        {"library": "Lib", "title": "Film", "files": [dict(old, file=["/a.mkv"])]}]}))
    for name in ("old.csv", "old.json"):
        assert [r["server_group"] for r in read_plan(str(tmp_path / name))] == ["one"]
