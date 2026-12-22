import csv
import json

from conftest import GB


def test_dry_run_writes_csv_and_json(pair):
    path = pair.dir / "sub" / "out.csv"
    assert pair.dry("--csv", str(path)) == {1: "keep", 2: "would_delete"}
    with open(path, encoding="utf-8-sig", newline="") as fp:
        assert [(r["action"], r["size_gb"], r["size_bytes"], r["duration_min"], r["duration_ms"])
                for r in csv.DictReader(fp)] == [
            ("keep", "2.00", str(2 * GB), "40.0", "2400000"), ("would_delete", "2.00", str(2 * GB), "40.0", "2400000")]
    with open(path, encoding="utf-8-sig", newline="") as fp:
        assert all(r["bitrate_mbps"] == "%.2f" % (int(r["bitrate_kbps"]) / 1000) != "0.00" for r in csv.DictReader(fp))
    meta = pair.report["meta"]
    assert meta["completed"] is True and meta["dry_run"] is True
    assert meta["totals"]["would_delete"] == {"files": 1, "size_bytes": 2 * GB}
    assert "SECRET" not in json.dumps(pair.report)


def test_real_run_reports_what_happened(pair):
    pair.live()
    assert pair.actions == {1: "keep", 2: "deleted"} and pair.report["meta"]["dry_run"] is False


def test_errors_are_reported_as_review(pair):
    pair.fail = {"episodefile": 500}
    assert pair.dry() == {1: "review", 2: "review"}


def test_report_is_written_when_the_run_stops_early(pair):
    pair.dry(runtime={"AUTO_DELETE": False})
    assert pair.report["meta"]["completed"] is False


def test_default_report_paths(pair):
    pair.run("--csv", "--json")
    assert sorted(p.suffix for p in (pair.dir / "reports").iterdir()) == [".csv", ".json"]


def test_csv_does_not_hold_formulas(pair):
    pair.items[0].grandparentTitle = "=HYPERLINK(1)"
    pair.dry("--csv", str(pair.dir / "out.csv"))
    assert "'=HYPERLINK(1)" in (pair.dir / "out.csv").read_text(encoding="utf-8-sig")


def test_csv_starts_with_what_helps_to_decide(pair):
    pair.dry("--csv", str(pair.dir / "out.csv"))
    with open(pair.dir / "out.csv", encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.DictReader(fp))
    assert list(rows[0])[:11] == ["server_group", "servers", "library", "title", "outcome", "action", "reason",
                                  "review_reason", "file", "arr_custom_format_score", "dupefinder_score"]
    assert rows[0]["review_reason"] == ""
    # JSON has the same names in the same order, apart from the readable copies of exact values
    assert list(pair.files[0]) == [c for c in rows[0] if c in pair.files[0]]
    assert set(rows[0]) - set(pair.files[0]) - set(pair.report["titles"][0]) == {
        "server_group", "review_reason", "duration_min", "bitrate_mbps", "size_gb"}
