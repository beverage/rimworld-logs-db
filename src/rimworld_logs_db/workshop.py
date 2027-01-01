"""workshop: load the logs' Workshop ids into Supabase's mods schema, with Steam's record of each.

Two tables:

- mods.log_workshop_ids: the bucket's identify/workshop_ids files summed over every part, one row
  per packageId, Workshop id and kind of evidence. Each load replaces the table: rows are sent
  stamped with the load's time, then rows with an older stamp are deleted.
- mods.workshop_items: Steam's public record of each Workshop id in it, of each item rim-sentinel knows,
  and of each item already in the table (`pull` adds the whole Workshop), from the keyless
  GetPublishedFileDetails, 100 items a call. An item checked within
  `--refresh-after` days is not asked again; the rest are asked about in order of need, ids never
  asked about first, then the longest unchecked, so `--limit` spreads the refresh over days and a
  new mod waits for none of it. The description is kept as Steam gives it, and read for its links;
  the tags are kept whole, since authors tag the game versions a mod supports there. The record
  names the item's creator only by Steam id; creators.py then adds the account's name, which needs
  a Steam key.

Rows are refreshed, never removed for age: a workshop_items row stays when Steam stops serving its
item, and a pair leaves log_workshop_ids only when no log in the archive shows it any more.

rim-sentinel writes workshop_items too, and the database keeps the later of two readings, by
checked_at. Nothing here goes into mods.items, the list of what rim-sentinel scans, because
rim-sentinel reads that one back and acts on what it finds (sql/mods-from-logs.sql says how). This
step only reads the ids there.

new-items: ask Steam again about the items published lately. An item's subscribers are read minutes
after its upload, when it has next to none, and a week is long in its first days: of the items of 24
to 31 December 2026, two in five had at least twice the subscribers the table said. So this runs every
few hours and asks about each new item as often as NEW_ITEMS says, going by checked_at, so a run that
was missed or stopped is made up for by the next one. After that the weekly refresh is enough.
"""

from __future__ import annotations

import datetime as dt
import json
import urllib.parse
from collections.abc import Callable

import pyarrow as pa
import pyarrow.dataset as ds

from . import bucket, creators, identify, links, repos, supabase
from .common import ConfigError, GiveUp, now_iso, say
from .settings import load_env, steam_key

SCHEMA = "mods"
PAIRS = "log_workshop_ids"
ITEMS = "workshop_items"  # rim-sentinel writes it too: the later reading of an item stands
# The columns only `pull` fills, from the Workshop's list.
LISTED = ("required_items", "content_descriptors")
SENTINEL = "items"  # what rim-sentinel scans: read here, never written
BATCH = 1000
FOUND = 1
# Steam's answer for an item with no record anyone may see: deleted, private and friends-only alike.
GONE = 9
UPSERT = supabase.UPSERT

# How often Steam is asked about a new item: for this long after it was published, once its last answer
# is this old. A little under the three hours between two runs, and under a day, so that each run finds
# what it should though the one before it took a while.
NEW_ITEMS = (
    (dt.timedelta(days=3), dt.timedelta(hours=2.5)),
    (dt.timedelta(days=14), dt.timedelta(hours=20)),
)

Send = Callable[..., bytes]


def pairs_dataset(env: dict[str, str]) -> ds.Dataset:
    """The bucket's identify/workshop_ids files."""
    return ds.dataset(
        f"{env['R2_BUCKET']}/identify/workshop_ids",
        filesystem=bucket.arrow_filesystem(env),
        format="parquet",
        partitioning="hive",
    )


def pair_rows(dataset: ds.Dataset, stamp: str) -> list[dict]:
    """One row per packageId, Workshop id and evidence: logs summed, first and last day over every part."""
    table = dataset.to_table(columns=["package_id", "workshop_id", "evidence", "logs", "first_seen", "last_seen"])
    summed = table.group_by(["package_id", "workshop_id", "evidence"]).aggregate(
        [("logs", "sum"), ("first_seen", "min"), ("last_seen", "max")]
    )
    rows = [
        {
            "package_id": row["package_id"],
            "workshop_id": row["workshop_id"],
            "evidence": row["evidence"],
            "logs": row["logs_sum"],
            "first_seen": row["first_seen_min"].isoformat(),
            "last_seen": row["last_seen_max"].isoformat(),
            "loaded_at": stamp,
        }
        for row in summed.to_pylist()
    ]
    rows.sort(key=lambda row: (row["package_id"], row["workshop_id"], row["evidence"]))
    return rows


def push_pairs(send: Send, rows: list[dict], stamp: str) -> int:
    """Upsert the pairs, then delete those the load did not send. Returns how many were deleted.

    An empty load is refused: the delete would empty the table.
    """
    if not rows:
        raise ConfigError("no Workshop id pairs were read from the bucket; the table is left as it is")
    for start in range(0, len(rows), BATCH):
        send(
            "POST", f"/rest/v1/{PAIRS}?on_conflict=package_id,workshop_id,evidence", rows[start : start + BATCH], UPSERT
        )
    query = urllib.parse.urlencode({"loaded_at": f"lt.{stamp}", "select": "workshop_id"})
    return len(json.loads(send("DELETE", f"/rest/v1/{PAIRS}?{query}", None, "return=representation") or b"[]"))


def checked(send: Send) -> dict[int, str]:
    """When each item in workshop_items was last asked about, by Workshop id."""
    rows = supabase.read_items(send, ITEMS, "workshop_id,checked_at")
    return {int(row["workshop_id"]): row["checked_at"] for row in rows}


def sentinel_ids(send: Send) -> set[int]:
    """The Workshop ids rim-sentinel knows. Some are in no log."""
    return {int(row["workshop_id"]) for row in supabase.read_items(send, SENTINEL, "workshop_id")}


def due(workshop_ids: list[int], last: dict[int, str], now: dt.datetime, refresh_after_days: int) -> list[int]:
    """The ids to ask Steam about: those never asked about, in id order, then those last asked
    about more than refresh_after_days ago, the longest ago first."""
    limit = now - dt.timedelta(days=refresh_after_days)
    new = [w for w in workshop_ids if w not in last]
    stale = [(dt.datetime.fromisoformat(last[w]), w) for w in workshop_ids if w in last]
    return new + [w for when, w in sorted(stale) if when < limit]


def published_since(send: Send, since: dt.datetime) -> list[dict]:
    """The items published since then: their ids, when they were published and when last asked about.

    Steam hands out ids in order, so the newest items have the highest ones. The table is read down from
    the top until a whole page is older, since it is large and has no index by date. An item that kept an
    old id and was published much later is missed, and so is one that Steam has never shown: the weekly
    refresh has both."""
    out: list[dict] = []
    query = {"select": "workshop_id,created_at,checked_at", "order": "workshop_id.desc", "limit": supabase.PAGE}
    while True:
        page = json.loads(send("GET", f"/rest/v1/{ITEMS}?{urllib.parse.urlencode(query)}") or b"[]")
        recent = [row for row in page if row["created_at"] and dt.datetime.fromisoformat(row["created_at"]) >= since]
        out.extend(recent)
        if not recent or len(page) < supabase.PAGE:
            return out
        query["workshop_id"] = f"lt.{page[-1]['workshop_id']}"


def due_new(items: list[dict], now: dt.datetime) -> list[int]:
    """The ids of the new items to ask Steam about now, the longest unchecked first."""
    due = []
    for item in items:
        age = now - dt.datetime.fromisoformat(item["created_at"])
        checked_at = dt.datetime.fromisoformat(item["checked_at"])
        pause = next((pause for young, pause in NEW_ITEMS if age <= young), None)
        if pause is not None and now - checked_at >= pause:
            due.append((checked_at, item["workshop_id"]))
    return [workshop_id for _, workshop_id in sorted(due)]


def when(epoch) -> str | None:
    """A Steam time (epoch seconds) as ISO 8601 UTC, or None for none."""
    if not epoch:
        return None
    return dt.datetime.fromtimestamp(int(epoch), dt.UTC).isoformat().replace("+00:00", "Z")


def tags(detail: dict) -> list[str]:
    """The item's Workshop tags in Steam's order ("Mod", "1.7", "Translation"), each once."""
    out: list[str] = []
    for entry in detail.get("tags") or []:
        tag = creators.storable(entry.get("tag") or "") if isinstance(entry, dict) else None
        if tag and tag not in out:
            out.append(tag)
    return out


def item_row(detail: dict, stamp: str) -> dict | None:
    """A workshop_items row from one of Steam's records: all it says of a public item, the result alone
    for one Steam keeps from view, None for any other answer (which says nothing about the item)."""
    workshop_id = int(detail.get("publishedfileid") or 0)
    result = detail.get("result")
    if not workshop_id:
        return None
    if result == GONE:
        return {"workshop_id": workshop_id, "result": GONE, "checked_at": stamp}
    if result != FOUND:
        return None
    description = creators.storable(detail.get("description") or "")
    found = links.extract(description)
    hcontent = str(detail.get("hcontent_file") or "")
    # Only the Workshop's list says these. Left out of a row made from any other answer, so that
    # sending the row leaves the column as it is.
    listed = {column: detail[column] for column in LISTED if column in detail}
    return {
        "workshop_id": workshop_id,
        "result": FOUND,
        "app_id": int(detail.get("consumer_app_id") or 0) or None,
        "title": creators.storable(detail.get("title") or ""),
        "creator": str(detail.get("creator") or "") or None,
        "created_at": when(detail.get("time_created")),
        "updated_at": when(detail.get("time_updated")),
        "hcontent": hcontent if hcontent not in ("", "0") else None,
        "file_size": int(detail.get("file_size") or 0) or None,
        "banned": bool(detail.get("banned")),
        "source_links": found["source"],
        "channel_links": found["channel"],
        "tags": tags(detail),
        "description": description,
        "preview_url": detail.get("preview_url") or None,
        "subscriptions": int(detail.get("subscriptions") or 0),
        **listed,
        "checked_at": stamp,
    }


def send_items(send: Send, rows: list[dict]) -> None:
    """Upsert item_row's rows. A request's rows must share their keys, so the result-only ones go
    apart; they touch no other column, so a row that had a title keeps it."""
    for result in (FOUND, GONE):
        batch = [row for row in rows if row["result"] == result]
        if batch:
            send("POST", f"/rest/v1/{ITEMS}?on_conflict=workshop_id", batch, UPSERT)


def fill_items(
    send: Send,
    steam: Callable[[list[str]], list[dict]],
    workshop_ids: list[int],
    wait: Callable[[], None],
    counts: dict[str, int],
) -> None:
    """Ask Steam about each id, 100 a call, and send each answer as it comes, counting in `counts`
    (asked, found, gone, no_answer) as it goes, so a stop partway still says what was done."""
    for start in range(0, len(workshop_ids), repos.STEAM_BATCH):
        wait()
        chunk = workshop_ids[start : start + repos.STEAM_BATCH]
        stamp = now_iso()
        rows = {}
        for detail in steam([str(w) for w in chunk]):
            row = item_row(detail, stamp)
            if row is not None and row["workshop_id"] in chunk:
                rows[row["workshop_id"]] = row
        send_items(send, list(rows.values()))
        counts["asked"] += len(chunk)
        counts["found"] += sum(row["result"] == FOUND for row in rows.values())
        counts["gone"] += sum(row["result"] == GONE for row in rows.values())
        counts["no_answer"] += len(chunk) - len(rows)
        if (start // repos.STEAM_BATCH) % 20 == 19 or start + repos.STEAM_BATCH >= len(workshop_ids):
            say(f"  Steam: {counts['asked']}/{len(workshop_ids)} items")


def load(yield_to: list[str], refresh_after_days: int, limit: int = 0, dry_run: bool = False) -> int:
    """Load the pairs, ask Steam about the items due, then name the creators due. With dry_run, read
    and count only."""
    wait = identify.yielding(yield_to)
    env = load_env()
    pa.set_cpu_count(1)
    stamp = now_iso()
    rows = pair_rows(pairs_dataset(env), stamp)
    logged = {row["workshop_id"] for row in rows}
    packages = len({row["package_id"] for row in rows})
    say(f"  {len(rows)} pairs: {packages} packageIds, {len(logged)} Workshop ids")

    def send(method: str, path: str, body=None, prefer: str | None = None) -> bytes:
        return supabase.request(env, method, path, body, prefer, schema=SCHEMA)

    try:
        last = checked(send)
    except ConfigError:
        if not dry_run:
            raise
        say(f"  mods.{ITEMS} is not there yet: every item counts as due")
        last = {}
    known = sentinel_ids(send)
    # An item in the table stays due whatever put it there: `pull`, or a log since removed.
    workshop_ids = sorted(logged | known | set(last))
    from_table = len(last.keys() - logged - known)
    say(f"  {len(known - logged)} more Workshop ids from rim-sentinel, {from_table} more from mods.{ITEMS}")
    todo = due(workshop_ids, last, dt.datetime.now(dt.UTC), refresh_after_days)
    if limit:
        todo = todo[:limit]
    if dry_run:
        print(f"RESULT workshop dry-run pairs={len(rows)} items={len(workshop_ids)} due={len(todo)}")
        if not last:
            return 0
        return creators.load(send, steam_key(env), wait, dry_run=True)
    wait()
    deleted = push_pairs(send, rows, stamp)
    say(f"  pairs sent; {deleted} no log shows any more deleted")
    counts = {"asked": 0, "found": 0, "gone": 0, "no_answer": 0}
    outcome, code = "ok", 0
    try:
        fill_items(send, repos.Net(None, 1.0).steam, todo, wait, counts)
    except GiveUp as exc:
        # What was sent stays; the next run asks about the rest.
        say(f"  {exc}")
        outcome, code = "stopped", 1
    print(
        f"RESULT workshop {outcome} pairs={len(rows)} deleted={deleted} items={len(workshop_ids)} due={len(todo)} "
        + " ".join(f"{key}={value}" for key, value in counts.items())
    )
    return code or creators.load(send, steam_key(env), wait)


def load_new(yield_to: list[str], dry_run: bool = False) -> int:
    """Ask Steam again about the items published lately. With dry_run, read and count only."""
    wait = identify.yielding(yield_to)
    env = load_env()

    def send(method: str, path: str, body=None, prefer: str | None = None) -> bytes:
        return supabase.request(env, method, path, body, prefer, schema=SCHEMA)

    wait()
    now = dt.datetime.now(dt.UTC)
    items = published_since(send, now - max(young for young, _ in NEW_ITEMS))
    todo = due_new(items, now)
    if dry_run:
        print(f"RESULT new-items dry-run items={len(items)} due={len(todo)}")
        return 0
    counts = {"asked": 0, "found": 0, "gone": 0, "no_answer": 0}
    outcome, code = "ok", 0
    try:
        fill_items(send, repos.Net(None, 1.0).steam, todo, wait, counts)
    except GiveUp as exc:
        # What was sent stays; the next run asks about the rest.
        say(f"  {exc}")
        outcome, code = "stopped", 1
    print(
        f"RESULT new-items {outcome} items={len(items)} due={len(todo)} "
        + " ".join(f"{key}={value}" for key, value in counts.items())
    )
    return code
