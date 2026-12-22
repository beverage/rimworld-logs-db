"""Names, defaults and the env file that holds the keys.

Keys live in a file outside every repo and are never printed. A missing key is
reported by name only.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .common import ConfigError

ACCOUNT = "HugsLibRecordKeeper"
API = "https://api.github.com"
RAW_HOST = "gist.githubusercontent.com"
USER_AGENT = "rimworld-logs-db/0.1"
LOG_FILENAME = "output_log.txt"
RELEASE_1_6 = "2025-07-11"

DEFAULT_DATA = Path.home() / ".local" / "share" / "rimworld-logs-db"
DEFAULT_ENV = Path.home() / ".config" / "rimworld-logs-db" / "env"
# The Workshop reader (reader/), as `dotnet publish -o build/workshop-reader` leaves it.
DEFAULT_READER = Path(__file__).resolve().parents[2] / "build" / "workshop-reader" / "workshop-reader.dll"
DATA_VARIABLE = "RIMWORLD_LOGS_DB_DATA"
ENV_VARIABLE = "RIMWORLD_LOGS_DB_ENV"

R2_KEYS = ("R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
SUPABASE_KEYS = ("SUPABASE_URL", "SUPABASE_SECRET_KEY")


def read_env(path: Path) -> dict[str, str]:
    """An env file's KEY=value lines, comments and blanks skipped."""
    try:
        lines = path.read_text().splitlines()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    values = {}
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def load_env() -> dict[str, str]:
    """Settings from the env file."""
    return read_env(Path(os.environ.get(ENV_VARIABLE) or DEFAULT_ENV))


def steam_key(env: dict[str, str]) -> str | None:
    """The Steam Web API key: STEAM_API_KEY, or the one in the env file STEAM_ENV names, so a key
    another project keeps is not copied. None when neither is set."""
    if env.get("STEAM_API_KEY"):
        return env["STEAM_API_KEY"]
    if not env.get("STEAM_ENV"):
        return None
    path = Path(env["STEAM_ENV"]).expanduser()
    key = read_env(path).get("STEAM_API_KEY")
    if not key:
        raise ConfigError(f"STEAM_API_KEY is not set in {path}, which STEAM_ENV names")
    return key


def require(env: dict[str, str], keys) -> None:
    """Stop with a ConfigError naming any of these keys that is unset."""
    missing = [key for key in keys if not env.get(key)]
    if missing:
        raise ConfigError("not set in the env file: " + ", ".join(missing))


def reader_command(env: dict[str, str]) -> list[str]:
    """How to start the Workshop reader: DOTNET and WORKSHOP_READER, or dotnet from ~/.dotnet or the
    path and the build in this checkout."""
    home = Path.home() / ".dotnet" / "dotnet"
    dotnet = env.get("DOTNET") or shutil.which("dotnet") or str(home)
    reader = Path(env.get("WORKSHOP_READER") or DEFAULT_READER).expanduser()
    if not reader.is_file():
        raise ConfigError(f"the Workshop reader is not built: {reader} is missing (docs/maintaining.md)")
    return [str(Path(dotnet).expanduser()), str(reader)]
