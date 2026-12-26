"""log-index: one small file in the bucket with a row for every log.

Finding a log by its id in the `logs` files means reading that column of every
part, because the parts are split by week. This file holds each log's parsed
facts and the name of the part with its text, sorted by id, so one log or many
are found without opening the parts.

It covers the logs whose part is in the bucket. `gists.synced` says which logs
the file holds, so it is out of date when that column differs from what the
file should hold, or when the bucket has no such file. It is then written again
whole, from the local index. The index stays locked from the read to the end of
the upload, and `synced` changes only once the bucket has the file: a write
that was cut short is done again by the next one.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from . import bucket
from .index_db import open_db
from .layout import LOG_INDEX_KEY
from .packing import TIMESTAMP
from .settings import load_env

ROW_GROUP = 16_384
SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("hugslib_log_id", pa.int32()),
        ("created_at", TIMESTAMP),
        ("week", pa.string()),
        ("size", pa.int64()),
        ("uploader", pa.string()),
        ("sha256", pa.string()),
        ("game_version", pa.string()),
        ("game_rev", pa.int32()),
        ("mod_count", pa.int32()),
        ("dlcs", pa.list_(pa.string())),
        ("trimmed", pa.bool_()),
        ("line_count", pa.int32()),
        ("shard", pa.string()),
    ]
)
# 1 for a log the file should hold, 0 for any other.
BELONGS = (
    "(g.state = 'packed' AND EXISTS (SELECT 1 FROM parts p WHERE p.shard = g.shard AND p.uploaded_at IS NOT NULL))"
)
ROWS = (
    "SELECT g.id, g.log_no, g.created_at, g.week, g.size, g.uploader, g.sha256, f.game_version, f.game_rev,"
    " f.mod_count, f.dlcs, f.trimmed, f.line_count, g.shard"
    f" FROM gists g LEFT JOIN facts f ON f.id = g.id WHERE {BELONGS} ORDER BY g.id"
)


def columns_of(rows: list[tuple]) -> dict[str, pa.Array]:
    """Rows of the index as columns of the file."""
    columns = dict(zip(SCHEMA.names, map(list, zip(*rows, strict=True)), strict=True))
    columns["dlcs"] = [None if text is None else text.split(",") if text else [] for text in columns["dlcs"]]
    columns["trimmed"] = [None if flag is None else bool(flag) for flag in columns["trimmed"]]
    # Kept as text in the index. Arrow reads that form, and much faster than strptime does.
    columns["created_at"] = pa.array(columns["created_at"], pa.string()).cast(TIMESTAMP)
    return {name: pa.array(values, SCHEMA.field(name).type) for name, values in columns.items()}


def write(con: sqlite3.Connection, path: Path) -> int:
    """Write the file from the index. Returns how many logs it holds."""
    written = 0
    rows = con.execute(ROWS)
    with pq.ParquetWriter(path, SCHEMA, compression="zstd", compression_level=9) as writer:
        while batch := rows.fetchmany(ROW_GROUP):
            writer.write_table(pa.table(columns_of(batch), schema=SCHEMA))
            written += len(batch)
    return written


def out_of_date(con: sqlite3.Connection, client, bucket_name: str) -> bool:
    """Whether the bucket's file lacks a log, holds one it should not, or is not there."""
    if con.execute(f"SELECT 1 FROM gists g WHERE g.synced != {BELONGS} LIMIT 1").fetchone():
        return True
    return bucket.stored_size(client, bucket_name, LOG_INDEX_KEY) is None


def update(con: sqlite3.Connection, data: Path, client, bucket_name: str) -> int:
    """Write the file again if it is out of date. Returns how many logs it then holds, or 0 if it was left alone.

    The caller has checked, with `bucket.ensure_current`, that this index is the current one.
    """
    path = data / "log_index.parquet"
    con.execute("BEGIN IMMEDIATE")
    try:
        if not out_of_date(con, client, bucket_name):
            con.rollback()
            return 0
        written = write(con, path)
        bucket.upload_checked(client, bucket_name, path, LOG_INDEX_KEY)
        con.execute(f"UPDATE gists AS g SET synced = {BELONGS} WHERE g.synced != {BELONGS}")
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        path.unlink(missing_ok=True)
    return written


def refresh(data: Path) -> int:
    """Bring the bucket's log index up to date."""
    env = load_env()
    client = bucket.r2_client(env)
    con = open_db(data)
    bucket.ensure_current(con, client, env["R2_BUCKET"])
    print(f"RESULT log-index ok logs={update(con, data, client, env['R2_BUCKET'])}")
    return 0
