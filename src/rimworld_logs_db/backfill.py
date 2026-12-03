"""Give the parts uploaded before modlists files existed a modlists file each.

Every part packed since writes its own. An older part's file is built from its
logs file in the bucket: the small columns as they are, and each mod's name
read again from the log's text, since the logs file keeps no names. The text
is most of the archive, about 8.9 GB, so the logs file is read one row group
at a time, and nothing larger than one modlists file is written to disk.

A row group is checked before it is written: the packageIds read from each
log's text must equal that log's `mods`, so a name only ever sits beside the
mod it was printed with. A part that fails stops the backfill with nothing of
it uploaded.

Run it between runs, and never at the same time as `remove`. A log removed
after the backfill read its part and before it uploaded the file would be back
in that part's modlists file. scripts/check_bucket.py finds that case, since
the log ids in the two files must match part by part.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from . import bucket, parsing
from .common import say
from .layout import LOGS, MODLISTS, bucket_key
from .packing import SCHEMAS, ModlistWriter, parquet_writer

# The columns modlists shares with logs, and the text the names come from.
SHARED = ["hugslib_log_id", "created_at", "game_version", "mod_count", "dlcs", "mods"]


class Mismatch(Exception):
    """A log's text lists other packageIds than its row in the logs file."""


def modlists_from_logs(source: pq.ParquetFile, dest: Path, level: int) -> int:
    """Write the modlists file for one logs file, keeping its order. Returns how many logs it holds."""
    logs = 0
    with parquet_writer(dest, MODLISTS, level) as writer:
        listed = ModlistWriter(writer)
        for group in range(source.num_row_groups):
            table = source.read_row_group(group, columns=[*SHARED, "text"])
            names, differ = [], 0
            for mods, text in zip(table["mods"].to_pylist(), table["text"].to_pylist(), strict=True):
                packages, printed = parsing.loaded_mods(text or "")
                differ += packages != (mods or [])
                names.append(printed)
            if differ:
                raise Mismatch(f"{differ} logs in row group {group} list other mods in their text than in the file")
            rows = table.drop_columns(["text"]).append_column("mod_names", pa.array(names, pa.list_(pa.string())))
            listed.add(rows.cast(SCHEMAS[MODLISTS]))
            logs += table.num_rows
        listed.close()
    return logs


def backfill(
    con: sqlite3.Connection, client, files: pafs.FileSystem, root: str, bucket_name: str, data: Path, level: int = 9
) -> tuple[int, int, int]:
    """Write and upload a modlists file for every uploaded part whose modlists key the bucket lacks, oldest first.

    `files` reads the bucket, with paths `root` + key. Returns the parts given
    a file, the logs in them, and the parts that already had one.
    """
    # The same guard as push: an index behind the bucket does not know every part.
    bucket.ensure_current(con, client, bucket_name)
    prefix = bucket_key(MODLISTS, "")
    present = {
        item["Key"]
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket_name, Prefix=prefix)
        for item in page.get("Contents", [])
    }
    shards = [shard for (shard,) in con.execute("SELECT shard FROM parts WHERE uploaded_at IS NOT NULL ORDER BY shard")]
    work = data / "backfill"
    work.mkdir(parents=True, exist_ok=True)
    parts = logs = already = 0
    for shard in shards:
        key = bucket_key(MODLISTS, shard)
        if key in present:
            already += 1
            continue
        path = work / key.replace("/", "_")
        try:
            with files.open_input_file(root + bucket_key(LOGS, shard)) as handle:
                count = modlists_from_logs(pq.ParquetFile(handle, pre_buffer=True), path, level)
            size = bucket.upload_checked(client, bucket_name, path, key)
        except Mismatch as exc:
            raise Mismatch(f"{shard}: {exc}. Nothing of this part was uploaded.") from None
        finally:
            path.unlink(missing_ok=True)
        parts += 1
        logs += count
        say(f"  {shard}: {count} logs, {size / 1e6:.2f} MB")
    with contextlib.suppress(OSError):
        work.rmdir()
    return parts, logs, already
