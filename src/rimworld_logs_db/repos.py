"""repos: match the mods in the archive to their source repositories on GitHub.

The result is the mod_repos table: one row for each mod and repository whose
About.xml names that mod's packageId. That check is the only thing that puts a
row in the table. Everything else here only proposes repositories for it:

1. Steam links. RimSort's public Workshop database maps packageIds to Workshop
   ids, and Steam's GetPublishedFileDetails returns each item's description,
   100 items a call with no key. A link to github.com in a mod's own
   description is its author's pointer to the source. Each linked repository
   is checked in full: every About/About.xml in its tree.
2. Owner sweep. The owner of every repository found that way, and every
   GitHub profile a description links, has their own repositories listed, and
   each one that is not a fork is checked at its root About/About.xml. One link
   on one mod's page maps the rest of that author's mods: the Vanilla Expanded
   framework's link reaches the whole Vanilla-Expanded organization.
3. Name search, off unless asked for (`--search N`). GitHub's repository search
   runs the Steam title of the N most-used mods still unmatched, and its top
   five hits are checked in full. Owners it finds are swept too.

A pilot on the 300 most-used 1.7 mods (2026-12-02) found 77 through Steam
links, and the owner sweep raised that to 205. Name search found 17 of the 40
most-used and added little the sweep had not: its hits are mostly
translations, compatibility patches and unrelated projects of the same name,
and it allows 30 searches a minute. Searching code for the packageId was left
out. It finds the repositories that list a mod as a dependency, modpacks
mostly, far more often than the mod itself, at 10 searches a minute.

A row says that an About.xml in that repository names that packageId. It does
not say who wrote the mod: a copy of a mod committed without GitHub's fork
button counts too. Where several repositories name one packageId,
`is_primary` marks one: the repository the mod's Workshop page links, then one
that is not a fork, then one that is not archived, then the most recently
pushed.

Answers from Steam and GitHub are kept in repos.sqlite, apart from the index,
and reused for `--max-age` days, so a run that stops can be started again and a
weekly run costs little. API calls use the same token as `index`, and wait out
the hourly allowance when it runs low. About.xml files come from GitHub's raw
file host, which is not counted against that allowance, at a capped rate with
the same pause-and-stop rule as `fetch`.
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import http.client
import json
import os
import re
import shutil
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
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from . import bucket, download, listing
from .common import GiveUp, NotFound, now_iso, parse_time, say
from .layout import LOGS, MOD_REPOS_KEY, REPOS
from .settings import R2_KEYS, USER_AGENT, load_env, require

STEAMDB_URL = "https://raw.githubusercontent.com/RimSort/Steam-Workshop-Database/main/steamDB.json"
STEAM_DETAILS = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
RAW_FILES = "raw.githubusercontent.com"
STEAMDB_MAX_AGE = dt.timedelta(days=7)
STEAM_BATCH = 100
STEAM_PAUSE = 1.0
MAX_LINKS_PER_MOD = 6
MAX_ABOUT_FILES = 30
MAX_ABOUT_BYTES = 1 << 20
# An owner's first 1,000 repositories. A description that credits a large organization would otherwise
# cost a raw request for every repository it has.
MAX_OWNER_PAGES = 10
SEARCH_HITS = 5
# Enough requests in flight that the --rps cap, not the host's latency, sets the pace: four managed
# 2.6 a second against a cap of 4 (2026-12-02).
RAW_WORKERS = 8
IO_THREADS = 64
FILES_IN_FLIGHT = 32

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
        ("archived", pa.bool_()),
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
    fetched_at    TEXT NOT NULL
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
    about          TEXT NOT NULL,        -- JSON list of [path, packageId]
    checked_at     TEXT NOT NULL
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


def workshop_index(steamdb: dict) -> dict[str, list[str]]:
    """packageId, in lower case, to the Workshop ids RimSort lists for it."""
    index: dict[str, list[str]] = {}
    for workshop_id, entry in steamdb.get("database", {}).items():
        package_id = (entry.get("packageId") or entry.get("packageid") or "").strip().lower()
        if package_id and workshop_id.isdigit():
            index.setdefault(package_id, []).append(workshop_id)
    return index


def choose_item(items: list[dict]) -> dict | None:
    """Of the Workshop items listing one packageId, the one Steam returned with the most subscribers.

    Re-uploads and translations sometimes keep the original's packageId.
    """
    found = [item for item in items if item["ok"]]
    return max(found, key=lambda item: (item["subscriptions"] or 0, item["workshop_id"]), default=None)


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


# Reading the mod lists.


def logs_dataset(local: Path | None) -> ds.Dataset:
    """The logs files: a local folder laid out like the bucket's logs/, or the bucket itself."""
    if local is not None:
        return ds.dataset(local, format="parquet", partitioning="hive")
    env = load_env()
    require(env, R2_KEYS)
    endpoint = urllib.parse.urlsplit(env["R2_ENDPOINT"])
    filesystem = pafs.S3FileSystem(
        access_key=env["R2_ACCESS_KEY_ID"],
        secret_key=env["R2_SECRET_ACCESS_KEY"],
        endpoint_override=endpoint.netloc,
        scheme=endpoint.scheme or "https",
        region="auto",
    )
    return ds.dataset(f"{env['R2_BUCKET']}/{LOGS}", filesystem=filesystem, format="parquet", partitioning="hive")


def mod_counts(dataset: ds.Dataset) -> Counter:
    """How many logs load each packageId, in lower case. Reads the mods column only, never the text.

    A row group holds 64 logs, so the mods column lies in about 4,000 pieces of
    about 64 KB, and each piece is a ranged request of its own. pyarrow's
    default of 8 IO threads holds that to about 40 requests a second against
    R2, 2.5 MB/s where one whole-file request gets 20 MB/s. With 64 threads and
    32 files in flight the whole archive's column, 257 MB in 107 files, reads in
    about 30 seconds instead of 3 minutes (2026-12-02).
    """
    pa.set_io_thread_count(max(pa.io_thread_count(), IO_THREADS))
    counts: Counter = Counter()
    for batch in dataset.to_batches(columns=["mods"], fragment_readahead=FILES_IN_FLIGHT):
        flat = pc.utf8_lower(pc.list_flatten(batch.column("mods")))
        for entry in pc.value_counts(flat).to_pylist():
            if entry["values"]:
                counts[entry["values"]] += entry["counts"]
    return counts


# The network.


class Net:
    """Every call to Steam and GitHub this step makes. The tests replace it with a fake."""

    def __init__(self, token: str | None, rps: float) -> None:
        self.token = token
        self.throttle = download.Throttle(rps)
        self.stop = threading.Event()
        self.api_calls = 0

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

    def download(self, url: str, dest: Path) -> None:
        """Save a URL to a file, replacing it only once the download is whole."""
        part = dest.with_name(dest.name + ".part")
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=300) as response, part.open("wb") as out:
            shutil.copyfileobj(response, out)
        os.replace(part, dest)


def load_steamdb(folder: Path, net: Net) -> dict:
    """RimSort's Workshop database, downloaded again when the copy is a week old."""
    path = folder / "steamDB.json"
    age = time.time() - path.stat().st_mtime if path.exists() else None
    if age is None or age > STEAMDB_MAX_AGE.total_seconds():
        say("downloading RimSort's Workshop database")
        net.download(STEAMDB_URL, path)
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


# Checking candidates, with the cache.


def open_cache(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(CACHE_SCHEMA)
    return con


class Matcher:
    """Asks Steam and GitHub what it does not already know, and remembers the answers."""

    def __init__(self, con: sqlite3.Connection, net: Net, max_age_days: int) -> None:
        self.con = con
        self.net = net
        self.cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(days=max_age_days)
        self.seen: set[str] = set()  # repositories checked or confirmed fresh in this run, lower case

    def fresh(self, stamp: str | None) -> bool:
        return bool(stamp) and parse_time(stamp) >= self.cutoff

    def workshop_items(self, workshop_ids: list[str]) -> dict[str, dict]:
        """Each Workshop item's title, subscribers and GitHub links, asking Steam for any not fresh."""
        cached = {row["workshop_id"]: row for row in self.con.execute("SELECT * FROM workshop")}
        stale = [w for w in workshop_ids if w not in cached or not self.fresh(cached[w]["fetched_at"])]
        for start in range(0, len(stale), STEAM_BATCH):
            chunk = stale[start : start + STEAM_BATCH]
            details = {item.get("publishedfileid"): item for item in self.net.steam(chunk)}
            for workshop_id in chunk:
                item = details.get(workshop_id) or {}
                links, owners = github_links(item.get("description"))
                self.con.execute(
                    "INSERT OR REPLACE INTO workshop VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        workshop_id,
                        int(item.get("result") == 1),
                        item.get("title"),
                        item.get("lifetime_subscriptions", item.get("subscriptions")),
                        json.dumps(links),
                        json.dumps(owners),
                        now_iso(),
                    ),
                )
            self.con.commit()
            say(f"  Steam: {min(start + STEAM_BATCH, len(stale))}/{len(stale)} items")
        rows = {row["workshop_id"]: row for row in self.con.execute("SELECT * FROM workshop")}
        return {
            w: {**dict(rows[w]), "links": json.loads(rows[w]["links"]), "owners": json.loads(rows[w]["owners"])}
            for w in workshop_ids
            if w in rows
        }

    def cached_repo(self, key: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM repos WHERE key = ?", (key,)).fetchone()

    def store_repo(self, key: str, info: dict | None, depth: str, about: list) -> sqlite3.Row:
        info = info or {}
        self.con.execute(
            "INSERT OR REPLACE INTO repos VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            row = self.store_repo(key, info, "tree", about)
        if not row["full_name"]:
            return None
        self.seen.add(row["full_name"].lower())
        return row

    def sweep(self, owner: str) -> int:
        """Check the root About.xml of every repository an owner has that is not a fork.

        Returns how many repositories were read this time.
        """
        known = self.con.execute("SELECT swept_at FROM owners WHERE owner = ?", (owner.lower(),)).fetchone()
        if known and self.fresh(known["swept_at"]):
            # GitHub owner names hold only letters, digits and hyphens, so nothing in one is a LIKE wildcard.
            names = self.con.execute("SELECT full_name FROM repos WHERE full_name LIKE ?", (f"{owner}/%",))
            self.seen.update(name.lower() for (name,) in names)
            return 0
        listed: list[dict] = []
        for page in range(1, MAX_OWNER_PAGES + 1):
            body = self.net.api(f"/users/{owner}/repos?per_page=100&type=owner&page={page}")
            listed += body or []
            if not body or len(body) < 100:
                break
        own = [repo for repo in listed if not repo.get("fork") and repo.get("default_branch")]
        todo = []
        for repo in own:
            key = repo["full_name"].lower()
            row = self.cached_repo(key)
            self.seen.add(key)
            # A repository already read in full, or read at its root since it was last pushed, stays as it is.
            if row and self.fresh(row["checked_at"]) and (row["pushed_at"] or "") >= (repo.get("pushed_at") or ""):
                continue
            todo.append(repo)
        with cf.ThreadPoolExecutor(max_workers=RAW_WORKERS) as pool:
            results = pool.map(
                lambda repo: self.read_about(repo["full_name"], repo["default_branch"], ["About/About.xml"]), todo
            )
            for repo, about in zip(todo, results, strict=True):
                self.store_repo(repo["full_name"].lower(), repo, "root", about)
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
) -> list[dict]:
    """The table's rows: every repository naming each mod, one of them marked primary."""
    rows = []
    for package_id, _ in mods:
        item = chosen.get(package_id)
        candidates = {}
        for repo in naming.get(package_id, []):
            key = repo["full_name"].lower()
            if key in candidates:
                continue
            found_by = (
                "steam_link"
                if key in linked.get(package_id, set())
                else "name_search"
                if key in searched.get(package_id, set())
                else "owner_sweep"
            )
            candidates[key] = {
                "package_id": package_id,
                "repo": repo["full_name"],
                "is_primary": False,
                "found_by": found_by,
                "workshop_id": int(item["workshop_id"]) if item else None,
                "about_path": repo["about_path"],
                "fork": bool(repo["fork"]),
                "archived": bool(repo["archived"]),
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
) -> tuple[list[dict], dict]:
    """Find and check repositories for the archive's mods. Returns the rows and a summary."""
    folder = data / REPOS
    say("counting the mods in the archive's logs")
    mods = most_used(mod_counts(dataset), min_logs, top)
    say(f"  {len(mods)} mods in at least {min_logs} logs")
    matcher = Matcher(open_cache(folder / "repos.sqlite"), net, max_age_days)

    # 1. Steam links.
    ids_for = workshop_index(load_steamdb(folder, net))
    items = matcher.workshop_items(sorted({w for package_id, _ in mods for w in ids_for.get(package_id, [])}))
    chosen = {}
    for package_id, _ in mods:
        item = choose_item([items[w] for w in ids_for.get(package_id, []) if w in items])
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

    rows = build_rows(mods, matcher.naming(), chosen, linked, searched)
    primary = [row for row in rows if row["is_primary"]]
    summary = {
        "mods": len(mods),
        "matched": len(primary),
        **Counter(row["found_by"] for row in primary),
        "rows": len(rows),
        "api_calls": net.api_calls,
    }
    return rows, summary


def build(
    data: Path,
    logs: Path | None = None,
    top: int = 0,
    min_logs: int = 5,
    search: int = 0,
    max_age_days: int = 30,
    rps: float = 4.0,
    push: bool = False,
    net: Net | None = None,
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
        rows, summary = match(data, net, logs_dataset(logs), top, min_logs, search, max_age_days)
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
