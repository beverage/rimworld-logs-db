"""Choosing which week a run works on next."""

from rimworld_logs_db import cli, download, pipeline
from rimworld_logs_db.common import now_iso, week_of


def add(con, gist_id: str, created_at: str, state: str = "pending") -> None:
    """Put one listed gist in the index."""
    con.execute(
        "INSERT INTO gists (id, created_at, week, size, raw_url, uploader, state)"
        " VALUES (?, ?, ?, 10, 'u', 'hugslib', ?)",
        (gist_id, created_at, week_of(created_at), state),
    )
    con.commit()


def test_the_newest_finished_week_with_work_comes_first(con):
    add(con, "a", "2026-06-02T10:00:00Z")
    add(con, "b", "2026-08-04T10:00:00Z")
    add(con, "c", "2026-08-05T10:00:00Z", state="fetched")
    assert pipeline.next_week(con) == ("2026-W32", 1)


def test_a_week_with_nothing_left_to_do_is_passed_over(con):
    add(con, "a", "2026-06-02T10:00:00Z")
    add(con, "b", "2026-08-04T10:00:00Z", state="packed")
    assert pipeline.next_week(con) == ("2026-W23", 1)


def test_the_week_in_progress_is_left_alone(con):
    add(con, "a", now_iso())
    assert pipeline.next_week(con) is None


def test_weeks_older_than_the_bound_are_left_alone(con):
    add(con, "a", "2026-05-12T10:00:00Z")
    add(con, "b", "2026-05-19T10:00:00Z")
    assert pipeline.next_week(con, "2026-W21") == ("2026-W21", 1)
    assert pipeline.next_week(con, "2026-W22") is None


def test_since_takes_a_date_on_the_command_line():
    args = cli.build_parser().parse_args(["run", "--since", "2026-05-19"])
    assert args.since == "2026-05-19"
    assert week_of(f"{args.since}T00:00:00Z") == "2026-W21"


def test_a_part_packed_before_the_run_is_uploaded_and_counted(archive, folder_bucket, capsys):
    # The daily job packs the open week with `pack`, then lets `run` upload it.
    assert cli.main(["--data", str(archive.data), "run", "--no-supabase"]) == 0
    assert "RESULT run ok weeks_done=0 parts=1 log_index=6" in capsys.readouterr().out
    assert (folder_bucket.root / "logs" / archive.shard).is_file()


def test_a_finished_weeks_failed_download_is_tried_once_more_by_each_run(
    archive, folder_bucket, raw_host, monkeypatch, capsys
):
    monkeypatch.setattr(download, "FIRST_WAIT", 0.0)
    log = archive.make_log(9)
    # Enough refusals for one run to give up on it, and then the log.
    raw_host.script["/late"] = [*[(500, {}, b"")] * download.MAX_FAILURES, (200, {}, log)]
    archive.con.execute(
        "INSERT INTO gists (id, created_at, week, size, raw_url, uploader, state, attempts)"
        " VALUES ('late', '2026-09-30T10:00:00Z', ?, ?, 'http://raw.test/late', 'hugslib', 'error', 1)",
        (archive.week, len(log)),
    )
    archive.con.commit()
    command = ["--data", str(archive.data), "run", "--no-supabase"]
    assert cli.main(command) == 0
    assert archive.state("late") == "error"
    assert cli.main(command) == 0
    assert archive.state("late") == "packed"
    assert (folder_bucket.root / "logs" / f"week={archive.week}" / "part-001.parquet").is_file()


def test_a_run_ends_with_an_error_when_no_download_works(archive, folder_bucket, raw_host, monkeypatch, capsys):
    monkeypatch.setattr(download, "FIRST_WAIT", 0.0)
    for number in range(download.ALL_FAILED):
        raw_host.script[f"/log{number}"] = [(500, {}, b"")]
        add(archive.con, f"log{number}", "2026-08-04T10:00:00Z")
        archive.con.execute(
            "UPDATE gists SET raw_url = ? WHERE id = ?", (f"http://raw.test/log{number}", f"log{number}")
        )
    archive.con.commit()
    real_fetch = download.fetch

    def fetch_then_lose_the_bucket(*args, **options):
        code = real_fetch(*args, **options)
        monkeypatch.setattr(folder_bucket, "head_object", None)
        return code

    # The bucket is out of reach as well: the run still says how it ended.
    monkeypatch.setattr(download, "fetch", fetch_then_lose_the_bucket)
    assert cli.main(["--data", str(archive.data), "run", "--no-supabase"]) == 3
    assert "RESULT run stopped week=2026-W32" in capsys.readouterr().out
    assert archive.state("log0") == "pending"
