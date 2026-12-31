"""Supabase: its REST interface, and the list of removed logs kept there.

`removed_logs` is the list of logs taken out on request, and this is its home.
The local index can be lost and rebuilt from nothing, and a rebuilt index must
still refuse those logs, so the list is merged both ways before anything is
listed: removals made elsewhere are learned, and removals made here are sent.

Tables are reached through Supabase's REST interface with the project's
secret key, which has to travel on the `apikey` header. Every request names its
schema on the Accept-Profile and Content-Profile headers, `public` unless the
caller says otherwise: a request without them is answered from the first of the
project's exposed schemas, and that is not `public` once other schemas are
exposed beside it.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from pathlib import Path

from .common import ConfigError, UploadError
from .layout import staged_path
from .settings import SUPABASE_KEYS, USER_AGENT, require

UPSERT = "resolution=merge-duplicates,return=minimal"
BATCH = 500
PAGE = 1000
SCHEMA = "public"
# The file that makes each schema's tables this project writes.
SCHEMA_FILES = {"public": "sql/supabase-schema.sql", "mods": "sql/mods-from-logs.sql"}


def postgrest_message(detail: str) -> str:
    """The message of a PostgREST error body, or the body itself when it is not one."""
    try:
        parsed = json.loads(detail)
    except ValueError:
        return detail
    return parsed.get("message", detail) if isinstance(parsed, dict) else detail


def body_of(response) -> bytes:
    """A response's body as it was before the server packed it."""
    body = response.read()
    if (response.headers or {}).get("Content-Encoding") != "gzip":
        return body
    try:
        return gzip.decompress(body)
    except (OSError, EOFError, zlib.error) as exc:
        raise UploadError("Supabase's answer could not be unpacked: it was cut short, or is not gzip") from exc


def request(
    env: dict[str, str], method: str, path: str, body=None, prefer: str | None = None, schema: str = SCHEMA
) -> bytes:
    """One REST call in one schema. Returns the response body."""
    require(env, SUPABASE_KEYS)
    headers = {
        "apikey": env["SUPABASE_SECRET_KEY"],
        "User-Agent": USER_AGENT,
        # What leaves Supabase is metered, and its JSON packs to a quarter or less.
        "Accept-Encoding": "gzip",
        "Accept-Profile": schema,
        "Content-Profile": schema,
    }
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if prefer:
        headers["Prefer"] = prefer
    call = urllib.request.Request(env["SUPABASE_URL"].rstrip("/") + path, data=payload, headers=headers, method=method)
    try:
        with urllib.request.urlopen(call, timeout=60) as response:
            return body_of(response)
    except urllib.error.HTTPError as exc:
        try:
            detail = body_of(exc)[:300].decode("utf-8", "replace")
        except UploadError:  # the status is what tells whether to try again
            detail = ""
        if exc.code == 404 and "PGRST205" in detail:
            raise ConfigError(
                f"a Supabase table is missing ({postgrest_message(detail)}):"
                f" apply {SCHEMA_FILES.get(schema, 'its schema file')} in the project's SQL editor"
            ) from exc
        raise UploadError(f"Supabase answered HTTP {exc.code}: {detail}") from exc


def read_items(send: Callable[..., bytes], table: str, columns: str, **filters: str) -> list[dict]:
    """These columns, workshop_id among them, of every row the filters keep in a table with one row
    per workshop_id, a page at a time. Each page starts after the last id read: with an offset the
    server reads every earlier row again, and the last pages of a large table run into its limit on
    a statement's time."""
    out: list[dict] = []
    query = {"select": columns, **filters, "order": "workshop_id", "limit": PAGE}
    while True:
        page = json.loads(send("GET", f"/rest/v1/{table}?{urllib.parse.urlencode(query)}") or b"[]")
        out.extend(page)
        if len(page) < PAGE:
            return out
        query["workshop_id"] = f"gt.{page[-1]['workshop_id']}"


def database_mb(env: dict[str, str]) -> float:
    """The size of the project's whole database in MB, from Supabase's own metrics."""
    require(env, SUPABASE_KEYS)
    login = base64.b64encode(f"service_role:{env['SUPABASE_SECRET_KEY']}".encode()).decode()
    call = urllib.request.Request(
        env["SUPABASE_URL"].rstrip("/") + "/customer/v1/privileged/metrics",
        headers={"Authorization": f"Basic {login}", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(call, timeout=60) as response:
            metrics = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise UploadError(f"Supabase's metrics answered HTTP {exc.code}") from exc
    sizes = re.findall(r"^pg_database_size_mb(?:\{[^}]*\})?\s+([0-9.eE+]+)", metrics, re.MULTILINE)
    if not sizes:
        raise UploadError("Supabase's metrics do not say how big the database is")
    return max(map(float, sizes))


def remote_removed(env: dict[str, str]) -> dict[str, dict]:
    """The whole `removed_logs` table, by gist id."""
    listed, offset = {}, 0
    while True:
        page = json.loads(
            request(
                env, "GET", f"/rest/v1/removed_logs?select=id,sha256,removed_at&order=id&limit={PAGE}&offset={offset}"
            )
        )
        listed.update({row["id"]: row for row in page})
        if len(page) < PAGE:
            return listed
        offset += PAGE


def sync_removed(con: sqlite3.Connection, env: dict[str, str], data: Path) -> tuple[int, int]:
    """Merge the removed list with its copy in Supabase, both ways.

    Returns how many removals this index learned and how many it sent up. A
    log learned this way is marked removed here and its staged copy deleted;
    whoever removed it has already rewritten the files in the bucket.
    """
    remote = remote_removed(env)
    local = {row[0]: row for row in con.execute("SELECT id, removed_at, sha256 FROM removed")}
    learned = [row for gist_id, row in remote.items() if gist_id not in local]
    for row in learned:
        staged = con.execute("SELECT week FROM gists WHERE id = ? AND state = 'fetched'", (row["id"],)).fetchone()
        if staged:
            staged_path(data / "staging", staged[0], row["id"]).unlink(missing_ok=True)
        con.execute(
            "INSERT OR IGNORE INTO removed (id, removed_at, sha256) VALUES (?, ?, ?)",
            (row["id"], row["removed_at"], row.get("sha256")),
        )
        con.execute("UPDATE gists SET state = 'removed' WHERE id = ? AND state != 'removed'", (row["id"],))
    con.commit()
    unsent = [
        {"id": gist_id, "removed_at": row[1], "sha256": row[2]}
        for gist_id, row in local.items()
        if gist_id not in remote
    ]
    for start in range(0, len(unsent), BATCH):
        request(env, "POST", "/rest/v1/removed_logs?on_conflict=id", unsent[start : start + BATCH], UPSERT)
    return len(learned), len(unsent)
