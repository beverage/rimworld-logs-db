"""Downloading one log: success, refusals, errors and the removed list."""

import gzip
import threading
import time

import pytest

from rimworld_logs_db import cli, download

BODY = b"hello log\n" * 1000
WEEK = "2026-W47"


@pytest.fixture
def queue(data, con, raw_host, monkeypatch):
    """A function that lists one log in the index, and scripts the raw host's replies for it."""
    monkeypatch.setattr(download, "FIRST_WAIT", 0.0)

    def add(name: str, *replies) -> None:
        raw_host.script[f"/{name}"] = list(replies)
        con.execute(
            "INSERT INTO gists (id, created_at, week, size, raw_url, uploader)"
            " VALUES (?, '2026-11-17T10:00:00Z', ?, ?, ?, 'hugslib')",
            (name, WEEK, len(BODY), f"http://raw.test/{name}"),
        )
        con.commit()

    return add


def states(con) -> dict[str, tuple[str, int]]:
    """Each log's state and how many runs have tried it."""
    return {row[0]: row[1:] for row in con.execute("SELECT id, state, attempts FROM gists")}


OK, BROKEN = (200, {}, BODY), (500, {}, b"")


def test_a_refusal_counts_once_per_pause():
    throttle = download.Throttle(rps=1000)
    assert throttle.refused("1") == 1
    # Requests already in flight come back refused during the pause; they are the same refusal.
    assert throttle.refused("1") == 1
    time.sleep(2.1)
    assert throttle.refused("0") == 2
    throttle.succeeded()
    assert throttle.refusals == 0


def test_a_log_is_staged_gzipped_with_its_size_and_hash(raw_host):
    raw_host.script["/ok"] = [(200, {}, BODY)]
    result = raw_host.fetch("/ok", len(BODY))
    assert (result.state, result.status, result.bytes) == ("fetched", 200, len(BODY))
    assert len(result.sha256) == 64
    with gzip.open(raw_host.staging / "2026-W47" / "ok.txt.gz") as staged:
        assert staged.read() == BODY


def test_a_missing_gist_is_marked_gone(raw_host):
    raw_host.script["/gone"] = [(404, {}, b"")]
    assert raw_host.fetch("/gone", len(BODY)).state == "gone"


def test_a_short_body_is_an_error_and_leaves_no_file(raw_host):
    raw_host.script["/short"] = [(200, {}, BODY[:100])]
    result = raw_host.fetch("/short", len(BODY))
    assert (result.state, result.error) == ("error", f"got 100 of {len(BODY)} bytes")
    assert list((raw_host.staging / "2026-W47").glob("short*")) == []


def test_a_log_over_the_size_limit_is_skipped_without_a_request(raw_host):
    assert raw_host.fetch("/never-requested", (64 << 20) + 1).state == "too_large"


def test_refusals_are_waited_out_then_the_download_succeeds(raw_host):
    refused = (429, {"Retry-After": "1"}, b"")
    raw_host.script["/twice"] = [refused, refused, (200, {}, BODY)]
    throttle = download.Throttle(rps=1000)
    began = time.monotonic()
    result = raw_host.fetch("/twice", len(BODY), throttle=throttle)
    assert result.state == "fetched"
    assert time.monotonic() - began >= 4.0
    assert throttle.refusals == 0


def test_five_refusals_in_a_row_stop_the_run_and_leave_the_log_pending(raw_host):
    raw_host.script["/always"] = [(429, {"Retry-After": "0"}, b"")]
    stop, throttle = threading.Event(), download.Throttle(rps=1000)
    result = raw_host.fetch("/always", len(BODY), stop=stop, throttle=throttle)
    assert stop.is_set()
    assert throttle.refusals == download.MAX_REFUSALS
    assert result.state is None


def test_a_server_error_is_retried_with_doubling_waits_then_recorded(raw_host):
    raw_host.script["/broken"] = [(500, {}, b"")]
    stop, waits = threading.Event(), []
    stop.wait = lambda seconds=None: waits.append(seconds) or False
    result = raw_host.fetch("/broken", len(BODY), stop=stop)
    assert (result.state, result.error) == ("error", "HTTP 500")
    assert [seconds for seconds in waits if seconds >= 1] == [2.0, 4.0, 8.0, 16.0]


def test_a_download_matching_a_removed_logs_content_is_discarded(data, con):
    staged = data / "again.txt.gz"
    staged.write_bytes(b"the same log under a new id")
    fetched = download.Download("7" * 32, "fetched", sha256="a" * 64)
    result = download.drop_if_removed(con, staged, fetched, {"a" * 64})
    assert result.state == "removed"
    assert not staged.exists()
    assert con.execute("SELECT sha256 FROM removed WHERE id = ?", ("7" * 32,)).fetchone() == ("a" * 64,)


def test_any_other_download_is_kept(data, con):
    staged = data / "kept.txt.gz"
    staged.write_bytes(b"an ordinary log")
    fetched = download.Download("6" * 32, "fetched", sha256="f" * 64)
    assert download.drop_if_removed(con, staged, fetched, {"a" * 64}) == fetched
    assert staged.exists()


def test_a_staging_link_whose_folder_is_gone_gets_its_folder_back(data, con, queue, tmp_path):
    # rimpi links staging into memory, and a restart empties it.
    memory = tmp_path / "memory" / "rimworld-logs-db" / "staging"
    (data / "staging").symlink_to(memory)
    queue("one", OK)
    assert download.fetch(data, rps=1000) == 0
    assert states(con) == {"one": ("fetched", 1)}
    assert (memory / WEEK / "one.txt.gz").is_file()
    assert (data / "staging").is_symlink()


def test_a_staging_folder_that_cannot_be_made_ends_the_run_and_keeps_the_queue(data, con, queue, tmp_path, capsys):
    (tmp_path / "file").write_text("not a folder")
    (data / "staging").symlink_to(tmp_path / "file" / "staging")
    queue("one", OK)
    assert cli.main(["--data", str(data), "fetch"]) == 1
    assert "error:" in capsys.readouterr().err
    assert states(con) == {"one": ("pending", 0)}


def test_a_failed_download_is_tried_again_by_the_next_run(data, con, queue):
    queue("good", OK)
    queue("flaky", *[BROKEN] * download.MAX_FAILURES, OK)
    assert download.fetch(data, week=WEEK, rps=1000) == 0
    assert states(con) == {"good": ("fetched", 1), "flaky": ("error", 1)}
    assert download.fetch(data, week=WEEK, rps=1000) == 0
    assert states(con)["flaky"] == ("fetched", 2)


def test_a_log_that_keeps_failing_is_left_alone_until_asked_for(data, con, queue):
    queue("bad", BROKEN)
    for _ in range(download.MAX_PASSES + 2):
        assert download.fetch(data, rps=1000) == 0
    assert states(con) == {"bad": ("error", download.MAX_PASSES)}
    assert download.fetch(data, rps=1000, retry_errors=True) == 0
    assert states(con) == {"bad": ("error", download.MAX_PASSES + 1)}


def test_a_run_where_no_download_works_stops_with_an_error_and_keeps_the_queue(data, con, queue, capsys):
    for number in range(40):
        queue(f"log{number}", BROKEN)
    assert download.fetch(data, rps=1000) == 3
    out, err = capsys.readouterr()
    assert "RESULT fetch failed asked=40 error=" in out
    assert "failed with: HTTP 500" in err
    assert set(states(con).values()) == {("pending", 0)}
    # It gave up early: the rest were never recorded.
    assert con.execute("SELECT COUNT(*) FROM gists WHERE fetched_at IS NULL").fetchone()[0] >= 20


def test_logs_of_the_wrong_length_run_out_of_tries_and_do_not_block_the_runs(data, con, queue):
    for number in range(download.ALL_FAILED + 5):
        queue(f"log{number}", (200, {}, BODY[:100]))
    for _ in range(download.MAX_PASSES + 1):
        assert download.fetch(data, rps=1000) == 0
    assert set(states(con).values()) == {("error", download.MAX_PASSES)}


def test_many_failures_after_a_download_worked_do_not_stop_the_run(data, con, queue):
    queue("good", OK)
    con.execute("UPDATE gists SET created_at = '2026-11-18T10:00:00Z'")
    for number in range(download.ALL_FAILED + 5):
        queue(f"log{number}", BROKEN)
    assert download.fetch(data, workers=1, rps=1000) == 0
    after = states(con)
    assert after.pop("good") == ("fetched", 1)
    assert set(after.values()) == {("error", 1)}
