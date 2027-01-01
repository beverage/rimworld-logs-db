"""The command line: one subcommand per step, plus `run` for all of them.

Exit codes: 0 ran; 1 a configuration, IO or upload error; 2 stopped early
because a raw file host kept refusing requests.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
from pathlib import Path

from . import (
    bucket,
    co_creators,
    download,
    identify,
    listing,
    log_index,
    packing,
    pipeline,
    pull,
    removal,
    reparse,
    repos,
    workshop,
)
from .common import ConfigError, OutOfDate, UploadError, say
from .settings import DATA_VARIABLE, DEFAULT_DATA, RELEASE_1_6


def iso_date(text: str) -> str:
    """An argparse type for a YYYY-MM-DD date."""
    try:
        dt.date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a date in YYYY-MM-DD form: {text}") from exc
    return text


def count_or_all(text: str) -> int:
    """An argparse type for a count that may be the word all, which becomes -1."""
    if text == "all":
        return -1
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number or all: {text}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"not a number or all: {text}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rimworld-logs-db", description="Builds the RimWorld Logs DB archive.")
    parser.add_argument(
        "--data",
        type=Path,
        default=Path(os.environ.get(DATA_VARIABLE) or DEFAULT_DATA),
        help="data folder, kept outside every repo",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    index = commands.add_parser("index", help="list uploads into the local index")
    index.add_argument(
        "--since", type=iso_date, default=RELEASE_1_6, help="oldest upload date (default: the 1.6 release)"
    )
    index.add_argument(
        "--new",
        action="store_true",
        help="stop at the first page with nothing new, and save nothing if cut short before it",
    )
    index.add_argument("--start-page", type=int, default=1, help="list page to start from, to resume a walk")
    index.add_argument("--max-pages", type=int, default=0, help="read at most this many pages")
    index.add_argument(
        "--workers", type=int, default=1, help="list pages read at once; see listing.py before raising it"
    )
    index.add_argument("--no-supabase", action="store_true", help="list without first fetching the removed list")
    index.set_defaults(
        run=lambda a: listing.index(a.data, a.since, a.new, a.start_page, a.max_pages, a.workers, a.no_supabase)
    )

    fetch = commands.add_parser("fetch", help="download pending logs into staging")
    fetch.add_argument("--limit", type=int, default=0, help="download at most this many logs")
    fetch.add_argument("--week", help="only this ISO week, e.g. 2026-W46")
    fetch.add_argument("--workers", type=int, default=4, help="downloads in flight at once")
    fetch.add_argument("--rps", type=float, default=6.0, help="requests a second across all workers")
    fetch.add_argument("--max-mb", type=int, default=64, help="skip logs larger than this")
    fetch.add_argument("--retry-errors", action="store_true", help="queue failed downloads again first")
    fetch.set_defaults(
        run=lambda a: download.fetch(a.data, a.week, a.limit, a.workers, a.rps, a.max_mb, a.retry_errors)
    )

    pack = commands.add_parser("pack", help="pack finished weeks into Parquet")
    pack.add_argument("--week", help="only this ISO week")
    pack.add_argument("--include-open", action="store_true", help="also pack the week still in progress")
    pack.add_argument("--partial", action="store_true", help="pack a week that still has pending logs")
    pack.add_argument("--keep-staging", action="store_true", help="leave the staged gzip files in place")
    pack.add_argument("--level", type=int, default=9, help="zstd level")
    pack.set_defaults(run=lambda a: packing.pack(a.data, a.week, a.include_open, a.partial, a.keep_staging, a.level))

    push = commands.add_parser("push", help="upload packed parts to the bucket")
    push.add_argument("--keep-local", action="store_true", help="leave the uploaded files on disk")
    push.add_argument("--state", action="store_true", help="also copy the index database to the bucket")
    push.set_defaults(run=lambda a: bucket.push(a.data, a.keep_local, a.state))

    found = commands.add_parser("log-index", help="write the bucket's one-row-per-log file again if it is out of date")
    found.set_defaults(run=lambda a: log_index.refresh(a.data))

    run = commands.add_parser("run", help="fetch, pack and push week by week, newest first")
    run.add_argument("--weeks", type=int, default=0, help="stop after this many weeks")
    run.add_argument("--since", type=iso_date, help="leave weeks older than the one containing this date")
    run.add_argument("--workers", type=int, default=4, help="downloads in flight at once")
    run.add_argument("--rps", type=float, default=6.0, help="requests a second across all workers")
    run.add_argument("--max-mb", type=int, default=64, help="skip logs larger than this")
    run.add_argument("--level", type=int, default=9, help="zstd level")
    run.add_argument("--no-supabase", action="store_true", help="run without first fetching the removed list")
    run.add_argument("--backup-every", type=int, default=8, help="copy the index to the bucket every N weeks")
    run.set_defaults(
        run=lambda a: pipeline.run(
            a.data, a.weeks, a.workers, a.rps, a.max_mb, a.level, a.no_supabase, a.backup_every, a.since
        )
    )

    remove = commands.add_parser("remove", help="take logs out of the archive, by gist link or id")
    remove.add_argument("gists", nargs="+", metavar="LINK", help="a gist link, a raw log link, or a gist id")
    remove.add_argument("--dry-run", action="store_true", help="report what would be dropped and change nothing")
    remove.add_argument("--same-content", action="store_true", help="also remove other uploads of the same log")
    remove.add_argument("--no-supabase", action="store_true", help="leave Supabase alone")
    remove.add_argument("--level", type=int, default=9, help="zstd level for the rewritten files")
    remove.set_defaults(
        run=lambda a: removal.remove(a.data, a.gists, a.dry_run, a.same_content, a.no_supabase, a.level)
    )

    match = commands.add_parser("repos", help="match the archive's mods to their GitHub repositories")
    match.add_argument("--top", type=int, default=0, help="only the N most-used mods")
    match.add_argument("--min-logs", type=int, default=5, help="leave out mods in fewer logs than this")
    match.add_argument("--search", type=int, default=0, help="search GitHub by title for N unmatched mods")
    match.add_argument(
        "--code-search",
        type=count_or_all,
        default=0,
        metavar="N|all",
        help="search GitHub's code for the packageId of N unmatched mods, or all of them",
    )
    match.add_argument("--max-age", type=int, default=30, help="days a cached answer is reused")
    match.add_argument("--rps", type=float, default=4.0, help="raw file requests a second")
    match.add_argument("--modlists", type=Path, help="read this folder of modlists files instead of the bucket")
    match.add_argument("--push", action="store_true", help="upload the table to the bucket")
    match.set_defaults(
        run=lambda a: repos.build(
            a.data, a.modlists, a.top, a.min_logs, a.search, a.max_age, a.rps, a.push, code_search=a.code_search
        )
    )

    tie = commands.add_parser("identify", help="read each mod's Workshop id and DLLs off the logs in the bucket")
    tie.add_argument(
        "--yield-to",
        action="append",
        default=[],
        metavar="UNIT",
        help="wait while this systemd user unit runs; may be given more than once",
    )
    tie.add_argument("--limit", type=int, default=0, help="stop after reading this many parts")
    tie.set_defaults(run=lambda a: identify.identify(a.yield_to, a.limit))

    again = commands.add_parser("reparse", help="read packed logs' mod lists again, after a fix to the parser")
    again.add_argument(
        "--yield-to",
        action="append",
        default=[],
        metavar="UNIT",
        help="wait while this systemd user unit runs; may be given more than once",
    )
    again.add_argument("--limit", type=int, default=0, help="stop after this many parts")
    again.add_argument("--level", type=int, default=9, help="zstd level for the rewritten files")
    again.set_defaults(run=lambda a: reparse.reparse(a.data, a.yield_to, a.limit, a.level))

    items = commands.add_parser(
        "workshop", help="load the logs' Workshop id pairs into Supabase, with Steam's record of each item"
    )
    items.add_argument(
        "--yield-to",
        action="append",
        default=[],
        metavar="UNIT",
        help="wait while this systemd user unit runs; may be given more than once",
    )
    items.add_argument("--refresh-after", type=int, default=7, help="days before Steam is asked about an item again")
    items.add_argument(
        "--limit", type=int, default=0, help="ask Steam about at most this many items, the most in need first"
    )
    items.add_argument("--dry-run", action="store_true", help="read and count, and write nothing")
    items.set_defaults(run=lambda a: workshop.load(a.yield_to, a.refresh_after, a.limit, a.dry_run))

    fresh = commands.add_parser(
        "new-items", help="ask Steam again about the Workshop items of the last two weeks, the newest most often"
    )
    fresh.add_argument(
        "--yield-to",
        action="append",
        default=[],
        metavar="UNIT",
        help="wait while this systemd user unit runs; may be given more than once",
    )
    fresh.add_argument("--dry-run", action="store_true", help="read and count, and write nothing")
    fresh.set_defaults(run=lambda a: workshop.load_new(a.yield_to, a.dry_run))

    made = commands.add_parser("co-creators", help="ask Steam which accounts co-created each Workshop item")
    made.add_argument("--all", action="store_true", help="ask about every account, not the seventh whose day it is")
    made.add_argument("--dry-run", action="store_true", help="count the accounts, and ask and write nothing")
    made.set_defaults(run=lambda a: co_creators.load(a.all, a.dry_run))

    whole = commands.add_parser("pull", help="read every Workshop item's record, About.xml and file list from Steam")
    whole.add_argument(
        "--yield-to",
        action="append",
        default=[],
        metavar="UNIT",
        help="wait while this systemd user unit runs; may be given more than once",
    )
    whole.add_argument("--limit", type=int, default=0, help="read at most this many items")
    whole.add_argument("--skip-list", action="store_true", help="read what is due without listing the Workshop first")
    whole.add_argument(
        "--requirements",
        action="store_true",
        help="also read again the mods read before their requirements were kept by game version",
    )
    whole.add_argument("--workers", type=int, default=pull.WORKERS, help="items read at once")
    whole.add_argument(
        "--max-database-mb",
        type=float,
        default=pull.MAX_DATABASE_MB,
        help="stop once the whole database is bigger than this",
    )
    whole.add_argument("--sample", type=int, default=0, help="a trial: read this many items picked at random")
    whole.add_argument("--out", type=Path, help="the trial's folder; nothing goes to Supabase or the bucket")
    whole.set_defaults(
        run=lambda a: pull.pull(
            a.yield_to, a.limit, a.skip_list, a.sample, a.out, a.workers, a.max_database_mb, a.requirements
        )
    )

    status = commands.add_parser("status", help="counts by state and disk use")
    status.set_defaults(run=lambda a: pipeline.status(a.data))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.data = args.data.expanduser()
    try:
        return args.run(args)
    except (OSError, sqlite3.Error, ConfigError, UploadError, OutOfDate, reparse.Mismatch) as exc:
        say(f"error: {exc}")
        return 1
    except Exception as exc:
        # boto3 raises its own exception types; report them like any other upload failure.
        if type(exc).__module__.split(".")[0] in ("botocore", "boto3", "s3transfer"):
            say(f"R2 error: {exc}")
            return 1
        raise
