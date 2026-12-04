"""repos: match the mods in the archive to their source repositories on GitHub.

The result is the mod_repos table: one row for each mod and repository whose
About.xml names that mod's packageId. That check is the only thing that puts a
row in the table. Everything else here only proposes repositories for it:

1. Steam links. Every log lists each mod as "Name(packageId)", and the
   modlists files keep both, so the mod's name comes from the newest log
   loading it. Steam's public Workshop search
   for that name needs no key, and Steam's GetPublishedFileDetails returns each
   hit's tags and description, 100 items a call. Steam keeps no packageId, so
   the mod's page is taken from the hits titled with its name, or starting
   with it (choose_item says how). A link to github.com in that page's
   description is its author's pointer to the source. Each linked repository
   is checked in full: every About/About.xml in its tree.
2. Owner sweep. The owner of every repository found by any source, and every
   GitHub profile a description links, has their repositories listed, and
   each one is checked at its root About/About.xml. One link on one mod's page
   maps the rest of that author's mods: the Vanilla Expanded framework's link
   reaches the whole Vanilla-Expanded organization.
3. Name search, off unless asked for (`--search N`). GitHub's repository search
   runs the Steam title of the N most-used mods still unmatched, and its top
   five hits are checked in full. Owners it finds are swept too.
4. Code search, off unless asked for (`--code-search N`). GitHub's code search
   looks for the packageId in files named About.xml, for the N most-used mods
   still unmatched, and the owner of each hit that checks out is swept before
   the next search. It needs no Workshop page, so it reaches mods that are
   not on the Workshop or whose page links no source, but it allows 10
   searches a minute, and GitHub's code index
   leaves out whole repositories: of 12 repositories known to declare a mod at
   their root, it found 9 (2026-12-02). It finds no forks either.

A fork counts in the sweep and in code search only when its root About.xml
declares a packageId its parent's does not. A continuation renames the mod
(MemeGoddess's Pick Up And Haul is memegoddess.pickupandhaul, forked from
Mehni's mehni.pickupandhaul); a copy kept for a pull request or a private patch
keeps the name, and 42 of the 57 forks in Mehni's network do. A fork a Workshop
page links counts whatever it declares.

The sweep and code search read the root About/About.xml only. Code search
finds the copies that modpacks, mod managers' test fixtures and download dumps
keep in subfolders, and each of those passes the About.xml check, so a
subfolder About.xml counts only in a repository a Workshop page links.

A row says that an About.xml in that repository names that packageId. It does
not say who wrote the mod: a copy of a mod committed without GitHub's fork
button counts too. Where several repositories name one packageId,
`is_primary` marks one: the repository the mod's Workshop page links, then one
that is not a fork, then one that is not archived, then the most recently
pushed. `fork_of` names the root of a fork's network, so continuations can be
grouped with the mod they continue. `license` is the SPDX id GitHub's license
detection gives the repository; it comes in the same answers as the rest, so
it costs no call of its own.

Answers from Steam and GitHub are kept in repos.sqlite, apart from the index,
and reused for `--max-age` days, so a run that stops can be started again and a
weekly run costs little. API calls use the same token as `index`, and wait out
the hourly allowance when it runs low. About.xml files come from GitHub's raw
file host, which is not counted against that allowance, at a capped rate with
the same pause-and-stop rule as `fetch`.
"""

from __future__ import annotations

import concurrent.futures as cf
import contextlib
import datetime as dt
import html
import http.client
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq

from . import bucket, download, listing
from .common import GiveUp, NotFound, now_iso, parse_time, say
from .layout import MOD_REPOS_KEY, MODLISTS, REPOS
from .settings import USER_AGENT, load_env

STEAM_DETAILS = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
RAW_FILES = "raw.githubusercontent.com"
# Steam's public Workshop search: a web page, not an API, so it is asked politely, one page at a time.
STEAM_SEARCH = "https://steamcommunity.com/workshop/browse/"
STEAM_SEARCH_PAUSE = 1.5
# A Workshop page listing this version or a later one is preferred to one that stops earlier.
CURRENT_VERSION = (1, 6)
VERSION_TAG = re.compile(r"(\d+)\.(\d+)")
# The page carries its results as JSON in this script element.
SSR_DATA = re.compile(r'<script type="application/json" id="valve-ssr-data"[^>]*>(.*?)</script>', re.S)
MARKUP = re.compile(r"<[^>]+>")
STEAM_BATCH = 100
STEAM_PAUSE = 1.0
MAX_LINKS_PER_MOD = 6
MAX_ABOUT_FILES = 30
MAX_ABOUT_BYTES = 1 << 20
ROOT_ABOUT = "About/About.xml"
# An owner's first 1,000 repositories. A description that credits a large organization would otherwise
# cost a raw request for every repository it has.
MAX_OWNER_PAGES = 10
SEARCH_HITS = 5
# Code search allows 10 requests a minute. A popular mod's hits are mostly other mods' About.xml files listing it
# as a dependency, so only the first 20 root About.xml hits are read.
CODE_PAUSE = 6.0
CODE_HITS = 100
CODE_ROOT_HITS = 20
SEARCHABLE = re.compile(r"[a-z0-9][a-z0-9._-]*")
# Enough requests in flight that the --rps cap, not the host's latency, sets the pace: four managed
# 2.6 a second against a cap of 4 (2026-12-02).
RAW_WORKERS = 8

# Paths under github.com that are site pages, not users or organizations.
NOT_OWNERS = {
    "about", "apps", "collections", "customer-stories", "enterprise", "explore", "features", "issues",
    "login", "marketplace", "new", "notifications", "orgs", "pricing", "pulls", "readme", "search",
    "security", "settings", "site", "sponsors", "topics", "trending",
}  # fmt: skip
# github.com, not gist.github.com or any other subdomain, then an owner and maybe a repository.
LINK = re.compile(r"(?<![\w.-])(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})(?:/([A-Za-z0-9._-]+))?", re.I)
DEPENDENCY_LISTS = re.compile(
    r"<(modDependencies\w*|loadAfter\w*|loadBefore\w*|incompatibleWith\w*|forceLoad\w*)\b[^>]*>.*?</\1\s*>",
    re.S | re.I,
)

SCHEMA = pa.schema(
    [
        ("package_id", pa.string()),
        ("repo", pa.string()),
        ("is_primary", pa.bool_()),
        ("found_by", pa.string()),
        ("workshop_id", pa.int64()),
        ("about_path", pa.string()),
        ("fork", pa.bool_()),
        ("fork_of", pa.string()),
        ("archived", pa.bool_()),
        ("license", pa.string()),
        ("stars", pa.int32()),
        ("pushed_at", pa.timestamp("s", tz="UTC")),
        ("checked_at", pa.timestamp("s", tz="UTC")),
    ]
)

CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS workshop (
    workshop_id   TEXT PRIMARY KEY,
    ok            INTEGER NOT NULL,      -- Steam returned the item
    title         TEXT,
    subscriptions INTEGER,
    links         TEXT NOT NULL,         -- JSON list of owner/name the description links
    owners        TEXT NOT NULL,         -- JSON list of GitHub profiles the description links
    fetched_at    TEXT NOT NULL,
    tags          TEXT                   -- JSON list of the item's tags; NULL in rows cached before tags were kept
);
CREATE TABLE IF NOT EXISTS repos (
    key            TEXT PRIMARY KEY,     -- owner/name as asked for, lower case
    full_name      TEXT,                 -- owner/name as GitHub names it now; NULL when there is none
    default_branch TEXT,
    fork           INTEGER,
    archived       INTEGER,
    stars          INTEGER,
    pushed_at      TEXT,
    depth          TEXT NOT NULL,        -- tree: every About.xml was read; root: About/About.xml only
    about          TEXT NOT NULL,        -- JSON list of [path, packageId]; a fork's copy of its parent's is left out
    checked_at     TEXT NOT NULL,
    fork_of        TEXT,                 -- a fork's network root, owner/name
    license        TEXT                  -- GitHub's SPDX id; '' for none; NULL if cached before licenses were kept
);
CREATE TABLE IF NOT EXISTS owners (
    owner    TEXT PRIMARY KEY,           -- lower case
    repos    INTEGER NOT NULL,
    swept_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS searches (
    package_id  TEXT PRIMARY KEY,
    hits        TEXT NOT NULL,           -- JSON list of owner/name
    searched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS names (
    package_id TEXT PRIMARY KEY,
    name       TEXT NOT NULL,           -- as the newest log loading the mod printed it
    week       TEXT NOT NULL            -- that log's week
);
CREATE TABLE IF NOT EXISTS steam_searches (
    package_id  TEXT PRIMARY KEY,
    name        TEXT NOT NULL,           -- the name searched for
    hits        TEXT NOT NULL,           -- JSON list of {workshop_id, title}, Steam's order
    searched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS code_searches (
    package_id  TEXT PRIMARY KEY,
    hits        TEXT NOT NULL,           -- JSON list of {repo, path, ref}: root About.xml files declaring it
    searched_at TEXT NOT NULL
);
"""


class Refused(Exception):
    """The raw file host refused five requests in a row."""


# What a description, an About.xml and a set of candidates say. No network here.


def github_links(text: str | None) -> tuple[list[str], list[str]]:
    """The repositories (owner/name) and bare profiles (owner) a description links, each once, in order."""
    repos: dict[str, str] = {}
    owners: dict[str, str] = {}
    for owner, name in LINK.findall(text or ""):
        if owner.lower() in NOT_OWNERS:
            continue
        name = re.sub(r"\.git$", "", name.rstrip("."), flags=re.I)
        if not name:
            owners.setdefault(owner.lower(), owner)
        elif name not in (".", ".."):
            repos.setdefault(f"{owner}/{name}".lower(), f"{owner}/{name}")
    return list(repos.values()), list(owners.values())


def about_package_id(raw: bytes) -> str | None:
    """The packageId an About.xml declares for its own mod, in lower case.

    Only a direct child of the root counts: About.xml also names other mods'
    packageIds in its dependency and load-order lists. A file that does not
    parse is read with a pattern, after those lists and comments are cut out.
    """
    raw = raw[:MAX_ABOUT_BYTES].removeprefix(b"\xef\xbb\xbf")
    try:
        value = ET.fromstring(raw).findtext("packageId") or ""
    except ET.ParseError:
        text = re.sub(r"<!--.*?-->", "", raw.decode("utf-8", "replace"), flags=re.S)
        found = re.search(r"<packageId>\s*([^<\s]+)\s*</packageId>", DEPENDENCY_LISTS.sub("", text), re.I)
        value = found.group(1) if found else ""
    return value.strip().lower() or None


def same_title(text: str) -> str:
    """A title or mod name as compared: markup, case and runs of spaces left out."""
    return " ".join(MARKUP.sub("", html.unescape(text)).casefold().split())


def search_results(page: str) -> list[dict]:
    """The items on a Workshop search page, in Steam's order, as {workshop_id, title}.

    Raises ValueError when the page does not carry its results where Steam puts
    them, so a change on Steam's side stops the step instead of matching nothing.
    """
    found = SSR_DATA.search(page)
    if not found:
        raise ValueError("no results data on the Workshop search page")
    lists: list[list] = []

    def walk(value) -> None:
        if isinstance(value, str) and value[:1] in "{[":
            with contextlib.suppress(ValueError):
                walk(json.loads(value))
        elif isinstance(value, dict):
            if isinstance(value.get("results"), list) and "total_count" in value:
                lists.append(value["results"])
            for inner in value.values():
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)

    walk(json.loads(found.group(1)))
    if not lists:
        raise ValueError("no result list in the Workshop search page's data")
    return [
        {"workshop_id": str(item["publishedfileid"]), "title": item.get("title") or ""}
        for item in lists[0]
        if str(item.get("publishedfileid", "")).isdigit()
    ]


def titled(name: str, hits: list[dict]) -> dict[str, bool]:
    """The search hits that may be the mod's page, mapped to whether the title is exactly its name.

    A title that starts with the name, followed by anything but a letter or digit,
    may be the page too: a continuation's About.xml often keeps the original's name
    while its page adds "Continued", "[Adopted]" or a version.
    """
    wanted = same_title(name)
    found = {}
    for hit in hits:
        title = same_title(hit["title"])
        if title == wanted or (title.startswith(wanted) and not title[len(wanted)].isalnum()):
            found[hit["workshop_id"]] = title == wanted
    return found


def leave_claimed(candidates: dict[str, dict[str, bool]]) -> dict[str, dict[str, bool]]:
    """Each mod's candidate pages, less those whose title is exactly another mod's name.

    `candidates` maps each packageId to titled()'s answer for its name. "Replace
    Stuff - Continued" starts with "Replace Stuff", but it is the page of the mod
    by that exact name, so it is not a candidate for Replace Stuff.
    """
    exact_for: dict[str, set[str]] = {}
    for package_id, found in candidates.items():
        for workshop_id, exact in found.items():
            if exact:
                exact_for.setdefault(workshop_id, set()).add(package_id)
    return {
        package_id: {w: exact for w, exact in found.items() if exact or not exact_for.get(w, set()) - {package_id}}
        for package_id, found in candidates.items()
    }


def supports_current(tags: list[str]) -> bool:
    """Whether a Workshop item's tags list a game version of 1.6 or later."""
    return any(
        (int(found[1]), int(found[2])) >= CURRENT_VERSION for tag in tags if (found := VERSION_TAG.fullmatch(tag))
    )


def choose_item(items: list[dict], exact: set[str]) -> dict | None:
    """Of the Workshop pages that may be one mod's, the one taken as its page.

    `exact` holds the ids whose title is exactly the mod's name. A page listing 1.6
    or later comes first, because an abandoned original often keeps the title the
    continuation's About.xml still carries; then the exact title; then the most
    subscribers. A translation counts only with the exact title, which is how a
    translation mod's own page is found.
    """
    found = [
        item for item in items if item["ok"] and (item["workshop_id"] in exact or "Translation" not in item["tags"])
    ]
    return max(
        found,
        key=lambda item: (
            supports_current(item["tags"]),
            item["workshop_id"] in exact,
            item["subscriptions"] or 0,
            item["workshop_id"],
        ),
        default=None,
    )


def primary_key(candidate: dict) -> tuple:
    """Sort key for the repositories naming one packageId: the highest is marked primary."""
    return (
        candidate["found_by"] == "steam_link",
        not candidate["fork"],
        not candidate["archived"],
        candidate["pushed_at"] or "",
        candidate["stars"] or 0,
        candidate["repo"].lower(),
    )


def most_used(counts: Counter, min_logs: int, top: int) -> list[tuple[str, int]]:
    """Mods by the number of logs loading them, most first. Core and the DLC are left out."""
    mods = sorted(
        ((package_id, n) for package_id, n in counts.items() if n >= min_logs and not package_id.startswith("ludeon.")),
        key=lambda pair: (-pair[1], pair[0]),
    )
    return mods[:top] if top else mods


def code_query(package_id: str) -> str:
    return f'"{package_id}" filename:About.xml'


# Reading the mod lists.


def modlists_dataset(local: Path | None) -> ds.Dataset:
    """The modlists files: a local folder laid out like the bucket's modlists/, or the bucket itself."""
    if local is not None:
        return ds.dataset(local, format="parquet", partitioning="hive")
    env = load_env()
    files = bucket.arrow_filesystem(env)
    return ds.dataset(f"{env['R2_BUCKET']}/{MODLISTS}", filesystem=files, format="parquet", partitioning="hive")


def mod_counts(dataset: ds.Dataset, newest: dict[str, str] | None = None) -> Counter:
    """How many logs load each packageId, in lower case. Reads the mods column only.

    `newest`, when given, is filled with the newest week each packageId appears in.
    """
    counts: Counter = Counter()
    for batch in dataset.to_batches(columns=["mods", "week"]):
        flat = pc.utf8_lower(pc.list_flatten(batch.column("mods")))
        # A batch comes from one file, and a file holds one week.
        week = batch.column("week")[0].as_py() if batch.num_rows else ""
        for entry in pc.value_counts(flat).to_pylist():
            if entry["values"]:
                counts[entry["values"]] += entry["counts"]
                if newest is not None and week > newest.get(entry["values"], ""):
                    newest[entry["values"]] = week
    return counts


def mod_names(dataset: ds.Dataset, newest: dict[str, str]) -> dict[str, str]:
    """Each mod's name, as a log in its newest week printed it before the packageId.

    `newest` maps each packageId wanted to the newest week it appears in. Only
    those weeks are read, newest first, and reading stops once every mod has a
    name. A log that printed an empty name is passed over for the next one.
    """
    pending = set(newest)
    names: dict[str, str] = {}
    for week in sorted(set(newest.values()), reverse=True):
        if not pending:
            break
        if not any(newest[package_id] == week for package_id in pending):
            continue
        for batch in dataset.to_batches(columns=["mods", "mod_names"], filter=pc.field("week") == week):
            logs = zip(batch.column("mods").to_pylist(), batch.column("mod_names").to_pylist(), strict=True)
            for mods, printed in logs:
                for package_id, name in zip(mods or [], printed or [], strict=True):
                    package_id = package_id.lower()
                    if package_id in pending and name:
                        names[package_id] = name
                        pending.discard(package_id)
            if not any(newest[package_id] == week for package_id in pending):
                break
    return names


# The network.


class Net:
    """Every call to Steam and GitHub this step makes. The tests replace it with a fake."""

    def __init__(self, token: str | None, rps: float) -> None:
        self.token = token
        self.throttle = download.Throttle(rps)
        self.stop = threading.Event()
        self.api_calls = 0
        self.code_searches = 0
        self.steam_searches = 0
        self.next_code_search = 0.0

    def api(self, path: str):
        """GET an API path as JSON; None when GitHub has nothing there."""
        self.api_calls += 1
        try:
            body, headers = listing.api_get(path, self.token)
        except NotFound:
            return None
        listing.wait_for_budget([headers], 1)
        return body

    def search(self, query: str) -> list[str]:
        """owner/name of the top repository search hits."""
        body = self.api(f"/search/repositories?per_page={SEARCH_HITS}&q={urllib.parse.quote(query)}")
        return [item["full_name"] for item in (body or {}).get("items", [])[:SEARCH_HITS]]

    def code_search(self, query: str) -> list[dict]:
        """Code search hits, each a repository, a path and the commit GitHub indexed, paced to 10 a minute."""
        time.sleep(max(0.0, self.next_code_search - time.monotonic()))
        self.code_searches += 1
        headers = None
        try:
            body, headers = listing.api_get(
                f"/search/code?per_page={CODE_HITS}&q={urllib.parse.quote(query)}", self.token
            )
        except NotFound:
            return []
        except GiveUp as exc:
            if "HTTP 422" in str(exc):  # a query GitHub will not run; one mod's search, not the whole step
                return []
            raise
        finally:
            wait = CODE_PAUSE
            if headers is not None and headers.get("x-ratelimit-remaining") == "0":
                wait = max(wait, int(headers.get("x-ratelimit-reset", "0")) - time.time() + 1)
            self.next_code_search = time.monotonic() + wait
        hits = []
        for item in body.get("items", []):
            ref = urllib.parse.parse_qs(urllib.parse.urlsplit(item.get("url", "")).query).get("ref", ["HEAD"])[0]
            hits.append({"repo": item["repository"]["full_name"], "path": item["path"], "ref": ref})
        return hits

    def raw(self, full_name: str, ref: str, path: str) -> bytes | None:
        """One file from GitHub's raw file host, or None when it has none."""
        url = f"https://{RAW_FILES}/{full_name}/{urllib.parse.quote(ref)}/{urllib.parse.quote(path)}"
        failures, delay, last = 0, 2.0, ""
        while failures < download.MAX_FAILURES:
            self.throttle.wait(self.stop)
            if self.stop.is_set():
                raise Refused
            try:
                request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(request, timeout=30) as response:
                    body = response.read(MAX_ABOUT_BYTES)
                self.throttle.succeeded()
                return body
            except urllib.error.HTTPError as exc:
                if exc.code in (404, 410, 451):
                    return None
                if exc.code in (403, 429):
                    if self.throttle.refused(exc.headers.get("retry-after")) >= download.MAX_REFUSALS:
                        self.stop.set()
                    continue
                last = f"HTTP {exc.code}"
            except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
                last = repr(exc)
            failures += 1
            time.sleep(delay)
            delay *= 2
        raise GiveUp(f"{url}: still failing, last {last}")

    def steam(self, workshop_ids: list[str]) -> list[dict]:
        """Steam's details for up to 100 Workshop items."""
        form = {"itemcount": len(workshop_ids)}
        form.update({f"publishedfileids[{n}]": workshop_id for n, workshop_id in enumerate(workshop_ids)})
        body = urllib.parse.urlencode(form).encode()
        delay, last = 2.0, ""
        for _ in range(listing.ATTEMPTS):
            time.sleep(STEAM_PAUSE)
            request = urllib.request.Request(STEAM_DETAILS, data=body, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    return json.loads(response.read())["response"].get("publishedfiledetails", [])
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError) as exc:
                last = repr(exc)
            time.sleep(delay)
            delay = min(delay * 2, 300.0)
        raise GiveUp(f"Steam's item details: still failing, last {last}")

    def workshop_search(self, name: str) -> list[dict]:
        """The first page of Steam's Workshop search for a mod's name, ranked by text match."""
        query = urllib.parse.urlencode({"appid": 294100, "browsesort": "textsearch", "searchtext": name})
        delay, last = 2.0, ""
        for _ in range(listing.ATTEMPTS):
            time.sleep(STEAM_SEARCH_PAUSE)
            request = urllib.request.Request(f"{STEAM_SEARCH}?{query}", headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    page = response.read().decode("utf-8", "replace")
                self.steam_searches += 1
                return search_results(page)
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
                last = repr(exc)
            time.sleep(delay)
            delay = min(delay * 2, 300.0)
        raise GiveUp(f"Steam's Workshop search: still failing, last {last}")


# Checking candidates, with the cache.


def open_cache(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(CACHE_SCHEMA)
    columns = {row["name"] for row in con.execute("PRAGMA table_info(repos)")}
    if "fork_of" not in columns:
        # A cache from before forks were read: its sweeps left every fork out, so each owner is swept again.
        con.execute("ALTER TABLE repos ADD COLUMN fork_of TEXT")
        con.execute("DELETE FROM owners")
    if "license" not in columns:
        # Its rows get a NULL license, which the step asks GitHub for before writing the table.
        con.execute("ALTER TABLE repos ADD COLUMN license TEXT")
    if "tags" not in {row["name"] for row in con.execute("PRAGMA table_info(workshop)")}:
        # Its rows get NULL tags, so each item is asked for again when next wanted.
        con.execute("ALTER TABLE workshop ADD COLUMN tags TEXT")
    con.commit()
    return con


def license_id(info: dict | None) -> str:
    """The SPDX id GitHub gives a repository's license: NOASSERTION for a file it cannot identify, '' for none."""
    return ((info or {}).get("license") or {}).get("spdx_id") or ""


class Matcher:
    """Asks Steam and GitHub what it does not already know, and remembers the answers."""

    def __init__(self, con: sqlite3.Connection, net: Net, max_age_days: int) -> None:
        self.con = con
        self.net = net
        self.cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=max_age_days)
        self.seen: set[str] = set()  # repositories checked or confirmed fresh in this run, lower case
        self.named: set[str] = set()  # packageIds those repositories declare
        self.parents: dict[str, str | None] = {}  # a parent repository's root packageId, by owner/name in lower case

    def fresh(self, stamp: str | None) -> bool:
        return bool(stamp) and parse_time(stamp) >= self.cutoff

    def see(self, row: sqlite3.Row | None) -> None:
        if row and row["full_name"]:
            self.seen.add(row["full_name"].lower())
            self.named.update(package_id for _, package_id in json.loads(row["about"]))

    def workshop_items(self, workshop_ids: list[str]) -> dict[str, dict]:
        """Each Workshop item's title, subscribers and GitHub links, asking Steam for any not fresh."""
        cached = {row["workshop_id"]: row for row in self.con.execute("SELECT * FROM workshop")}
        stale = [
            w
            for w in workshop_ids
            if w not in cached or cached[w]["tags"] is None or not self.fresh(cached[w]["fetched_at"])
        ]
        for start in range(0, len(stale), STEAM_BATCH):
            chunk = stale[start : start + STEAM_BATCH]
            details = {item.get("publishedfileid"): item for item in self.net.steam(chunk)}
            for workshop_id in chunk:
                item = details.get(workshop_id) or {}
                links, owners = github_links(item.get("description"))
                self.con.execute(
                    "INSERT OR REPLACE INTO workshop"
                    " (workshop_id, ok, title, subscriptions, links, owners, fetched_at, tags)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        workshop_id,
                        int(item.get("result") == 1),
                        item.get("title"),
                        item.get("lifetime_subscriptions", item.get("subscriptions")),
                        json.dumps(links),
                        json.dumps(owners),
                        now_iso(),
                        json.dumps([tag.get("tag", "") for tag in item.get("tags") or []]),
                    ),
                )
            self.con.commit()
            say(f"  Steam: {min(start + STEAM_BATCH, len(stale))}/{len(stale)} items")
        rows = {row["workshop_id"]: row for row in self.con.execute("SELECT * FROM workshop")}
        return {
            w: {
                **dict(rows[w]),
                "links": json.loads(rows[w]["links"]),
                "owners": json.loads(rows[w]["owners"]),
                "tags": json.loads(rows[w]["tags"] or "[]"),
            }
            for w in workshop_ids
            if w in rows
        }

    def names(self, dataset: ds.Dataset, newest: dict[str, str]) -> dict[str, str]:
        """Each mod's name, read from the mod lists only for mods with no name from their newest week."""
        known = {row["package_id"]: row for row in self.con.execute("SELECT * FROM names")}
        stale = {p: week for p, week in newest.items() if p not in known or known[p]["week"] < week}
        if stale:
            say(f"  reading the names of {len(stale)} mods from their newest logs")
            for package_id, name in mod_names(dataset, stale).items():
                self.con.execute("INSERT OR REPLACE INTO names VALUES (?, ?, ?)", (package_id, name, stale[package_id]))
            self.con.commit()
            known = {row["package_id"]: row for row in self.con.execute("SELECT * FROM names")}
        return {p: known[p]["name"] for p in newest if p in known}

    def workshop_search(self, package_id: str, name: str) -> list[dict]:
        """Steam's Workshop search hits for a mod's name."""
        row = self.con.execute("SELECT * FROM steam_searches WHERE package_id = ?", (package_id,)).fetchone()
        if row and row["name"] == name and self.fresh(row["searched_at"]):
            return json.loads(row["hits"])
        hits = self.net.workshop_search(name)
        self.con.execute(
            "INSERT OR REPLACE INTO steam_searches VALUES (?, ?, ?, ?)", (package_id, name, json.dumps(hits), now_iso())
        )
        self.con.commit()
        return hits

    def cached_repo(self, key: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM repos WHERE key = ?", (key,)).fetchone()

    def store_repo(self, key: str, info: dict | None, depth: str, about: list, fork_of: str | None) -> sqlite3.Row:
        info = info or {}
        self.con.execute(
            "INSERT OR REPLACE INTO repos (key, full_name, default_branch, fork, archived, stars, pushed_at, depth,"
            " about, checked_at, fork_of, license) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                info.get("full_name"),
                info.get("default_branch"),
                int(bool(info.get("fork"))),
                int(bool(info.get("archived"))),
                info.get("stargazers_count"),
                info.get("pushed_at"),
                depth,
                json.dumps(about),
                now_iso(),
                fork_of,
                license_id(info),
            ),
        )
        self.con.commit()
        return self.cached_repo(key)

    def read_about(self, full_name: str, branch: str, paths: list[str]) -> list[list[str]]:
        found = []
        for path in paths:
            body = self.net.raw(full_name, branch, path)
            package_id = about_package_id(body) if body else None
            if package_id:
                found.append([path, package_id])
        return found

    def parent_package(self, parent: dict) -> str | None:
        key = parent["full_name"].lower()
        if key not in self.parents:
            body = self.net.raw(parent["full_name"], parent.get("default_branch") or "HEAD", ROOT_ABOUT)
            self.parents[key] = about_package_id(body) if body else None
        return self.parents[key]

    def read_root(self, repo: dict, path: str = ROOT_ABOUT) -> tuple[list[list[str]], str | None]:
        """A repository's root About.xml as [[path, packageId]], and a fork's network root.

        A fork's About.xml is left out when it declares its parent's packageId: a
        continuation renames the mod, while a copy for a pull request keeps the name.
        """
        about = self.read_about(repo["full_name"], repo["default_branch"], [path])
        if not repo.get("fork") or not about:
            return about, None
        # An owner's listing leaves out a fork's parent; the repository's own page has it.
        info = repo if "parent" in repo else (self.net.api(f"/repos/{repo['full_name']}") or {})
        parent, source = info.get("parent"), info.get("source") or info.get("parent")
        fork_of = source["full_name"] if source else None
        if parent and self.parent_package(parent) == about[0][1]:
            return [], fork_of
        return about, fork_of

    def check_repo(self, name: str) -> sqlite3.Row | None:
        """Read every About.xml in a repository. None when GitHub has no such repository."""
        key = name.lower()
        row = self.cached_repo(key)
        if not (row and self.fresh(row["checked_at"]) and row["depth"] == "tree"):
            info = self.net.api(f"/repos/{name}")
            about = []
            if info and info.get("default_branch"):
                branch = info["default_branch"]
                tree = self.net.api(
                    f"/repos/{info['full_name']}/git/trees/{urllib.parse.quote(branch, safe='')}?recursive=1"
                )
                paths = [
                    entry["path"]
                    for entry in (tree or {}).get("tree", [])
                    if entry.get("type") == "blob" and entry["path"].lower().endswith("about/about.xml")
                ]
                about = self.read_about(info["full_name"], branch, sorted(paths)[:MAX_ABOUT_FILES])
            source = (info or {}).get("source") or (info or {}).get("parent")
            fork_of = source["full_name"] if (info or {}).get("fork") and source else None
            row = self.store_repo(key, info, "tree", about, fork_of)
        if not row["full_name"]:
            return None
        self.see(row)
        return row

    def sweep(self, owner: str) -> int:
        """Check the root About.xml of every repository an owner has, forks by the rule in read_root.

        Returns how many repositories were read this time.
        """
        known = self.con.execute("SELECT swept_at FROM owners WHERE owner = ?", (owner.lower(),)).fetchone()
        if known and self.fresh(known["swept_at"]):
            # GitHub owner names hold only letters, digits and hyphens, so nothing in one is a LIKE wildcard.
            for row in self.con.execute("SELECT * FROM repos WHERE full_name LIKE ?", (f"{owner}/%",)):
                self.see(row)
            return 0
        listed: list[dict] = []
        for page in range(1, MAX_OWNER_PAGES + 1):
            body = self.net.api(f"/users/{owner}/repos?per_page=100&type=owner&page={page}")
            listed += body or []
            if not body or len(body) < 100:
                break
        own = [repo for repo in listed if repo.get("default_branch")]
        todo = []
        for repo in own:
            row = self.cached_repo(repo["full_name"].lower())
            # A repository already read in full, or read at its root since it was last pushed, stays as it is.
            if row and self.fresh(row["checked_at"]) and (row["pushed_at"] or "") >= (repo.get("pushed_at") or ""):
                self.see(row)
                continue
            todo.append(repo)
        with cf.ThreadPoolExecutor(max_workers=RAW_WORKERS) as pool:
            results = pool.map(self.read_root, todo)
            for repo, (about, fork_of) in zip(todo, results, strict=True):
                self.see(self.store_repo(repo["full_name"].lower(), repo, "root", about, fork_of))
        self.con.execute("INSERT OR REPLACE INTO owners VALUES (?, ?, ?)", (owner.lower(), len(own), now_iso()))
        self.con.commit()
        return len(todo)

    def search(self, package_id: str, title: str) -> list[str]:
        """Repository search hits for a mod's Steam title."""
        row = self.con.execute("SELECT * FROM searches WHERE package_id = ?", (package_id,)).fetchone()
        if row and self.fresh(row["searched_at"]):
            return json.loads(row["hits"])
        hits = self.net.search(title)
        self.con.execute("INSERT OR REPLACE INTO searches VALUES (?, ?, ?)", (package_id, json.dumps(hits), now_iso()))
        self.con.commit()
        return hits

    def code_search(self, package_id: str) -> list[dict]:
        """Code search hits that are a root About.xml declaring this packageId as its own.

        A hit in a subfolder is a copy in a modpack, a fixture or a download dump
        more often than a mod's own source, and is not read. A root hit whose
        About.xml only lists the mod as a dependency is read and dropped.
        """
        row = self.con.execute("SELECT * FROM code_searches WHERE package_id = ?", (package_id,)).fetchone()
        if row and self.fresh(row["searched_at"]):
            return json.loads(row["hits"])
        hits = self.net.code_search(code_query(package_id))
        roots = [hit for hit in hits if hit["path"].lower() == ROOT_ABOUT.lower()][:CODE_ROOT_HITS]
        own = []
        for hit in roots:
            body = self.net.raw(hit["repo"], hit["ref"], hit["path"])
            if body and about_package_id(body) == package_id:
                own.append(hit)
        self.con.execute(
            "INSERT OR REPLACE INTO code_searches VALUES (?, ?, ?)", (package_id, json.dumps(own), now_iso())
        )
        self.con.commit()
        return own

    def check_code_hit(self, package_id: str, hit: dict) -> sqlite3.Row | None:
        """The hit's repository, when its root About.xml on the default branch still declares this packageId."""
        key = hit["repo"].lower()
        row = self.cached_repo(key)
        if not (row and self.fresh(row["checked_at"])):
            info = self.net.api(f"/repos/{hit['repo']}")
            if not info or not info.get("default_branch"):
                return None
            about, fork_of = self.read_root(info, hit["path"])
            row = self.store_repo(key, info, "root", about, fork_of)
        if not row["full_name"] or package_id not in {p for _, p in json.loads(row["about"])}:
            return None
        self.see(row)
        return row

    def fill_licenses(self, naming: dict[str, list[dict]], package_ids: list[str]) -> None:
        """Ask GitHub for the license of each repository naming these mods that was cached before licenses were kept."""
        missing = {
            repo["key"]: repo["full_name"]
            for package_id in package_ids
            for repo in naming.get(package_id, [])
            if repo["license"] is None
        }
        if missing:
            say(f"  reading the license of {len(missing)} repositories cached before licenses were kept")
        found = {}
        for key, full_name in missing.items():
            info = self.net.api(f"/repos/{full_name}")
            if info is None:
                continue  # gone since it was cached; the table shows no license and the next run asks again
            found[key] = license_id(info)
            self.con.execute("UPDATE repos SET license = ? WHERE key = ?", (found[key], key))
            self.con.commit()
        for candidates in naming.values():
            for repo in candidates:
                if repo["key"] in found:
                    repo["license"] = found[repo["key"]]

    def naming(self) -> dict[str, list[dict]]:
        """packageId to the repositories seen in this run whose About.xml names it."""
        found: dict[str, list[dict]] = {}
        for row in self.con.execute("SELECT * FROM repos WHERE full_name IS NOT NULL"):
            if row["full_name"].lower() not in self.seen:
                continue
            for path, package_id in json.loads(row["about"]):
                found.setdefault(package_id, []).append({**dict(row), "about_path": path})
        return found


# The step.


def owner_of(full_name: str) -> str:
    return full_name.split("/", 1)[0]


def build_rows(
    mods: list[tuple[str, int]],
    naming: dict[str, list[dict]],
    chosen: dict[str, dict],
    linked: dict[str, set[str]],
    searched: dict[str, set[str]],
    coded: dict[str, set[str]] | None = None,
) -> list[dict]:
    """The table's rows: every repository naming each mod, one of them marked primary."""
    coded = coded or {}
    rows = []
    for package_id, _ in mods:
        item = chosen.get(package_id)
        candidates = {}
        for repo in naming.get(package_id, []):
            key = repo["full_name"].lower()
            if key in candidates:
                continue
            if key in linked.get(package_id, set()):
                found_by = "steam_link"
            elif key in searched.get(package_id, set()):
                found_by = "name_search"
            elif key in coded.get(package_id, set()):
                found_by = "code_search"
            else:
                found_by = "owner_sweep"
            candidates[key] = {
                "package_id": package_id,
                "repo": repo["full_name"],
                "is_primary": False,
                "found_by": found_by,
                "workshop_id": int(item["workshop_id"]) if item else None,
                "about_path": repo["about_path"],
                "fork": bool(repo["fork"]),
                "fork_of": repo.get("fork_of"),
                "archived": bool(repo["archived"]),
                "license": repo["license"] or None,
                "stars": repo["stars"],
                "pushed_at": repo["pushed_at"],
                "checked_at": repo["checked_at"],
            }
        if candidates:
            ranked = sorted(candidates.values(), key=primary_key, reverse=True)
            ranked[0]["is_primary"] = True
            rows.extend(ranked)
    for row in rows:
        row["pushed_at"] = parse_time(row["pushed_at"]) if row["pushed_at"] else None
        row["checked_at"] = parse_time(row["checked_at"])
    return rows


def write_table(rows: list[dict], path: Path) -> None:
    """Write the table, replacing the old file only once the new one is whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMA), temp, compression="zstd")
    os.replace(temp, path)


def match(
    data: Path,
    net: Net,
    dataset: ds.Dataset,
    top: int = 0,
    min_logs: int = 5,
    search: int = 0,
    max_age_days: int = 30,
    code_search: int = 0,
) -> tuple[list[dict], dict]:
    """Find and check repositories for the archive's mods. Returns the rows and a summary.

    `code_search` is how many unmatched mods to search for by packageId; -1 searches them all.
    """
    folder = data / REPOS
    say("counting the mods in the archive's logs")
    newest: dict[str, str] = {}
    mods = most_used(mod_counts(dataset, newest), min_logs, top)
    say(f"  {len(mods)} mods in at least {min_logs} logs")
    matcher = Matcher(open_cache(folder / "repos.sqlite"), net, max_age_days)

    # 1. Steam links, from a Workshop search for each mod's name.
    names = matcher.names(dataset, {package_id: newest[package_id] for package_id, _ in mods})
    say(f"  searching Steam's Workshop for {len(names)} mods by name")
    ids_for: dict[str, dict[str, bool]] = {}
    for number, (package_id, _) in enumerate(mods, 1):
        if package_id in names:
            ids_for[package_id] = titled(names[package_id], matcher.workshop_search(package_id, names[package_id]))
        if number % 100 == 0 or number == len(mods):
            say(f"  Steam: {number}/{len(mods)} mods, {sum(map(bool, ids_for.values()))} with a page of that title")
    ids_for = leave_claimed(ids_for)
    items = matcher.workshop_items(sorted({w for package_id, _ in mods for w in ids_for.get(package_id, {})}))
    chosen = {}
    for package_id, _ in mods:
        found = ids_for.get(package_id, {})
        item = choose_item([items[w] for w in found if w in items], {w for w, exact in found.items() if exact})
        if item:
            chosen[package_id] = item
    say(f"  {len(chosen)} mods have a Workshop page; checking the repositories they link")
    linked: dict[str, set[str]] = {}
    owners: dict[str, str] = {}
    for package_id, _ in mods:
        item = chosen.get(package_id)
        if not item:
            continue
        for name in item["links"][:MAX_LINKS_PER_MOD]:
            row = matcher.check_repo(name)
            if row:
                linked.setdefault(package_id, set()).add(row["full_name"].lower())
                if json.loads(row["about"]):
                    owners.setdefault(owner_of(row["full_name"]).lower(), owner_of(row["full_name"]))
        for owner in item["owners"]:
            owners.setdefault(owner.lower(), owner)

    # 2. Owner sweep.
    def sweep_all(names: list[str]) -> None:
        for number, owner in enumerate(names, 1):
            read = matcher.sweep(owner)
            if read:
                say(f"  swept {owner}: {read} repositories read ({number}/{len(names)})")

    say(f"  sweeping {len(owners)} owners")
    sweep_all(sorted(owners.values(), key=str.lower))

    # 3. Name search for the most-used mods still unmatched.
    searched: dict[str, set[str]] = {}
    if search:
        naming = matcher.naming()
        unmatched = [p for p, _ in mods if p not in naming and chosen.get(p, {}).get("title")][:search]
        say(f"  searching GitHub for {len(unmatched)} unmatched mods by title")
        new_owners: dict[str, str] = {}
        for package_id in unmatched:
            for name in matcher.search(package_id, chosen[package_id]["title"]):
                row = matcher.check_repo(name)
                if row and any(p == package_id for _, p in json.loads(row["about"])):
                    searched.setdefault(package_id, set()).add(row["full_name"].lower())
                    owner = owner_of(row["full_name"])
                    if owner.lower() not in owners:
                        new_owners.setdefault(owner.lower(), owner)
        sweep_all(sorted(new_owners.values(), key=str.lower))

    # 4. Code search for the most-used mods still unmatched. Each hit's owner is swept before the next search, so
    # the rest of that author's mods need no search of their own.
    coded: dict[str, set[str]] = {}
    if code_search:
        unmatched = [p for p, _ in mods if p not in matcher.named and SEARCHABLE.fullmatch(p)]
        if code_search > 0:
            unmatched = unmatched[:code_search]
        say(f"  searching GitHub's code for {len(unmatched)} unmatched mods by packageId")
        for number, package_id in enumerate(unmatched, 1):
            if package_id in matcher.named:
                continue  # a sweep since the list was made found it
            for hit in matcher.code_search(package_id):
                row = matcher.check_code_hit(package_id, hit)
                if row:
                    coded.setdefault(package_id, set()).add(row["full_name"].lower())
                    matcher.sweep(owner_of(row["full_name"]))
            if number % 100 == 0 or number == len(unmatched):
                say(f"  code search: {number}/{len(unmatched)} mods, {len(coded)} found, {net.code_searches} searches")

    naming = matcher.naming()
    matcher.fill_licenses(naming, [package_id for package_id, _ in mods])
    rows = build_rows(mods, naming, chosen, linked, searched, coded)
    primary = [row for row in rows if row["is_primary"]]
    summary = {
        "mods": len(mods),
        "matched": len(primary),
        **Counter(row["found_by"] for row in primary),
        "rows": len(rows),
        "api_calls": net.api_calls,
        "code_searches": net.code_searches,
        "steam_searches": net.steam_searches,
    }
    return rows, summary


def build(
    data: Path,
    modlists: Path | None = None,
    top: int = 0,
    min_logs: int = 5,
    search: int = 0,
    max_age_days: int = 30,
    rps: float = 4.0,
    push: bool = False,
    net: Net | None = None,
    code_search: int = 0,
) -> int:
    """Build the mod_repos table in the data folder, and upload it with `push`.

    Returns 0 when it ran to the end, 1 when stopped by an error or an
    interruption, and 2 when the raw file host kept refusing requests. The
    cache keeps what was learned, so running it again resumes.
    """
    net = net or Net(listing.github_token(), rps)
    if not net.token:
        say("no GitHub token found: unauthenticated calls are limited to 60 an hour")
    try:
        rows, summary = match(data, net, modlists_dataset(modlists), top, min_logs, search, max_age_days, code_search)
    except Refused:
        print(f"RESULT repos stopped_refused api_calls={net.api_calls}")
        return 2
    except GiveUp as exc:
        say(f"stopped: {exc}")
        print(f"RESULT repos failed api_calls={net.api_calls}")
        return 1
    except KeyboardInterrupt:
        print(f"RESULT repos interrupted api_calls={net.api_calls}")
        return 1
    path = data / MOD_REPOS_KEY
    write_table(rows, path)
    if push:
        env = load_env()
        bucket.upload_checked(bucket.r2_client(env), env["R2_BUCKET"], path, MOD_REPOS_KEY)
        say(f"  uploaded {MOD_REPOS_KEY}")
    print("RESULT repos ok " + " ".join(f"{key}={value}" for key, value in summary.items()))
    return 0
