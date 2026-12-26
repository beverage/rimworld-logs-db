"""The bucket's file with one row per log: what it holds, and when it is written again."""

import datetime as dt
import sqlite3

import pyarrow.parquet as pq
import pytest

from rimworld_logs_db import bucket, cli, log_index, removal, supabase
from rimworld_logs_db.common import OutOfDate, UploadError
from rimworld_logs_db.layout import LOG_INDEX_KEY, bucket_key

BUCKET = "stand-in"


@pytest.fixture
def pushed(archive, folder_bucket):
    """The archive after its part was pushed, with no log index yet. `update` writes one if it is due."""
    bucket.push_parts(archive.con, archive.data, folder_bucket, BUCKET, keep_local=False)
    archive.bucket = folder_bucket
    archive.file = folder_bucket.root / LOG_INDEX_KEY
    archive.update = lambda: log_index.update(archive.con, archive.data, folder_bucket, BUCKET)
    archive.rows = lambda: pq.read_table(archive.file).to_pylist()
    return archive


def test_it_says_what_the_logs_file_says(pushed):
    assert pushed.update() == 6
    stored = pq.read_table(pushed.bucket.root / bucket_key("logs", pushed.shard))
    shared = [name for name in log_index.SCHEMA.names if name in stored.schema.names]
    assert set(log_index.SCHEMA.names) - set(shared) <= {"week", "shard"}
    assert pq.read_table(pushed.file).select(shared).equals(stored.sort_by("id").select(shared))
    assert {(row["week"], row["shard"]) for row in pushed.rows()} == {(pushed.week, pushed.shard)}


def test_a_row_holds_the_logs_facts(pushed):
    pushed.con.execute(
        "UPDATE facts SET game_version = '1.6.4633', game_rev = 77, mod_count = 12, dlcs = 'Biotech,Royalty',"
        " trimmed = 1, line_count = 4321 WHERE id = ?",
        (pushed.ids.B,),
    )
    pushed.con.commit()
    pushed.update()
    row = pushed.rows()[1]
    assert row == {
        "id": pushed.ids.B,
        "hugslib_log_id": 2,
        "created_at": dt.datetime(2026, 9, 29, 10, 0, 1, tzinfo=dt.UTC),
        "week": "2026-W40",
        "size": len(pushed.texts[pushed.ids.B]),
        "uploader": "hugslib",
        "sha256": pushed.hashes[pushed.ids.B],
        "game_version": "1.6.4633",
        "game_rev": 77,
        "mod_count": 12,
        "dlcs": ["Biotech", "Royalty"],
        "trimmed": True,
        "line_count": 4321,
        "shard": pushed.shard,
    }


def test_rows_are_sorted_by_id_across_row_groups(pushed, monkeypatch):
    monkeypatch.setattr(log_index, "ROW_GROUP", 4)
    pushed.con.execute("UPDATE gists SET id = 'z' || id WHERE id = ?", (pushed.ids.A,))
    pushed.con.execute("UPDATE facts SET id = 'z' || id WHERE id = ?", (pushed.ids.A,))
    pushed.con.commit()
    pushed.update()
    ids = pushed.ids
    assert [row["id"] for row in pushed.rows()] == [ids.B, ids.C, ids.D, ids.E, ids.F, "z" + ids.A]
    assert pq.ParquetFile(pushed.file).metadata.num_row_groups == 2


def test_a_log_whose_part_is_not_in_the_bucket_is_left_out(archive, folder_bucket):
    # A row must never name a part that a reader cannot open.
    assert log_index.update(archive.con, archive.data, folder_bucket, BUCKET) == 0
    assert pq.read_table(folder_bucket.root / LOG_INDEX_KEY).num_rows == 0


def test_a_log_without_facts_is_kept_with_empty_ones(pushed):
    pushed.con.execute("DELETE FROM facts WHERE id = ?", (pushed.ids.A,))
    pushed.con.commit()
    assert pushed.update() == 6
    row = pushed.rows()[0]
    assert (row["id"], row["mod_count"], row["dlcs"], row["trimmed"]) == (pushed.ids.A, None, None, None)


def test_it_is_written_again_only_when_something_changed(pushed):
    assert [pushed.update(), pushed.update()] == [6, 0]
    pushed.con.execute("UPDATE gists SET synced = 0 WHERE id = ?", (pushed.ids.C,))
    pushed.con.commit()
    assert [pushed.update(), pushed.update()] == [6, 0]


def test_it_is_written_again_when_the_bucket_has_none(pushed):
    pushed.update()
    pushed.file.unlink()
    assert pushed.update() == 6
    assert pushed.file.is_file()


def test_a_write_that_is_cut_short_is_due_again(pushed, monkeypatch):
    def refuse(*args, **options):
        raise UploadError("cut off")

    with monkeypatch.context() as patch:
        patch.setattr(bucket, "upload_checked", refuse)
        with pytest.raises(UploadError):
            pushed.update()
    assert pushed.con.execute("SELECT SUM(synced) FROM gists").fetchone() == (0,)
    assert not pushed.con.in_transaction
    assert not (pushed.data / "log_index.parquet").exists()
    assert pushed.update() == 6
    assert not (pushed.data / "log_index.parquet").exists()


def test_a_removed_log_leaves_it(pushed):
    pushed.update()
    assert removal.remove(pushed.data, [pushed.ids.D], same_content=True, level=3) == 0
    ids = pushed.ids
    assert [row["id"] for row in pushed.rows()] == [ids.A, ids.B, ids.C, ids.F]
    assert pushed.update() == 0


def test_a_removal_that_stops_before_it_is_finished_by_the_next_run(pushed, monkeypatch, capsys):
    pushed.update()

    def stop(*args):
        raise UploadError("cut off")

    with monkeypatch.context() as patch:
        patch.setattr(log_index, "update", stop)
        with pytest.raises(UploadError):
            removal.remove(pushed.data, [pushed.ids.A], level=3)
    assert pushed.ids.A in [row["id"] for row in pushed.rows()]
    assert cli.main(["--data", str(pushed.data), "run"]) == 0
    assert "log_index=5" in capsys.readouterr().out
    assert pushed.ids.A not in [row["id"] for row in pushed.rows()]


def test_removing_the_log_again_finishes_a_removal_that_stopped(pushed, monkeypatch):
    pushed.update()

    def stop(*args):
        raise UploadError("cut off")

    with monkeypatch.context() as patch:
        patch.setattr(log_index, "update", stop)
        with pytest.raises(UploadError):
            removal.remove(pushed.data, [pushed.ids.A], level=3)
    assert pushed.ids.A in [row["id"] for row in pushed.rows()]
    assert removal.remove(pushed.data, [pushed.ids.A], level=3) == 0
    assert pushed.ids.A not in [row["id"] for row in pushed.rows()]


def test_a_removal_learned_from_supabase_leaves_it(pushed):
    pushed.update()
    gone = pushed.ids.A
    pushed.supabase.removed[gone] = {"id": gone, "sha256": None, "removed_at": "2026-11-19T00:00:00Z"}
    assert supabase.sync_removed(pushed.con, pushed.supabase.env, pushed.data) == (1, 0)
    assert pushed.update() == 5
    assert gone not in [row["id"] for row in pushed.rows()]


def test_the_command_writes_it(pushed, capsys):
    command = ["--data", str(pushed.data), "log-index"]
    assert cli.main(command) == 0
    assert "RESULT log-index ok logs=6" in capsys.readouterr().out
    assert cli.main(command) == 0
    assert "RESULT log-index ok logs=0" in capsys.readouterr().out


def test_an_index_behind_the_bucket_does_not_write_it(pushed):
    other = pushed.bucket.root / "logs" / "week=2026-W41" / "part-000.parquet"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"a part packed from another index")
    with pytest.raises(OutOfDate):
        log_index.refresh(pushed.data)
    assert not pushed.file.exists()


def test_a_run_backs_up_an_index_that_knows_what_was_written(archive, folder_bucket, capsys):
    assert cli.main(["--data", str(archive.data), "run"]) == 0
    assert "RESULT run ok weeks_done=0 parts=1 log_index=6" in capsys.readouterr().out
    copy = sqlite3.connect(folder_bucket.root / "state/index.sqlite")
    assert copy.execute("SELECT SUM(synced) FROM gists").fetchone() == (6,)
