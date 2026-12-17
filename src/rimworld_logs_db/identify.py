"""identify: read off the archived logs which Workshop item and which DLLs belong to each packageId.

A log names its mods by packageId and printed name, never by Workshop id, and
a name is a poor way to the Workshop: names change, and several mods share
one. Many logs do hold the id itself, because a Workshop mod's folder is named
after it: ".../workshop/content/294100/<workshop id>/...". Two kinds of line
tie such a path to a packageId:

    listed   "  Adding <packageId>(<the mod's folder>)", printed for every
             installed mod when the game rebuilds its mod list with verbose
             logging on. Loaded or not, the mod is the one in that folder.
    dll      a path inside the folder to a DLL that the "Loaded mods" block
             lists under exactly one mod in that log. The weaker kind: when the
             folder's own copy failed to load, the one mod may be another.

Both say what was true when the log was written, so a mod that has since been
renamed, or has changed its packageId, is still tied to its item.

The game gives a folder without a readable About.xml a packageId of its own
making, "<somebody>.workshophmodh<workshop id>". Those are left out.

A packageId can have several Workshop ids, since re-uploads and continuations
often keep it, and a Workshop id can have several packageIds over time. The
tables keep every pair, with how many logs show it and when.

Each part's logs file gives two small files in the bucket:

    identify/workshop_ids/<shard>   package_id, workshop_id, evidence, logs, first_seen, last_seen
    identify/assemblies/<shard>     package_id, assembly, logs, first_seen, last_seen

They hold counts and days, and no log ids: an upload's exact time would name
the one log behind a count of 1. `remove` deletes a part's two files when it
takes a log out of the part, and the next run writes them again.

A part whose files were made from the logs file now in the bucket, by the rules
below, is skipped. So a run that stops is started again, and a later run reads
only new parts and the parts `remove` or `reparse` has rewritten.

It reads the bucket and writes those two files, and nothing else: it never
opens index.sqlite, so it can run beside the daily job. `--yield-to` makes it
wait, between two row groups, while a named systemd user unit is running.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq
from botocore.exceptions import ClientError

from . import bucket
from .common import ConfigError, say
from .layout import IDENTIFY_TABLES, LOGS, bucket_key
from .parsing import MOD_LINE, block_after
from .settings import load_env

# Raise this when the rules below change: every part is then read again.
RULES = "1"

# Every path into a Workshop mod's folder. It starts with literal text, which `re` finds quickly, and the
# patterns below are tried only at the places it finds: run over a whole log, they take many times as long.
ITEM = re.compile(r"294100(?<=[/\\]294100)[/\\]+(\d{8,12})(?=[/\\)])")
# A listing is the whole line, and its bracket opens on the path.
LISTING_END = re.compile(r"[/\\]*\)[ \t\r]*(?:\n|\Z)")
LISTED = re.compile(r"[ \t]*Adding ([^\s()]+)\((?:[A-Za-z]:)?[/\\][^\n]*\Z")
PLACEHOLDER = re.compile(r"\.workshophmodh\d+$")
# The longest path Windows takes by default is 260 characters. The bound keeps a line of many paths cheap.
DLL_PATH = re.compile(r"[/\\][^\n\"'<>|:*?]{0,260}?([^\n\"'<>|:*?/\\]{1,120})\.dll\b", re.I)
# "0Harmony(av:3.0.0,fv:1.2.0.1), HugsLib(1.0.0)". A mod without any prints "(no assemblies)".
ASSEMBLY = re.compile(r"([^,()]+)\([^()]*\)")

SEEN = [("logs", pa.int32()), ("first_seen", pa.date32()), ("last_seen", pa.date32())]
SCHEMAS = {
    "workshop_ids": pa.schema(
        [("package_id", pa.string()), ("workshop_id", pa.int64()), ("evidence", pa.string()), *SEEN]
    ),
    "assemblies": pa.schema([("package_id", pa.string()), ("assembly", pa.string()), *SEEN]),
}

BUSY = ("active", "activating", "reloading", "deactivating")
YIELD_PAUSE = 5.0


def assemblies_of(text: str) -> set[tuple[str, str]]:
    """Each (packageId, DLL name) pair in the "Loaded mods" block, packageIds in lower case."""
    found = set()
    for line in block_after(text, "Loaded mods:"):
        mod = MOD_LINE.match(line)
        if mod:
            package = mod["package"].lower()
            found.update((package, name.strip()) for name in ASSEMBLY.findall(line[mod.end() :]))
    return found


def workshop_ids_of(text: str, assemblies: set[tuple[str, str]]) -> set[tuple[str, int, str]]:
    """Each (packageId, Workshop id, evidence) a log shows."""
    owners: dict[str, set[str]] = {}
    for package, name in assemblies:
        owners.setdefault(name.lower(), set()).add(package)
    found = set()
    loaded: dict[int, set[str]] = {}
    for hit in ITEM.finditer(text):
        item = int(hit[1])
        if LISTING_END.match(text, hit.end()):
            listed = LISTED.match(text, text.rfind("\n", 0, hit.start()) + 1, hit.end())
            if listed and not PLACEHOLDER.search(listed[1].lower()):
                found.add((listed[1].lower(), item, "listed"))
            continue
        path = DLL_PATH.match(text, hit.end())
        owner = owners.get(path[1].lower(), ()) if path else ()
        if len(owner) == 1:
            loaded.setdefault(item, set()).update(owner)
    # A DLL that failed to load is listed under no mod, or under another that brought its own copy. An item
    # whose DLLs lead to two mods holds such a file, and nothing here says which of the two is the item's.
    found.update((next(iter(packages)), item, "dll") for item, packages in loaded.items() if len(packages) == 1)
    return found


class Tally:
    """How many logs show each fact, and the first and last upload day (UTC) among them."""

    def __init__(self) -> None:
        self.seen: dict[tuple, list] = {}

    def add(self, facts: set[tuple], day: dt.date) -> None:
        for fact in facts:
            entry = self.seen.get(fact)
            if entry is None:
                self.seen[fact] = [1, day, day]
            else:
                entry[0] += 1
                entry[1] = min(entry[1], day)
                entry[2] = max(entry[2], day)

    def table(self, schema: pa.Schema) -> pa.Table:
        rows = [(*fact, *entry) for fact, entry in sorted(self.seen.items())]
        columns = list(zip(*rows, strict=True)) or [()] * len(schema)
        arrays = [pa.array(column, field.type) for column, field in zip(columns, schema, strict=True)]
        return pa.Table.from_arrays(arrays, schema=schema)


def read_part(source: pq.ParquetFile, wait: Callable[[], None] = lambda: None) -> tuple[dict[str, pa.Table], int]:
    """The two tables of one logs file, and how many logs it holds. `wait` is called before each row group."""
    items, dlls, logs = Tally(), Tally(), 0
    for group in range(source.num_row_groups):
        wait()
        rows = source.read_row_group(group, columns=["created_at", "text"], use_threads=False)
        for created_at, text in zip(rows["created_at"].to_pylist(), rows["text"], strict=True):
            content = text.as_py() or ""
            assemblies = assemblies_of(content)
            dlls.add(assemblies, created_at.date())
            items.add(workshop_ids_of(content, assemblies), created_at.date())
            logs += 1
    return {"workshop_ids": items.table(SCHEMAS["workshop_ids"]), "assemblies": dlls.table(SCHEMAS["assemblies"])}, logs


def unit_property(unit: str, name: str) -> str:
    """One property of a systemd user unit, such as ActiveState."""
    try:
        answer = subprocess.run(
            ["systemctl", "--user", "show", "-p", name, "--value", unit],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(f"cannot ask systemd about {unit}: {type(exc).__name__}") from exc
    return answer.stdout.strip()


def yielding(units: list[str], pause: float = YIELD_PAUSE) -> Callable[[], None]:
    """A function that returns once none of these units is running.

    A unit systemd does not know is an error here: it would never read as
    running, and the wait would silently do nothing. A oneshot unit reads
    "activating" for as long as it runs.
    """
    for unit in units:
        if unit_property(unit, "LoadState") != "loaded":
            raise ConfigError(f"--yield-to names {unit}, which systemd has not loaded")

    def wait() -> None:
        while any(unit_property(unit, "ActiveState") in BUSY for unit in units):
            time.sleep(pause)

    return wait


def source_tag(client, name: str, shard: str) -> str:
    """What names the logs file now in the bucket: it changes when `remove` or `reparse` rewrites the part."""
    return client.head_object(Bucket=name, Key=bucket_key(LOGS, shard))["ETag"].strip('"')


def made_from(client, name: str, shard: str) -> tuple[str, str] | None:
    """The logs file and the rules a part's files were made from, or None when one of them is missing."""
    marks = set()
    for table in IDENTIFY_TABLES:
        try:
            marks.add(
                tuple(
                    client.head_object(Bucket=name, Key=bucket_key(table, shard))["Metadata"].get(key, "")
                    for key in ("source", "rules")
                )
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in bucket.MISSING:
                return None
            raise
    return marks.pop() if len(marks) == 1 else None


def identify_parts(
    client,
    files: pafs.FileSystem,
    root: str,
    name: str,
    work: Path,
    wait: Callable[[], None] = lambda: None,
    limit: int = 0,
) -> dict[str, int]:
    """Write the two files of every part that lacks them, newest week first. Returns counts.

    `files` reads the bucket, with paths `root` + key.
    """
    prefix = bucket_key(LOGS, "")
    shards = sorted(
        (
            item["Key"][len(prefix) :]
            for page in client.get_paginator("list_objects_v2").paginate(Bucket=name, Prefix=prefix)
            for item in page.get("Contents", [])
        ),
        reverse=True,
    )
    counts = {"parts": 0, "logs": 0, "already": 0, "changed": 0}
    for shard in shards:
        if limit and counts["parts"] >= limit:
            break
        wait()
        tag = source_tag(client, name, shard)
        if made_from(client, name, shard) == (tag, RULES):
            counts["already"] += 1
            continue
        started = time.monotonic()
        failure = None
        try:
            with files.open_input_file(root + bucket_key(LOGS, shard)) as handle:
                tables, logs = read_part(pq.ParquetFile(handle, pre_buffer=True), wait)
        except (OSError, pa.ArrowException) as exc:
            failure = exc
        if source_tag(client, name, shard) != tag:
            # `remove` or `reparse` rewrote the part while it was being read, which can also make the read fail.
            # Its files wait for the next run.
            say(f"  {shard}: changed while it was read; left for the next run")
            counts["changed"] += 1
            continue
        if failure:
            raise failure
        for table, rows in tables.items():
            path = work / f"{table}.parquet"
            pq.write_table(rows, path, compression="zstd", compression_level=9)
            bucket.upload_checked(
                client, name, path, bucket_key(table, shard), metadata={"source": tag, "rules": RULES}
            )
            path.unlink()
        counts["parts"] += 1
        counts["logs"] += logs
        items, dlls = tables["workshop_ids"].num_rows, tables["assemblies"].num_rows
        say(f"  {shard}: {logs} logs, {items} Workshop id pairs, {dlls} DLLs, {time.monotonic() - started:.0f} s")
    return counts


def identify(yield_to: list[str], limit: int = 0) -> int:
    """Bring the bucket's identify tables up to date with its logs files."""
    wait = yielding(yield_to)
    env = load_env()
    client = bucket.r2_client(env)
    # One core's worth of decoding: the machine that runs this has other work.
    pa.set_cpu_count(1)
    with tempfile.TemporaryDirectory(prefix="rimworld-logs-db-identify-") as work:
        counts = identify_parts(
            client, bucket.arrow_filesystem(env), f"{env['R2_BUCKET']}/", env["R2_BUCKET"], Path(work), wait, limit
        )
    print("RESULT identify ok " + " ".join(f"{key}={value}" for key, value in counts.items()))
    return 0
