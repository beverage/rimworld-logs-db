"""pull: every RimWorld Workshop item, from Steam: its record, its About.xml and its file list.

Two steps, each taking up where an earlier run stopped:

- list: IPublishedFileService/QueryFiles walks the whole Workshop, 100 items a page, with the same
  record `workshop` gets for the logs' items. Each goes to mods.workshop_items. An item in the table
  that the walk did not show (unlisted, hidden or deleted) is then asked about by id.
- read: each item whose current version was not read yet goes to the Workshop reader (reader/),
  which returns the version's file list and its About/About.xml over one anonymous login. What
  About.xml says goes to the item's row, and the file list, with each file's SHA-1, to the bucket
  as workshop_files/*.parquet.

A mod's own files are never fetched. Like `workshop`, this writes no table of rim-sentinel's.

Between two pages or two batches of items it waits while a unit named by --yield-to runs. The
reader stays logged in meanwhile, so a pause costs no new login; Steam limits those per address,
and rim-sentinel needs them.

With `sample` and `out` it is a trial: the same walk and reads for that many items picked at
random, written to files in `out`, with nothing sent to Supabase or the bucket.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import gzip
import http.client
import json
import random
import subprocess
import tempfile
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from . import about, bucket, creators, identify, repos, steamapi, supabase, workshop
from .common import ConfigError, GiveUp, UploadError, now_iso, say
from .settings import load_env, reader_command, steam_key

QUERY = "/IPublishedFileService/QueryFiles/v1/"
# What a mod's page shows. `workshop` saves these too, and item_row writes one the list leaves out as empty.
SHOWN = ("file_description", "preview_url", "subscriptions")
# Steam's own yes or no beside an item's content marks, given for every item.
FLAGS = ("maybe_inappropriate_sex", "maybe_inappropriate_violence")
APP = 294100
NEWEST_FIRST = 1  # k_PublishedFileQueryType_RankedByPublicationDate
STEAM_BATCH = 100
# The walk is whole when it returned this share of the total Steam states: items are hidden and
# deleted while it runs.
WHOLE = 0.98
WORKERS = 6
CHUNK = 100  # items handed to the reader between two looks at the units to yield to
PART = 1000  # items to a parquet file; a stop loses at most this many reads
FILES = "workshop_files"
FILE_SCHEMA = pa.schema(
    [
        ("workshop_id", pa.int64()),
        ("hcontent", pa.string()),
        ("path", pa.string()),
        ("size", pa.int64()),
        ("sha1", pa.binary(20)),
    ]
)
# The reader's words for an item Steam does not serve, as against trouble with Steam.
REFUSED = ("no request code", "HTTP 404")
MAX_PACKAGE_ID = 500  # characters; Postgres refuses to index a value of over about 2,700 bytes
RETRY_WAITS = (5, 30, 120)
# A run stops above this. rim-sentinel writes to the same database, and Supabase's free plan makes a
# project read-only at 500 MB.
MAX_DATABASE_MB = 450
SIZE_EVERY = 60  # seconds between two looks at the size

Send = Callable[..., bytes]
Wait = Callable[[], None]


class Waiting:
    """A wait function that adds up how long it waited."""

    def __init__(self, wait: Wait) -> None:
        self.wait = wait
        self.seconds = 0.0

    def __call__(self) -> None:
        began = time.monotonic()
        self.wait()
        self.seconds += time.monotonic() - began


def with_room(wait: Wait, size: Callable[[], float], most: float) -> Wait:
    """The same wait, which also stops the run once the database is bigger than `most` MB."""
    looked: float | None = None

    def call() -> None:
        nonlocal looked
        wait()
        if looked is None or time.monotonic() - looked >= SIZE_EVERY:
            now = size()
            if now > most:
                raise GiveUp(f"the database holds {now:.0f} MB, over this run's limit of {most:.0f} MB")
            looked = time.monotonic()

    return call


def required(detail: dict) -> list[int] | None:
    """The ids of the items Steam's page lists as required, in Steam's order. Empty when Steam says
    there are none; None when it does not say, or gives another number of ids than it states."""
    ids = [int(child.get("publishedfileid") or 0) for child in detail.get("children") or []]
    stated = detail.get("num_children")
    if stated is None or int(stated) != len(ids) or 0 in ids:
        return None
    return list(dict.fromkeys(ids))


def descriptors(detail: dict) -> list[int] | None:
    """The marks for adult or violent content Steam puts on the item, by Steam's numbers. Steam leaves
    the field out of an item with none, and then says false in both FLAGS. Without the field and
    without both of those, nothing is known (None), so a marked item never passes for a clean one."""
    marks = detail.get("content_descriptorids")
    if not marks and any(detail.get(flag) is not False for flag in FLAGS):
        return None
    return list(dict.fromkeys(int(mark) for mark in marks or []))


def as_record(detail: dict) -> dict:
    """A QueryFiles item under the names GetPublishedFileDetails gives the same facts."""
    return {
        **detail,
        "consumer_app_id": detail.get("consumer_appid"),
        "description": detail.get("file_description"),
        "required_items": required(detail),
        "content_descriptors": descriptors(detail),
    }


def walk(key: str, wait: Wait) -> Iterator[list[dict]]:
    """Every public item's record, a page at a time, newest first."""
    cursor, got, total = "*", 0, 0

    def hollow(answer: dict) -> str | None:
        if not answer.get("total"):
            return "an answer with no total"
        short = got < WHOLE * int(answer["total"])
        return "an empty page partway" if short and not answer.get("publishedfiledetails") else None

    while True:
        wait()
        params = {
            "query_type": NEWEST_FIRST,
            "appid": APP,
            "numperpage": STEAM_BATCH,
            "cursor": cursor,
            "return_tags": "true",
            "return_children": "true",
        }
        answer = steamapi.get(QUERY, params, key, "Steam's list of the Workshop", hollow)
        page, total = answer.get("publishedfiledetails") or [], int(answer["total"])
        # Checked before the page is stored: going on would blank what `workshop` saved. Steam gives an
        # item with no picture an empty preview_url, so no page of real answers lacks a field. An item
        # hidden meanwhile has only its result, and its row touches none of these.
        public = [detail for detail in page if detail.get("result") == workshop.FOUND]
        missing = [field for field in SHOWN if not any(field in detail for detail in public)]
        if public and missing:
            raise GiveUp(f"Steam's list of the Workshop gives no {', '.join(missing)} after {got} items")
        if page:
            yield [as_record(detail) for detail in page]
        got += len(page)
        following = answer.get("next_cursor")
        if not page or not following or following == cursor:
            break
        cursor = following
        if (got // STEAM_BATCH) % 50 == 0:
            say(f"  Steam: {got}/{total} items listed")
    if got < WHOLE * total:
        raise GiveUp(f"Steam's list of the Workshop ended at {got} of {total} items")


def list_items(key: str, wait: Wait, store: Callable[[list[dict]], None]) -> dict[int, dict]:
    """Walk the Workshop, storing each page's rows as it comes. Returns the rows by Workshop id."""
    rows: dict[int, dict] = {}
    for page in walk(key, wait):
        stamp = now_iso()
        found = {row["workshop_id"]: row for row in (workshop.item_row(d, stamp) for d in page) if row}
        store(list(found.values()))
        rows.update(found)
    return rows


class Reader:
    """The Workshop reader, one process and one Steam login for the whole run."""

    def __init__(self, command: list[str]) -> None:
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)

    def __enter__(self) -> Reader:
        return self

    def __exit__(self, *exc) -> None:
        # Closing sends what is still buffered, which a reader that has ended does not take.
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def read(self, items: list[tuple[int, str]]) -> list[dict]:
        """The reader's answer for each item, in whatever order they finish."""
        try:
            for workshop_id, hcontent in items:
                self.process.stdin.write(f"{workshop_id} {hcontent}\n")
            self.process.stdin.flush()
        except OSError as exc:
            raise GiveUp(f"the Workshop reader stopped (exit {self.process.wait()})") from exc
        answers = []
        while len(answers) < len(items):
            line = self.process.stdout.readline()
            if not line:
                raise GiveUp(f"the Workshop reader stopped (exit {self.process.wait()})")
            answers.append(json.loads(line))
        return answers


def text(value: str | None) -> str | None:
    return creators.storable(value) or None if value else None


def texts(values: list[str]) -> list[str]:
    return [kept for kept in map(creators.storable, values) if kept]


def parsed(answer: dict) -> dict:
    """The version's About.xml, by rim-sentinel's rules. No file may stop a run, so one that breaks
    the parser is recorded as unreadable."""
    raw = answer.get("about")
    if raw is None:
        return about.empty(answer["about_state"])
    try:
        said = about.parse(base64.b64decode(raw))
    except Exception as exc:
        say(f"  item {answer['id']}: its About.xml broke the parser ({type(exc).__name__})")
        return about.empty("unreadable")
    if len(said["package_id"] or "") > MAX_PACKAGE_ID:
        said["package_id"] = said["package_id_raw"] = None
    return said


def about_row(answer: dict, stamp: str) -> dict:
    """What a version's About.xml says, as workshop_items columns. A version Steam does not serve gets
    only the note that it was asked for, which leaves what an earlier version said."""
    asked = {"about_hcontent": answer["hcontent"], "about_read_at": stamp}
    if answer["error"]:
        return {**asked, "about_parse": "refused"}
    said = parsed(answer)
    return {
        **asked,
        "package_id": text(said["package_id"]),
        "package_id_raw": text(said["package_id_raw"]),
        "about_name": text(said["name"]),
        "about_author": text(said["author"]),
        "supported_versions": texts(said["supported_versions"]),
        "dependencies": texts(said["dependencies"]),
        "dependencies_by_version": {v: texts(ids) for v, ids in said["dependencies_by_version"].items()},
        "load_after": texts(said["load_after"]),
        "load_before": texts(said["load_before"]),
        "about_url": text(said["url"]),
        "about_source_links": texts(said["links"]["source"]),
        "about_channel_links": texts(said["links"]["channel"]),
        "about_parse": said["about_parse"],
        "file_count": len(answer["files"]),
    }


def files_table(answers: list[dict]) -> pa.Table:
    """One row per file of each item read."""
    rows = [(int(a["id"]), a["hcontent"], *file) for a in answers if not a["error"] for file in a["files"]]
    rows.sort(key=lambda row: (row[0], row[2]))
    columns = list(zip(*rows, strict=True)) if rows else [[]] * 5
    sha1 = [bytes.fromhex(value) if len(value) == 40 else None for value in columns[4]]
    arrays = [pa.array(c, field.type) for c, field in zip([*columns[:4], sha1], FILE_SCHEMA, strict=True)]
    return pa.table(arrays, schema=FILE_SCHEMA)


def write_files(table: pa.Table, path: Path) -> None:
    # Hashes do not repeat enough for a dictionary; the other columns do.
    pq.write_table(
        table, path, compression="zstd", compression_level=9, use_dictionary=["workshop_id", "hcontent", "path"]
    )


def read_items(
    reader: Reader,
    items: list[tuple[int, str]],
    wait: Wait,
    store: Callable[[list[dict]], None],
    counts: Counter,
) -> None:
    """Read each item, storing them PART at a time, and count in `counts` (read, failed, files and
    why each failure failed). Stops when most of a batch fails: that is Steam, not the items. In any
    other batch an item Steam does not serve is stored as refused, so it is not due again until its
    author updates it; otherwise such items would gather at the front and stop every later run."""
    held: list[dict] = []
    try:
        for start in range(0, len(items), CHUNK):
            wait()
            chunk = items[start : start + CHUNK]
            answers = reader.read(chunk)
            good = [a for a in answers if not a["error"]]
            mostly_failed = len(answers) >= 10 and len(good) < len(answers) / 2
            held += good
            if not mostly_failed:
                held += [a for a in answers if a["error"] in REFUSED]
            counts["read"] += len(good)
            counts["failed"] += len(answers) - len(good)
            counts["files"] += sum(len(a["files"]) for a in good)
            for a in answers:
                if a["error"]:
                    counts[f"error: {a['error']}"] += 1
            if len(held) >= PART:
                part, held = held, []
                store(part)
            if mostly_failed:
                raise GiveUp(f"Steam refused {len(answers) - len(good)} of the last {len(answers)} items")
            if (start // CHUNK) % 10 == 9:
                say(f"  read {counts['read']}/{len(items)} items, {counts['failed']} failed")
    finally:
        # What was read before a stop is kept.
        if held:
            store(held)


def due(send: Send, requirements: bool = False) -> list[tuple[int, str]]:
    """The items whose current version was not read yet, those never read at all first. With
    `requirements`, then those read before what a mod needs was kept by game version, once each: one
    Steam no longer serves is left alone after that."""
    columns = "workshop_id,hcontent,about_hcontent,dependencies_by_version"
    rows = supabase.read_items(
        send,
        workshop.ITEMS,
        columns + (",dependencies,about_parse" if requirements else ""),
        result=f"eq.{workshop.FOUND}",
        app_id=f"eq.{APP}",
        banned="is.false",
        hcontent="not.is.null",
    )

    def read(row: dict) -> bool:
        return row["about_hcontent"] == row["hcontent"]

    def merged(row: dict) -> bool:
        if not requirements or row["about_parse"] == "refused":
            return False
        return bool(row["dependencies"]) and row["dependencies_by_version"] is None

    out = [row for row in rows if not read(row) or merged(row)]
    out.sort(key=lambda row: (read(row), row["about_hcontent"] is not None, row["workshop_id"]))
    return [(int(row["workshop_id"]), row["hcontent"]) for row in out]


def store_live(send: Send, client, name: str, run: str) -> Callable[[list[dict]], None]:
    """Stores a part: its file lists in the bucket first, then the rows that say they were read."""
    part = 0

    def store(answers: list[dict]) -> None:
        nonlocal part
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "files.parquet"
            write_files(files_table(answers), path)
            bucket.upload_checked(client, name, path, f"{FILES}/{run}-{part:03d}.parquet")
        part += 1
        stamp = now_iso()
        rows = {int(a["id"]): about_row(a, stamp) for a in answers}
        ids = sorted(rows)
        for start in range(0, len(ids), STEAM_BATCH):
            chunk = ids[start : start + STEAM_BATCH]
            # Which of them still have a row. Only what About.xml says goes, never Steam's answer about the item.
            query = urllib.parse.urlencode(
                {"select": "workshop_id", "workshop_id": f"in.({','.join(map(str, chunk))})"}
            )
            now = json.loads(send("GET", f"/rest/v1/{workshop.ITEMS}?{query}") or b"[]")
            body = [{**row, **rows[int(row["workshop_id"])]} for row in now]
            # A request's rows must share their keys, and a refused one has fewer.
            refused = [row for row in body if row["about_parse"] == "refused"]
            for batch in ([row for row in body if row["about_parse"] != "refused"], refused):
                if batch:
                    send("POST", f"/rest/v1/{workshop.ITEMS}?on_conflict=workshop_id", batch, supabase.UPSERT)

    return store


def store_folder(out: Path) -> Callable[[list[dict]], None]:
    """Stores a part as files in a folder: a trial's stand-in for Supabase and the bucket."""
    part = 0

    def store(answers: list[dict]) -> None:
        nonlocal part
        write_files(files_table(answers), out / f"files-{part:03d}.parquet")
        part += 1
        stamp = now_iso()
        with open(out / "about.jsonl", "a", encoding="utf-8") as lines:
            for a in answers:
                lines.write(json.dumps({"workshop_id": int(a["id"]), **about_row(a, stamp)}) + "\n")

    return store


def patient(send: Send) -> Send:
    """The same calls, tried again after a dropped connection or a server error: a run takes hours."""

    def call(*args) -> bytes:
        for seconds in RETRY_WAITS:
            try:
                return send(*args)
            except (OSError, http.client.HTTPException, UploadError) as exc:
                if isinstance(exc, UploadError) and "HTTP 5" not in str(exc):
                    raise
                say(f"  Supabase: {type(exc).__name__}, trying again in {seconds} s")
                time.sleep(seconds)
        return send(*args)

    return call


def report(step: str, outcome: str, began: float, wait: Waiting, **numbers) -> None:
    worked = time.monotonic() - began - wait.seconds
    facts = " ".join(f"{key}={value}" for key, value in numbers.items())
    print(f"RESULT pull-{step} {outcome} {facts} work_s={worked:.0f} waited_s={wait.seconds:.0f}", flush=True)


def read_step(command: list[str], items: list[tuple[int, str]], wait: Waiting, store, workers: int) -> int:
    began, wait.seconds, counts = time.monotonic(), 0.0, Counter(read=0, failed=0, files=0)
    outcome, code = "ok", 0
    try:
        with Reader([*command, str(workers)]) as reader:
            read_items(reader, items, wait, store, counts)
    except GiveUp as exc:
        say(f"  {exc}")
        outcome, code = "stopped", 1
    for why, count in counts.items():
        if why.startswith("error: "):
            say(f"  {count} x {why}")
    report("read", outcome, began, wait, due=len(items), **{key: counts[key] for key in ("read", "failed", "files")})
    return code


def trial(key: str, command: list[str], wait: Waiting, sample: int, out: Path, workers: int) -> int:
    """List the whole Workshop, then read `sample` of its items picked at random, into `out`."""
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ConfigError(f"{out} is not empty: a trial needs a folder of its own")
    began = time.monotonic()
    with gzip.open(out / "items.jsonl.gz", "wt", encoding="utf-8") as lines:
        rows = list_items(key, wait, lambda page: lines.writelines(json.dumps(row) + "\n" for row in page))
    readable = sorted((w, row["hcontent"]) for w, row in rows.items() if row.get("hcontent") and not row["banned"])
    report("list", "trial", began, wait, listed=len(rows), readable=len(readable))
    picked = random.Random(1).sample(readable, min(sample, len(readable)))
    return read_step(command, picked, wait, store_folder(out), workers)


def pull(
    yield_to: list[str],
    limit: int = 0,
    skip_list: bool = False,
    sample: int = 0,
    out: Path | None = None,
    workers: int = WORKERS,
    max_database_mb: float = MAX_DATABASE_MB,
    requirements: bool = False,
) -> int:
    if bool(sample) != bool(out):
        raise ConfigError("--sample and --out go together: a trial reads that many items into that folder")
    env = load_env()
    key, command = steam_key(env), reader_command(env)
    if not key:
        raise ConfigError("the Workshop's list needs a Steam key: set STEAM_API_KEY or STEAM_ENV in the env file")
    give_way = identify.yielding(yield_to)
    wait = Waiting(give_way)
    pa.set_cpu_count(1)
    if sample:
        try:
            return trial(key, command, wait, sample, out.expanduser(), workers)
        except GiveUp as exc:
            say(f"  {exc}")
            print("RESULT pull-list stopped")
            return 1

    @patient
    def send(method: str, path: str, body=None, prefer: str | None = None) -> bytes:
        return supabase.request(env, method, path, body, prefer, schema=workshop.SCHEMA)

    # `patient` tries the size again too: a run must not go on without knowing it.
    size = patient(lambda: supabase.database_mb(env))
    wait = Waiting(with_room(give_way, size, max_database_mb))

    # Asked first, so a table without the new columns stops this before an hour of listing.
    todo = due(send, requirements)
    if not skip_list:
        began, before = time.monotonic(), workshop.checked(send)
        try:
            listed = list_items(key, wait, lambda rows: workshop.send_items(send, rows))
            # Unlisted, hidden or deleted: Steam says which when asked by id.
            unseen = sorted(set(before) - set(listed))
            counts = {"asked": 0, "found": 0, "gone": 0, "no_answer": 0}
            workshop.fill_items(send, repos.Net(None, 1.0).steam, unseen, wait, counts)
        except GiveUp as exc:
            say(f"  {exc}")
            report("list", "stopped", began, wait)
            return 1
        new = len(set(listed) - set(before))
        report("list", "ok", began, wait, listed=len(listed), new=new, unseen=len(unseen), gone=counts["gone"])
        todo = due(send, requirements)
    if limit:
        todo = todo[:limit]
    run = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    store = store_live(send, bucket.r2_client(env), env["R2_BUCKET"], run)
    code = read_step(command, todo, wait, store, workers)
    return creators.load(send, key, wait) or code
