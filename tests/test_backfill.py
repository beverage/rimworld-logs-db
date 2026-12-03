"""Giving the parts uploaded before modlists files existed their modlists file."""

import pyarrow.compute as pc
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import pytest

from rimworld_logs_db import backfill, bucket, packing, removal
from rimworld_logs_db.common import OutOfDate
from rimworld_logs_db.layout import bucket_key

BUCKET = "stand-in"


def group_sizes(path) -> list[int]:
    metadata = pq.ParquetFile(path).metadata
    return [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)]


@pytest.fixture
def old_part(archive, folder_bucket):
    """The archive's part in the stand-in bucket as the packer left it before modlists existed."""
    assert bucket.push_parts(archive.con, archive.data, folder_bucket, BUCKET, keep_local=True)[0] == 1
    archive.bucket = folder_bucket
    archive.listed = folder_bucket.root / bucket_key("modlists", archive.shard)
    archive.packed = pq.read_table(archive.paths["modlists"])
    archive.listed.unlink()
    for path in archive.paths.values():
        path.unlink()

    def run(**options) -> tuple[int, int, int]:
        files = pafs.SubTreeFileSystem(str(folder_bucket.root), pafs.LocalFileSystem())
        return backfill.backfill(archive.con, folder_bucket, files, "", BUCKET, archive.data, level=3, **options)

    archive.run = run
    return archive


def test_an_old_part_gets_the_file_the_packer_writes(old_part):
    assert old_part.run() == (1, 6, 0)
    assert pq.read_table(old_part.listed).equals(old_part.packed)
    assert not (old_part.data / "backfill").exists()


def test_a_part_that_has_its_file_is_left_alone(old_part):
    old_part.run()
    before = old_part.listed.read_bytes()
    assert old_part.run() == (0, 0, 1)
    assert old_part.listed.read_bytes() == before


def test_the_file_is_written_in_row_groups_of_a_fixed_size(old_part, monkeypatch):
    monkeypatch.setattr(packing, "MODLIST_GROUP_LOGS", 4)
    old_part.run()
    assert group_sizes(old_part.listed) == [4, 2]


def test_a_log_whose_text_lists_other_mods_stops_the_part_unsent(old_part):
    logs = old_part.bucket.root / bucket_key("logs", old_part.shard)
    table = pq.read_table(logs)
    changed = table.set_column(
        table.schema.get_field_index("mods"),
        "mods",
        pc.list_slice(table["mods"], 0, 1).cast(table.schema.field("mods").type),
    )
    pq.write_table(changed, logs)
    with pytest.raises(backfill.Mismatch, match="6 logs in row group 0 list other mods"):
        old_part.run()
    assert not old_part.listed.exists()
    assert list((old_part.data / "backfill").iterdir()) == []


def test_an_index_behind_the_bucket_is_refused(old_part):
    other = old_part.bucket.root / "logs" / "week=2026-W41" / "part-000.parquet"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"a part packed from another index")
    with pytest.raises(OutOfDate):
        old_part.run()
    assert not old_part.listed.exists()


def test_a_log_removed_before_the_backfill_stays_out(old_part):
    assert removal.remove(old_part.data, [old_part.ids.A], level=3) == 0
    assert old_part.run() == (1, 5, 0)
    assert old_part.log_no(old_part.ids.A) not in pq.read_table(old_part.listed)["hugslib_log_id"].to_pylist()
