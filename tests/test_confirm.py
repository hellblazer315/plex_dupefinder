"""A deletion only counts once Plex no longer lists the file."""
import pytest
import requests
from conftest import GOOD, PLAIN, episode, media


def test_plex_says_yes_but_keeps_listing_it(pair):
    pair.really_deletes = False
    pair.live()
    assert pair.actions == {1: "keep", 2: "delete_failed"}
    assert "Plex still lists it" in pair.output and "Deleted: 0 files" in pair.output


@pytest.mark.parametrize("answer", [404, 500, requests.Timeout()])
def test_the_result_counts_not_the_answer(pair, answer):
    """Plex may finish a request that timed out, or find the file gone already."""
    pair.delete_answer = lambda _: answer
    pair.live()
    assert pair.actions[2] == "deleted"
    pair.really_deletes = False
    pair.live()
    assert pair.actions[2] == "delete_failed"


def test_no_confirmation_is_not_a_success(pair):
    fetch = pair.fetch

    def broken(key):
        if pair.deleted:
            raise OSError("timeout")
        return fetch(key)
    pair.fetch = broken
    pair.live()
    assert pair.actions[2] == "delete_failed" and "did not confirm" in pair.output


@pytest.mark.parametrize("auto", [True, False])
def test_nothing_is_removed_when_the_kept_file_is_missing(pair, auto):
    """Plex can list a file that is no longer there. The other one is then the only copy."""
    pair.items[0].media[0].parts[0].exists = False
    pair.answers = ["1"]
    assert pair.live(runtime={"AUTO_DELETE": auto}) == []
    assert pair.actions == {1: "review", 2: "review"} and "missing" in pair.output


def test_a_leftover_entry_is_removed(pair):
    pair.items[0].media[1].parts[0].exists = False
    assert pair.live() == [2] and "Already gone from disk" in pair.output
    assert pair.actions == {1: "keep", 2: "deleted"}


def test_the_entry_under_a_second_episode_goes_too(world):
    """Plex gives a file with two episodes an entry under each. The file itself counts once."""
    names = "Show S01E01-E02 [WEBDL-1080p]-NTb.mkv", "Show S01E01-E02 [WEBDL-1080p]-EDITH.mkv"
    first, second = [media(i, n) for i, n in enumerate(names, 1)], [media(i, n) for i, n in enumerate(names, 3)]
    world.items = [episode(*first), episode(*second, key="/library/metadata/2", number=2)]
    world.track(first[0])
    assert world.live() == [2, 4] and "Deleted: 1 files" in world.output


def test_plex_drops_both_entries_at_once(world):
    copies = media(1, "Show S01E01-E02 [WEBDL-1080p]-NTb.mkv"), media(2, "Show S01E01-E02 [WEBDL-1080p]-EDITH.mkv")
    world.items = [episode(*copies), episode(*copies, key="/library/metadata/2", number=2)]
    world.track(copies[0])
    for item in world.items:
        item.reload = lambda timeout, item=item: setattr(item, "media", [c for c in item.media if c.id not in world.gone])
    assert world.live() == [2] and [f["action"] for f in world.files] == ["keep", "deleted"] * 2
