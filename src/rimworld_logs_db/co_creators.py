"""co-creators: the other accounts Steam lists as creators of an item, in mods.workshop_items.co_creators.

Steam's record of an item names only the account that owns it, and the Workshop page that names them all
refuses anyone who reads pages in number. IPublishedFileService/GetUserFiles is the way round: asked for an
account's files, it returns the ones it co-created too. So each account is asked for its files, up to 500 ids a
call, and an item another account owns has this one as a co-creator. The call needs the Steam key
(settings.steam_key).

Who is asked: every account that owns an item on the Workshop, and every co-creator already known. One that has
never published an item of its own is not known here, so it stays missing.

About 19,000 accounts, a call each for nearly all of them. Each has its day of the week, by its Steam id, so
a daily run asks a seventh and nothing needs to remember who was asked when. `--all` asks everyone.

An account whose files Steam does not show answers with none, as does one that has none left. That says nothing, so
it takes no credit away. Neither does a list that came short of the total Steam gave with it.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Callable, Iterable

from . import steamapi, supabase
from .common import GiveUp, say
from .settings import load_env, steam_key

FILES = "/IPublishedFileService/GetUserFiles/v1/"
RIMWORLD = 294100
PAGE = 500  # the most ids one call returns
PAUSE = 0.2  # seconds before each call; Steam allows a key 100,000 a day
DAYS = 7
ITEMS = "workshop_items"
SCHEMA = "mods"
BATCH = 1000
# Accounts asked before what changed is written, so a run that stops keeps nearly all it learned.
FLUSH = 500

Send = Callable[..., bytes]
Ask = Callable[[str], tuple[set[int], bool]]


def files(key: str, steamid: str) -> tuple[set[int], bool]:
    """The ids of this account's RimWorld files, co-created ones included, and whether that is all of them."""

    def hollow(answer: dict) -> str | None:
        return None if isinstance(answer.get("total"), int) else "an answer with no total"

    found: set[int] = set()
    page = 1
    while True:
        params = {"steamid": steamid, "appid": RIMWORLD, "ids_only": 1, "numperpage": PAGE, "page": page}
        answer = steamapi.get(FILES, params, key, "Steam's list of an account's files", hollow, PAUSE)
        got = answer.get("publishedfiledetails") or []
        found.update(int(file["publishedfileid"]) for file in got)
        if not got or page * PAGE >= answer["total"]:
            return found, len(found) >= answer["total"]
        page += 1


def todays(accounts: Iterable[str], day: dt.date) -> list[str]:
    """The accounts whose day this is."""
    return [a for a in accounts if int(a) % DAYS == day.toordinal() % DAYS]


class Credits:
    """Who co-created what, as the table has it, and what an account's own list changes in it."""

    def __init__(self, items: list[dict]):
        self.owner = {i["workshop_id"]: i["creator"] for i in items}
        self.stored = {i["workshop_id"]: i["co_creators"] for i in items if i["co_creators"] is not None}
        self.now: dict[int, set[str]] = defaultdict(set)
        self.of: dict[str, set[int]] = defaultdict(set)
        self.touched: set[int] = set()
        self.subscribers: dict[str, int] = defaultdict(int)
        for i in items:
            self.subscribers[i["creator"]] += i.get("subscriptions") or 0
        for workshop_id, accounts in self.stored.items():
            for account in accounts:
                if account == self.owner[workshop_id]:  # the item was handed over to it
                    self.touched.add(workshop_id)
                else:
                    self.now[workshop_id].add(account)
                    self.of[account].add(workshop_id)

    def accounts(self) -> list[str]:
        """Everyone to ask, those with the most subscribers first, so a run that stops has done the best known mods."""
        accounts = {a for a in (*self.owner.values(), *self.of) if a and a.isdecimal()}
        return sorted(accounts, key=lambda a: (-self.subscribers.get(a, 0), a))

    def learn(self, account: str, ids: set[int], whole: bool) -> None:
        """Takes in one account's list. An item the table has no row for is left alone, as one made here would
        lack the rest."""
        theirs = {i for i in ids if i in self.owner and self.owner[i] != account}
        gone = self.of[account] - theirs if whole and ids else set()
        for workshop_id in theirs - self.of[account]:
            self.now[workshop_id].add(account)
        for workshop_id in gone:
            self.now[workshop_id].discard(account)
        self.touched |= theirs - self.of[account] | gone
        self.of[account] = self.of[account] - gone | theirs

    def changed(self) -> list[dict]:
        """The rows to write, given once. An item whose last co-creator left gets an empty list, as a null would
        read as not known."""
        rows = []
        for workshop_id in sorted(self.touched):
            accounts = sorted(self.now[workshop_id])
            if accounts != self.stored.get(workshop_id, []):
                rows.append({"workshop_id": workshop_id, "co_creators": accounts})
                self.stored[workshop_id] = accounts
        self.touched.clear()
        return rows


def fill(send: Send, ask: Ask, credits: Credits, accounts: list[str], counts: dict[str, int]) -> None:
    """Asks for each account's files and writes the items whose co-creators changed, counting as it goes."""

    def write() -> None:
        rows = credits.changed()
        for first in range(0, len(rows), BATCH):
            send("POST", f"/rest/v1/{ITEMS}?on_conflict=workshop_id", rows[first : first + BATCH], supabase.UPSERT)
        counts["items"] += len(rows)

    try:
        for n, account in enumerate(accounts, 1):
            ids, whole = ask(account)
            credits.learn(account, ids, whole)
            counts["asked"] += 1
            counts["none"] += not ids
            counts["short"] += not whole
            if n % FLUSH == 0:
                write()
                say(f"  Steam: {n}/{len(accounts)} accounts, {counts['items']} items written")
    finally:
        write()


def load(everyone: bool = False, dry_run: bool = False) -> int:
    env = load_env()
    key = steam_key(env)
    if not key:
        say("  no Steam key is set (STEAM_API_KEY or STEAM_ENV): co-creators stay as they are")
        print("RESULT co-creators skipped reason=no-key")
        return 0

    def send(method: str, path: str, body=None, prefer: str | None = None) -> bytes:
        return supabase.request(env, method, path, body, prefer, schema=SCHEMA)

    # Items Steam no longer shows too: a co-creator's name on one stays as it was.
    credits = Credits(
        supabase.read_items(send, ITEMS, "workshop_id,creator,co_creators,subscriptions", app_id=f"eq.{RIMWORLD}")
    )
    accounts = credits.accounts()
    due = accounts if everyone else todays(accounts, dt.datetime.now(dt.UTC).date())
    if dry_run:
        print(f"RESULT co-creators dry-run accounts={len(accounts)} due={len(due)}")
        return 0
    counts = {"asked": 0, "none": 0, "short": 0, "items": 0}
    outcome, code = "ok", 0
    try:
        fill(send, lambda account: files(key, account), credits, due, counts)
    except GiveUp as exc:
        say(f"  {exc}")
        outcome, code = "stopped", 1
    print(
        f"RESULT co-creators {outcome} accounts={len(accounts)} due={len(due)} "
        + " ".join(f"{name}={value}" for name, value in counts.items())
    )
    return code
