"""Messages, timestamps and the errors that end a command."""

from __future__ import annotations

import datetime as dt
import sys

TIMESTAMP = "%Y-%m-%dT%H:%M:%SZ"


class ConfigError(Exception):
    """A missing or unusable setting, reported without its value."""


class UploadError(Exception):
    """The bucket or Supabase did not take what was sent."""


class GiveUp(Exception):
    """A request that kept failing after every retry."""


class NotFound(GiveUp):
    """An API path with nothing behind it: missing (404), empty (409), gone (410) or blocked (451)."""


class OutOfDate(Exception):
    """The bucket holds parts this index has no record of: another index is building the archive."""


def say(message: str) -> None:
    """Progress goes to stderr, so stdout carries only a command's results."""
    print(message, file=sys.stderr, flush=True)


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime(TIMESTAMP)


def parse_time(iso: str) -> dt.datetime:
    """A GitHub timestamp as an aware UTC datetime."""
    return dt.datetime.strptime(iso, TIMESTAMP).replace(tzinfo=dt.UTC)


def week_of(iso: str) -> str:
    """ISO week of a GitHub timestamp, e.g. 2026-W47."""
    year, week, _ = parse_time(iso).isocalendar()
    return f"{year}-W{week:02d}"
