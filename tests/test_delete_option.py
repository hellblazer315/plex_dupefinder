import pytest


@pytest.mark.parametrize("args, dry_run", [
    ([], False), (["--delete"], True), (["--delete", "--dry-run"], False), (["--auto"], False)])
def test_dry_unless_both_locks_open(pair, args, dry_run):
    pair.run(*args, runtime={"DRY_RUN": dry_run})
    assert pair.deleted == [] and "Would delete: 1 files" in pair.output


def test_auto_does_not_prompt(pair):
    pair.run("--auto", runtime={"AUTO_DELETE": False})
    assert pair.code == 0 and "Would delete: 1 files" in pair.output


def test_dry_run_log_is_not_mistaken_for_deletions(pair):
    pair.run()
    log = (pair.dir / "decisions.log").read_text()
    assert "Would remove" in log and "Removing" not in log
