from app.encoder.joblogs import JobLogs


def test_append_attempt_adds_header_and_keeps_previous(tmp_path):
    logs = JobLogs(str(tmp_path / "logs"))
    assert logs.read("j1") is None
    assert not logs.exists("j1")
    logs.append_attempt("j1", 1, "failed", "first output\n\n")
    logs.append_attempt("j1", 2, "done", "second output")
    text = logs.read("j1")
    assert text == (
        "=== Attempt 1 (failed) ===\nfirst output\n\n"
        "=== Attempt 2 (done) ===\nsecond output\n\n"
    )
    assert logs.exists("j1")
    assert logs.path("j1").endswith("j1.log")
    assert sorted(p.name for p in (tmp_path / "logs").iterdir()) == ["j1.log"]


def test_delete_missing_is_noop(tmp_path):
    logs = JobLogs(str(tmp_path / "logs"))
    logs.delete("nope")
    logs.append_attempt("j1", 1, "x", "y")
    logs.delete("j1")
    assert not logs.exists("j1")


def test_has_remote_section_matches_only_that_remote_id(tmp_path):
    logs = JobLogs(str(tmp_path / "logs"))
    logs.append_attempt("j1", 2, "completed", "out", "abc")
    assert logs.read("j1").startswith("=== Attempt 2 (completed) [remote abc] ===\n")
    assert logs.has_remote_section("j1", "abc")
    assert not logs.has_remote_section("j1", "ab")
    assert not logs.has_remote_section("j2", "abc")


def test_path_rejects_ids_that_escape_the_log_dir(tmp_path):
    import pytest

    logs = JobLogs(str(tmp_path / "logs"))
    for bad in ("", ".", "..", "../x", "a/b", "/etc/passwd"):
        with pytest.raises(ValueError):
            logs.path(bad)
        assert logs.read(bad) is None
        logs.delete(bad)  # no-op, never raises


def test_path_rejects_log_symlinked_outside_the_dir(tmp_path):
    import os

    import pytest

    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    try:
        os.symlink(outside, log_dir / "j1.log")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    logs = JobLogs(str(log_dir))
    with pytest.raises(ValueError):
        logs.path("j1")
    logs.delete("j1")
    assert outside.read_text() == "keep me"
