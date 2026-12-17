"""reparse: read the mod lists of packed logs again, after a fix to the parser.

A log's mod list is read once, when its week is packed. It then lives in four
places: the part's logs and modlists files, the index's `facts`, and the
Supabase `logs` table. This step reads every packed log's text again and
brings all four up to date. The index records which parser made each part, so
parts packed since the fix are left alone and a run that stops is started
again.

The text is the archive, so a rewritten logs file replaces the old one only
after it has been read back and compared: the same row groups, with every
column but `mods`, `mod_count` and `dlcs` unchanged. A corrected list may gain
mods but never lose or reorder the ones it had. A part that fails either check
stops the run with nothing of it uploaded.

The order of the writes is what makes a stop harmless. The index takes the new
counts first and marks the logs for `sync`; the two files go up next; the part
is marked done last. Between the two uploads a reader can see a part whose
files disagree, for a few seconds.

Run it on the machine that holds the index, and never at the same time as
`remove`. A part whose logs file changed while it was read is left for the
next run, but a removal in the seconds between that check and the upload would
be undone. The daily job is no danger: it only adds parts.

A rewritten logs file has a new ETag, so `identify` reads the part again on its
next run. Its files stay right until then, since no log's text changed.
"""

from __future__ import annotations

import sqlite3
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from . import bucket, parsing, supabase
from .common import say
from .identify import source_tag, yielding
from .index_db import open_db
from .layout import LOGS, MODLISTS, bucket_key
from .packing import SCHEMAS, ModlistWriter, parquet_writer
from .settings import load_env

REREAD = ("mods", "mod_count", "dlcs")

# One log whose list changed: its gist id, mod count and DLC.
Corrected = tuple[str, int, list[str]]


class Mismatch(Exception):
    """A rewritten part is not the old one with fuller mod lists."""


def holds_in_order(longer: list[str], shorter: list[str]) -> bool:
    """True when `longer` has every item of `shorter`, in the same order."""
    rest = iter(longer)
    return all(item in rest for item in shorter)


def rewrite(source: Path, logs: Path, modlists: Path, level: int, wait: Callable[[], None]) -> list[Corrected]:
    """Write a part's two files with every mod list read again. Returns the logs whose lists changed."""
    corrected: list[Corrected] = []
    old = pq.ParquetFile(source)
    with parquet_writer(logs, LOGS, level) as logs_writer, parquet_writer(modlists, MODLISTS, level) as lists_writer:
        listed = ModlistWriter(lists_writer)
        for group in range(old.num_row_groups):
            wait()
            table = old.read_row_group(group, use_threads=False)
            lists, names, dlcs = [], [], []
            before = zip(*(table[name].to_pylist() for name in ("id", *REREAD)), strict=True)
            for (gist_id, had, count, had_dlcs), text in zip(before, table["text"], strict=True):
                mods, printed = parsing.loaded_mods(text.as_py() or "")
                if not holds_in_order(mods, had or []):
                    raise Mismatch(f"a log in row group {group} would lose or reorder mods")
                lists.append(mods)
                names.append(printed)
                dlcs.append(parsing.dlcs_of(mods))
                if (mods, len(mods), dlcs[-1]) != (had, count, had_dlcs):
                    corrected.append((gist_id, len(mods), dlcs[-1]))
            fresh = {"mods": lists, "mod_count": [len(mods) for mods in lists], "dlcs": dlcs, "mod_names": names}
            columns = {name: table[name] for name in table.column_names} | fresh
            # One call writes one row group, so the file keeps its groups.
            logs_writer.write_table(pa.table({name: columns[name] for name in SCHEMAS[LOGS].names}, SCHEMAS[LOGS]))
            listed.add(pa.table({name: columns[name] for name in SCHEMAS[MODLISTS].names}, SCHEMAS[MODLISTS]))
        listed.close()
    return corrected


def check_rewritten(source: Path, logs: Path, modlists: Path, wait: Callable[[], None]) -> int:
    """Compare a rewritten part with the old logs file. Returns its logs, or raises Mismatch."""
    old, new = pq.ParquetFile(source), pq.ParquetFile(logs)
    if old.num_row_groups != new.num_row_groups:
        raise Mismatch(f"{new.num_row_groups} row groups for {old.num_row_groups}")
    kept = [name for name in SCHEMAS[LOGS].names if name not in REREAD]
    for group in range(old.num_row_groups):
        wait()
        was, now = (file.read_row_group(group, columns=kept, use_threads=False) for file in (old, new))
        differ = [name for name in kept if not was[name].equals(now[name])]
        if differ:
            raise Mismatch(f"row group {group} differs in {', '.join(differ)}")
    shared = ["hugslib_log_id", "created_at", "game_version", *REREAD]
    if not pq.read_table(logs, columns=shared).equals(pq.read_table(modlists, columns=shared)):
        raise Mismatch("the two new files list different mods")
    return new.metadata.num_rows


def reparse_parts(
    con: sqlite3.Connection,
    client,
    env: dict[str, str],
    work: Path,
    wait: Callable[[], None] = lambda: None,
    limit: int = 0,
    level: int = 9,
) -> dict[str, int]:
    """Bring every uploaded part made by an older parser up to date, newest week first. Returns counts."""
    name = env["R2_BUCKET"]
    bucket.ensure_current(con, client, name)
    shards = [
        shard
        for (shard,) in con.execute(
            "SELECT shard FROM parts WHERE uploaded_at IS NOT NULL AND COALESCE(parser, 1) < ? ORDER BY shard DESC",
            (parsing.PARSER,),
        )
    ]
    counts = {"parts": 0, "logs": 0, "corrected": 0, "changed": 0}
    source, logs_file, lists_file = (work / f"{part}.parquet" for part in ("source", LOGS, MODLISTS))
    for shard in shards[: limit or None]:
        wait()
        started = time.monotonic()
        key = bucket_key(LOGS, shard)
        tag = source_tag(client, name, shard)
        client.download_file(name, key, str(source))
        try:
            corrected = rewrite(source, logs_file, lists_file, level, wait)
            logs = check_rewritten(source, logs_file, lists_file, wait)
        except Mismatch as exc:
            raise Mismatch(f"{shard}: {exc}. Nothing of this part was uploaded.") from None
        if source_tag(client, name, shard) != tag:
            say(f"  {shard}: changed while it was read; left for the next run")
            counts["changed"] += 1
            continue
        if corrected:
            con.executemany(
                "UPDATE facts SET mod_count = ?, dlcs = ? WHERE id = ?",
                [(count, ",".join(dlcs), gist_id) for gist_id, count, dlcs in corrected],
            )
            con.executemany("UPDATE gists SET synced = 0 WHERE id = ?", [(entry[0],) for entry in corrected])
            con.commit()
        # Sent even when no list changed: the mods' names are in this file alone, and may have.
        bucket.upload_checked(client, name, lists_file, bucket_key(MODLISTS, shard))
        if corrected:
            bucket.upload_checked(client, name, logs_file, key)
        con.execute("UPDATE parts SET parser = ? WHERE shard = ?", (parsing.PARSER, shard))
        con.commit()
        supabase.sync_logs(con, env)
        counts["parts"] += 1
        counts["logs"] += logs
        counts["corrected"] += len(corrected)
        say(f"  {shard}: {len(corrected)} of {logs} logs corrected, {time.monotonic() - started:.0f} s")
    return counts


def reparse(data: Path, yield_to: list[str], limit: int = 0, level: int = 9) -> int:
    """Read the mod lists of every part made by an older parser again, and back the index up."""
    wait = yielding(yield_to)
    env = load_env()
    client = bucket.r2_client(env)
    con = open_db(data)
    # One core's worth of work: the machine that runs this has other jobs.
    pa.set_cpu_count(1)
    with tempfile.TemporaryDirectory(prefix="rimworld-logs-db-reparse-") as work:
        counts = reparse_parts(con, client, env, Path(work), wait, limit, level)
    # A run stopped between a part's last write and its sync leaves rows for this one.
    supabase.sync_logs(con, env)
    wait()
    bucket.backup_state(con, data, client, env["R2_BUCKET"])
    print("RESULT reparse ok " + " ".join(f"{key}={value}" for key, value in counts.items()))
    return 0
