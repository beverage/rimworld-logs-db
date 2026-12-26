"""Reading packed logs' mod lists again after a fix to the parser."""

import re
import sqlite3

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import make_log

from rimworld_logs_db import bucket, cli, index_db, log_index, packing, parsing, reparse
from rimworld_logs_db.common import OutOfDate
from rimworld_logs_db.layout import LOG_INDEX_KEY, bucket_key

BUCKET = "stand-in"
OLD_LINE = re.compile(r"^(?P<name>.*)\((?P<package>[^()\s]+)\)(?:\[[^\]]*\])?: ")
TWO_MARKS = b"Harmony(brrainz.harmony)[v:3.0][mv:3.0]: 0Harmony(1.0)\nRoyalty(Ludeon.RimWorld.Royalty)[v:1][mv:1]: x\n"


def make_marked(seed: int, marked: bool = True) -> bytes:
    """A log like `make_log`'s, with two more mods that each carry two version marks."""
    raw = make_log(seed)
    return raw.replace(b"Loaded mods:\n", b"Loaded mods:\n" + TWO_MARKS) if marked else raw


@pytest.fixture
def old(data, con, stage_log, fake_supabase, folder_bucket, monkeypatch):
    """A part in the stand-in bucket, packed and in the log index, by the parser that read one version mark."""
    logs = {"a" * 32: make_marked(1), "b" * 32: make_marked(2, marked=False), "c" * 32: make_marked(3)}
    for number, (gist_id, raw) in enumerate(logs.items()):
        stage_log(gist_id, f"2026-09-29T10:00:0{number}Z", raw)
    with monkeypatch.context() as patch:
        patch.setattr(parsing, "MOD_LINE", OLD_LINE)
        patch.setattr(packing, "PARSER", 1)
        patch.setattr(packing, "BATCH_LOGS", 2)
        assert packing.pack(data, include_open=True, level=3) == 0
    bucket.push_parts(con, data, folder_bucket, BUCKET, keep_local=False)
    assert log_index.update(con, data, folder_bucket, BUCKET) == 3
    return con


SHARD = "week=2026-W40/part-000.parquet"


def stored(folder_bucket, table: str) -> pa.Table:
    return pq.read_table(folder_bucket.root / bucket_key(table, SHARD))


def run(con, folder_bucket, fake_supabase, tmp_path, **options) -> dict[str, int]:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    env = fake_supabase.env | {"R2_BUCKET": BUCKET}
    return reparse.reparse_parts(con, folder_bucket, env, work, level=3, **options)


def test_all_four_places_get_the_full_list(old, folder_bucket, fake_supabase, tmp_path):
    before = stored(folder_bucket, "logs")
    assert before["mod_count"].to_pylist() == [2, 2, 2]
    assert run(old, folder_bucket, fake_supabase, tmp_path) == {"parts": 1, "logs": 3, "corrected": 2, "changed": 0}

    after, lists = stored(folder_bucket, "logs"), stored(folder_bucket, "modlists")
    assert after["mods"].to_pylist() == lists["mods"].to_pylist()
    assert after["mods"][0].as_py() == ["brrainz.harmony", "Ludeon.RimWorld.Royalty", "Ludeon.RimWorld", "author.mod1"]
    assert lists["mod_names"][0].as_py() == ["Harmony", "Royalty", "Core", "Mod 1"]
    assert after["mod_count"].to_pylist() == lists["mod_count"].to_pylist() == [4, 2, 4]
    assert after["dlcs"].to_pylist() == [["Royalty"], [], ["Royalty"]]
    assert after.drop_columns(list(reparse.REREAD)).equals(before.drop_columns(list(reparse.REREAD)))
    assert old.execute("SELECT mod_count, dlcs FROM facts ORDER BY id").fetchall() == [
        (4, "Royalty"),
        (2, ""),
        (4, "Royalty"),
    ]
    log_index.update(old, tmp_path, folder_bucket, BUCKET)
    rows = pq.read_table(folder_bucket.root / LOG_INDEX_KEY).to_pylist()
    assert [(row["id"][0], row["mod_count"], row["dlcs"]) for row in rows] == [
        ("a", 4, ["Royalty"]),
        ("b", 2, []),
        ("c", 4, ["Royalty"]),
    ]


def test_the_logs_file_keeps_its_row_groups(old, folder_bucket, fake_supabase, tmp_path):
    run(old, folder_bucket, fake_supabase, tmp_path)
    metadata = pq.ParquetFile(folder_bucket.root / bucket_key("logs", SHARD)).metadata
    assert [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)] == [2, 1]


def test_a_part_is_read_once(old, folder_bucket, fake_supabase, tmp_path):
    run(old, folder_bucket, fake_supabase, tmp_path)
    assert run(old, folder_bucket, fake_supabase, tmp_path)["parts"] == 0


def test_names_read_differently_are_stored_when_no_list_changed(
    old, folder_bucket, fake_supabase, tmp_path, monkeypatch
):
    run(old, folder_bucket, fake_supabase, tmp_path)
    logs = (folder_bucket.root / bucket_key("logs", SHARD)).read_bytes()
    read = parsing.loaded_mods
    monkeypatch.setattr(parsing, "loaded_mods", lambda text: (read(text)[0], [name.upper() for name in read(text)[1]]))
    monkeypatch.setattr(parsing, "PARSER", parsing.PARSER + 1)
    assert run(old, folder_bucket, fake_supabase, tmp_path)["corrected"] == 0
    assert stored(folder_bucket, "modlists")["mod_names"][1].as_py() == ["CORE", "MOD 2"]
    assert (folder_bucket.root / bucket_key("logs", SHARD)).read_bytes() == logs


def test_a_part_packed_by_the_present_parser_is_left_alone(archive, folder_bucket, tmp_path):
    bucket.push_parts(archive.con, archive.data, folder_bucket, BUCKET, keep_local=False)
    assert run(archive.con, folder_bucket, archive.supabase, tmp_path)["parts"] == 0


def test_an_index_from_before_the_column_counts_as_the_first_parser(tmp_path):
    folder = tmp_path / "older"
    folder.mkdir()
    con = sqlite3.connect(folder / "index.sqlite")
    con.execute("CREATE TABLE parts (shard TEXT PRIMARY KEY, logs INTEGER NOT NULL, uploaded_at TEXT)")
    con.execute("INSERT INTO parts VALUES ('week=2026-W40/part-000.parquet', 1, 'x')")
    con.commit()
    con.close()
    assert index_db.open_db(folder).execute("SELECT parser FROM parts").fetchone() == (None,)


def test_a_run_stopped_between_the_two_uploads_is_finished_by_the_next(
    old, folder_bucket, fake_supabase, tmp_path, monkeypatch
):
    real = bucket.upload_checked

    def stop_at_logs(client, name, path, key, **options):
        if key.startswith("logs/"):
            raise OSError("cut off")
        return real(client, name, path, key, **options)

    with monkeypatch.context() as patch:
        patch.setattr(bucket, "upload_checked", stop_at_logs)
        with pytest.raises(OSError, match="cut off"):
            run(old, folder_bucket, fake_supabase, tmp_path)
    assert run(old, folder_bucket, fake_supabase, tmp_path)["corrected"] == 2
    assert stored(folder_bucket, "logs")["mod_count"].to_pylist() == [4, 2, 4]
    assert old.execute("SELECT COUNT(*) FROM gists WHERE synced = 0").fetchone() == (2,)


def test_a_part_rewritten_while_it_is_read_is_left_for_the_next_run(old, folder_bucket, fake_supabase, tmp_path):
    path = folder_bucket.root / bucket_key("logs", SHARD)
    without_first = pq.read_table(path).slice(1)
    calls = []

    def removed_meanwhile():
        calls.append(1)
        if len(calls) == 2:
            pq.write_table(without_first, path)

    assert run(old, folder_bucket, fake_supabase, tmp_path, wait=removed_meanwhile)["changed"] == 1
    assert stored(folder_bucket, "logs").equals(without_first)
    assert old.execute("SELECT parser FROM parts").fetchone() == (1,)


def test_a_list_that_would_lose_a_mod_stops_the_part_unsent(old, folder_bucket, fake_supabase, tmp_path, monkeypatch):
    before = stored(folder_bucket, "logs")
    monkeypatch.setattr(parsing, "loaded_mods", lambda text: (["author.mod1"], ["Mod 1"]))
    with pytest.raises(reparse.Mismatch, match="would lose or reorder mods"):
        run(old, folder_bucket, fake_supabase, tmp_path)
    assert stored(folder_bucket, "logs").equals(before)
    assert old.execute("SELECT DISTINCT mod_count FROM facts").fetchall() == [(2,)]


@pytest.mark.parametrize("column", ["text", "id"])
def test_a_changed_column_is_found_before_the_upload(old, folder_bucket, tmp_path, column):
    source, logs, lists = folder_bucket.root / bucket_key("logs", SHARD), tmp_path / "l", tmp_path / "m"
    reparse.rewrite(source, logs, lists, 3, lambda: None)
    assert reparse.check_rewritten(source, logs, lists, lambda: None) == 3
    table = pq.read_table(logs)
    spoiled = table.set_column(
        table.schema.get_field_index(column), table.schema.field(column), pa.array(["x"] * 3, table[column].type)
    )
    pq.write_table(spoiled, logs, row_group_size=2)
    with pytest.raises(reparse.Mismatch, match=f"row group 0 differs in {column}"):
        reparse.check_rewritten(source, logs, lists, lambda: None)


def test_the_command_backs_the_index_up(old, data, folder_bucket, fake_supabase, capsys):
    assert cli.main(["--data", str(data), "reparse", "--level", "3"]) == 0
    assert "RESULT reparse ok parts=1 logs=3 corrected=2 changed=0" in capsys.readouterr().out
    copy = sqlite3.connect(folder_bucket.root / "state/index.sqlite")
    assert copy.execute("SELECT parser FROM parts").fetchone() == (parsing.PARSER,)
    assert pq.read_table(folder_bucket.root / LOG_INDEX_KEY)["mod_count"].to_pylist() == [4, 2, 4]


def test_an_index_behind_the_bucket_is_refused(old, folder_bucket, fake_supabase, tmp_path):
    other = folder_bucket.root / "logs" / "week=2026-W41" / "part-000.parquet"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"a part packed from another index")
    with pytest.raises(OutOfDate):
        run(old, folder_bucket, fake_supabase, tmp_path)
