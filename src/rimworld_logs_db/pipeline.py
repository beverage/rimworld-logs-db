"""run: the whole pipeline, one week at a time, newest first. Also status.

For each week: download its logs, pack them, upload the part. At most one week
of logs is on disk at a time, and a run stopped at any point picks up where it
left off, because every step reads its work from the index. The bucket's log
index is brought up to date at the end, and before each backup on the way.

The newest week with work left is looked up afresh each time round, so weeks
that a listing adds while a run is under way are picked up. The week still in
progress is left alone: uploads are still arriving for it.
"""

from __future__ import annotations

from pathlib import Path

from . import bucket, download, log_index, packing, supabase
from .common import now_iso, say, week_of
from .index_db import open_db
from .settings import load_env


def next_week(con, oldest: str | None = None) -> tuple[str, int] | None:
    """The newest finished week with logs still to download or pack, and how many are waiting.

    `oldest` is an ISO week such as 2026-W21; weeks before it are left alone.
    """
    return con.execute(
        "SELECT week, SUM(state = 'pending') FROM gists WHERE state IN ('pending', 'fetched') AND week != ?"
        " AND week >= ? GROUP BY week ORDER BY week DESC LIMIT 1",
        (week_of(now_iso()), oldest or ""),
    ).fetchone()


def run(
    data: Path,
    weeks: int = 0,
    workers: int = 4,
    rps: float = 6.0,
    max_mb: int = 64,
    level: int = 9,
    no_supabase: bool = False,
    backup_every: int = 8,
    since: str | None = None,
) -> int:
    """Process weeks until none is left, or until `weeks` of them are done.

    `since` is a date as YYYY-MM-DD: weeks before the one containing it are
    left alone, however often the run is restarted.

    Returns 0 when it ran to the end, and otherwise the code of the step that
    stopped it: 2 means the raw host kept refusing downloads, 3 that no
    download worked.
    """
    oldest = week_of(f"{since}T00:00:00Z") if since else None
    env = load_env()
    client = bucket.r2_client(env)
    bucket_name = env["R2_BUCKET"]
    client.head_bucket(Bucket=bucket_name)
    if not no_supabase:
        supabase.request(env, "GET", "/rest/v1/removed_logs?select=id&limit=1")
    con = open_db(data)
    # Before anything is written anywhere: an index that is behind the bucket must not run.
    bucket.ensure_current(con, client, bucket_name)
    if not no_supabase:
        supabase.sync_removed(con, env, data)
    # A part packed and not yet uploaded: by an earlier run that stopped, or by `pack` on its own.
    pushed = bucket.push_parts(con, data, client, bucket_name, keep_local=False)[0]

    # Once, before the first week is chosen: a log that fails in this run waits for the next one.
    download.requeue_errors(con, oldest=oldest)
    finished = indexed = 0
    while not weeks or finished < weeks:
        newest = next_week(con, oldest)
        if newest is None:
            break
        week, waiting = newest
        say(f"week {week}: {waiting} logs to fetch")
        code = download.fetch(data, week=week, workers=workers, rps=rps, max_mb=max_mb)
        if code == 0:
            code = packing.pack(data, week=week, level=level)
        if code != 0:
            indexed = log_index.update(con, data, client, bucket_name) or indexed
            print(f"RESULT run stopped week={week} weeks_done={finished} parts={pushed} log_index={indexed}")
            return code
        pushed += bucket.push_parts(con, data, client, bucket_name, keep_local=False)[0]
        finished += 1
        if finished % backup_every == 0:
            indexed = log_index.update(con, data, client, bucket_name) or indexed
            bucket.backup_state(con, data, client, bucket_name)
    # Before the backup, which then records what the log index holds.
    indexed = log_index.update(con, data, client, bucket_name) or indexed
    bucket.backup_state(con, data, client, bucket_name)
    print(f"RESULT run ok weeks_done={finished} parts={pushed} log_index={indexed}")
    return 0


def tree_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.exists() else 0


def status(data: Path) -> int:
    """Print where every log stands and what is waiting to upload."""
    con = open_db(data)
    oldest, newest = con.execute("SELECT MIN(created_at), MAX(created_at) FROM gists").fetchone()
    print(f"data     {data}")
    print(f"span     {oldest} to {newest}")
    for state, count, size in con.execute(
        "SELECT state, COUNT(*), COALESCE(SUM(size), 0) FROM gists GROUP BY state ORDER BY state"
    ):
        print(f"{state:<9}{count:>8} logs {size / 1e9:>8.2f} GB as text")
    for folder in ("staging", "shards", "modlists", "patches"):
        print(f"{folder:<9}{tree_bytes(data / folder) / 1e9:.2f} GB on disk")
    distinct = con.execute("SELECT COUNT(*) FROM patch_ids").fetchone()[0]
    namespaces = con.execute("SELECT COUNT(*) FROM namespace_ids").fetchone()[0]
    print(f"distinct patches {distinct}, namespaces {namespaces}")
    waiting = con.execute("SELECT COUNT(*) FROM parts WHERE uploaded_at IS NULL").fetchone()[0]
    uploaded = con.execute("SELECT COUNT(*) FROM parts WHERE uploaded_at IS NOT NULL").fetchone()[0]
    unsynced = con.execute("SELECT COUNT(*) FROM gists WHERE state = 'packed' AND synced = 0").fetchone()[0]
    print(
        f"parts    {uploaded} in the bucket, {waiting} waiting to upload; {unsynced} packed logs not in the log index"
    )
    return 0
