"""The names in mods.log_items: each item's creator, as Steam shows the account today.

Steam's record of an item names its creator only by Steam id. The name comes from
ISteamUser/GetPlayerSummaries, 100 accounts a call, which answers a private profile too and
leaves out an account it no longer has. That call needs a Steam Web API key (settings.steam_key),
sent on a header, never in the URL.

An account is due when one of its items was never given a name check, or when its last check is
older than MAX_AGE_DAYS: people rename themselves. The answer is written to every item of the
account. An account Steam leaves out keeps the name it had, with the new check time.

rim-sentinel keeps the names of its own items' creators in mods.creators. This step neither
reads nor writes that table; mods.known_items prefers it and falls back to the names here.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from . import listing, supabase
from .common import GiveUp, now_iso, say
from .settings import USER_AGENT

PLAYERS = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
STEAM_BATCH = 100  # the most accounts one call takes
STEAM_PAUSE = 1.0
MAX_AGE_DAYS = 7
# Steam returning none of this many accounts is a failed answer, not that many deleted accounts.
HOLLOW = 10
ITEMS = "log_items"
BATCH = 1000
PAGE = 1000

Send = Callable[..., bytes]


def storable(name: str) -> str:
    """The name without what Postgres text refuses: null characters and halves of a split character."""
    return name.replace("\0", "").encode("utf-8", "ignore").decode("utf-8")


def names(key: str, steamids: list[str]) -> dict[str, str]:
    """The name of each account Steam returns, of up to 100.

    Errors are reported by type alone: Python's own message about a header it cannot send quotes
    the header, which is the key."""
    query = urllib.parse.urlencode({"steamids": ",".join(steamids)})
    headers = {"User-Agent": USER_AGENT, "x-webapi-key": key}
    delay, last = 2.0, ""
    for _ in range(listing.ATTEMPTS):
        time.sleep(STEAM_PAUSE)
        request = urllib.request.Request(f"{PLAYERS}?{query}", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                players = json.loads(response.read())["response"]["players"]
            if players or len(steamids) < HOLLOW:
                found = {str(p.get("steamid")): storable(p.get("personaname") or "") for p in players}
                return {steamid: name for steamid, name in found.items() if name}
            last = "an answer with no accounts"
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            if exc.code in (400, 401, 403):
                raise GiveUp(f"Steam's account names: {last}, so the Steam key was refused or is missing") from exc
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError) as exc:
            last = type(exc).__name__
        time.sleep(delay)
        delay = min(delay * 2, 300.0)
    raise GiveUp(f"Steam's account names: still failing, last {last}")


def read_items(send: Send, steamids: list[str] | None = None) -> list[dict]:
    """The log_items rows of these creators, or of every creator, with the columns this step needs."""
    creators = "not.is.null" if steamids is None else f"in.({','.join(steamids)})"
    out: list[dict] = []
    while True:
        query = urllib.parse.urlencode(
            {
                "select": "workshop_id,result,checked_at,creator,name_checked_at",
                "creator": creators,
                "order": "workshop_id",
                "limit": PAGE,
                "offset": len(out),
            }
        )
        page = json.loads(send("GET", f"/rest/v1/{ITEMS}?{query}") or b"[]")
        out.extend(page)
        if len(page) < PAGE:
            return out


def due(items: list[dict], now: dt.datetime) -> list[str]:
    """The accounts to ask Steam about: those with an item never checked first, then the longest
    unchecked."""
    never = dt.datetime.min.replace(tzinfo=dt.UTC)
    oldest: dict[str, dt.datetime] = {}
    for item in items:
        stamp = item["name_checked_at"]
        checked = dt.datetime.fromisoformat(stamp) if stamp else never
        oldest[item["creator"]] = min(checked, oldest.get(item["creator"], checked))
    limit = now - dt.timedelta(days=MAX_AGE_DAYS)
    return [creator for checked, creator in sorted((c, k) for k, c in oldest.items()) if checked < limit]


def fill(
    send: Send,
    ask: Callable[[list[str]], dict[str, str]],
    steamids: list[str],
    wait: Callable[[], None],
    counts: dict[str, int],
) -> None:
    """Ask for each account's name, 100 a call, and write each answer as it comes, counting in
    `counts` (asked, named, no_name, items) as it goes."""
    for start in range(0, len(steamids), STEAM_BATCH):
        wait()
        chunk = steamids[start : start + STEAM_BATCH]
        found = ask(chunk)
        stamp = now_iso()
        named, unnamed = [], []
        # An upsert must carry every required column, so result and checked_at go back as they are.
        # They are read here, not at the start, so a check another run made meanwhile is kept.
        for item in read_items(send, chunk):
            row = {
                "workshop_id": item["workshop_id"],
                "result": item["result"],
                "checked_at": item["checked_at"],
                "name_checked_at": stamp,
            }
            if item["creator"] in found:
                named.append({**row, "creator_name": found[item["creator"]]})
            else:
                unnamed.append(row)
        # A request's rows must share their keys, and an unnamed row must not touch the name it has.
        for rows in (named, unnamed):
            for first in range(0, len(rows), BATCH):
                send(
                    "POST",
                    f"/rest/v1/{ITEMS}?on_conflict=workshop_id",
                    rows[first : first + BATCH],
                    supabase.UPSERT,
                )
        answered = sum(steamid in found for steamid in chunk)
        counts["asked"] += len(chunk)
        counts["named"] += answered
        counts["no_name"] += len(chunk) - answered
        counts["items"] += len(named)
        if (start // STEAM_BATCH) % 20 == 19 or start + STEAM_BATCH >= len(steamids):
            say(f"  Steam: {counts['asked']}/{len(steamids)} accounts")


def load(send: Send, key: str | None, wait: Callable[[], None], dry_run: bool = False) -> int:
    """Name the creators that are due. Without a key, say so and do nothing."""
    if not key:
        say("  no Steam key is set (STEAM_API_KEY or STEAM_ENV): creators keep the names they have")
        print("RESULT creators skipped reason=no-key")
        return 0
    accounts = due(read_items(send), dt.datetime.now(dt.UTC))
    if dry_run:
        print(f"RESULT creators dry-run due={len(accounts)}")
        return 0
    counts = {"asked": 0, "named": 0, "no_name": 0, "items": 0}
    outcome, code = "ok", 0
    try:
        fill(send, lambda steamids: names(key, steamids), accounts, wait, counts)
    except GiveUp as exc:
        # What was written stays; the next run asks about the rest.
        say(f"  {exc}")
        outcome, code = "stopped", 1
    print(
        f"RESULT creators {outcome} due={len(accounts)} "
        + " ".join(f"{name}={value}" for name, value in counts.items())
    )
    return code
