import pytest

from arr import ArrClient, ArrError


@pytest.mark.parametrize("current, ids, expected", [
    (13, [8, 13], 13),  # an older record is listed first
    (8, [8], 8),
    (None, [8], 8),
    (None, [8, 13], ArrError),
    (13, [8], ArrError),
])
def test_radarr_with_several_file_records(monkeypatch, current, ids, expected):
    client = ArrClient("radarr", "http://radarr", "key", {})
    answers = {"movie": [{"id": 5, "tmdbId": 77, "hasFile": True, "movieFileId": current}],
               "moviefile": [{"id": i} for i in ids]}
    monkeypatch.setattr(client, "get", lambda path, **_: answers[path])
    if expected is ArrError:
        with pytest.raises(ArrError):
            client.lookup({"tmdb_id": 77})
    else:
        assert client.lookup({"tmdb_id": 77})[1]["id"] == expected
