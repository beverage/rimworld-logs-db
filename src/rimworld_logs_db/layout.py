"""Where things live: in the data folder on disk, and in the bucket.

On disk, inside the data folder:

    index.sqlite                                  the local index
    staging/<week>/<gist id>.txt.gz               a downloaded log, until its week is packed
    shards/week=<week>/part-NNN.parquet           the packed log file, until it is uploaded
    modlists/week=<week>/part-NNN.parquet         the part's mod lists without the text, likewise
    patches/<Table>/week=<week>/part-NNN.parquet  the four patch tables, likewise
    repos/repos.sqlite                            the `repos` step's cache of Steam and GitHub answers
    repos/mod_repos.parquet                       the mod_repos table, rebuilt whole by each `repos` run

In the bucket:

    logs/week=<week>/part-NNN.parquet
    modlists/week=<week>/part-NNN.parquet
    patches/<Table>/week=<week>/part-NNN.parquet
    state/index.sqlite                            a backup of the local index
    index/log_index.parquet                       one row per log, replaced whole when a part goes up
    repos/mod_repos.parquet                       the mod_repos table, replaced by `repos --push`
    identify/workshop_ids/week=<week>/part-NNN.parquet
    identify/assemblies/week=<week>/part-NNN.parquet
                                                  what `identify` read off the part's logs

A "shard" names one part: `week=2026-W46/part-000.parquet`. It is the same
string in every path above.
"""

from __future__ import annotations

from pathlib import Path

LOGS = "logs"
MODLISTS = "modlists"
PATCH_TABLES = ("HugslibLogs", "ActivePatches", "HarmonyPatches", "HarmonyPatchNamespaces")
PART_TABLES = (LOGS, MODLISTS, *PATCH_TABLES)
IDENTIFY_TABLES = ("workshop_ids", "assemblies")
STATE_KEY = "state/index.sqlite"
LOG_INDEX_KEY = "index/log_index.parquet"
REPOS = "repos"
MOD_REPOS_KEY = "repos/mod_repos.parquet"


def staged_path(staging: Path, week: str, gist_id: str) -> Path:
    """Where a downloaded log waits, gzipped, until its week is packed."""
    return staging / week / f"{gist_id}.txt.gz"


def part_paths(data: Path, shard: str) -> dict[str, Path]:
    """The six files of a part on disk, by table name."""
    return {
        LOGS: data / "shards" / shard,
        MODLISTS: data / "modlists" / shard,
        **{name: data / "patches" / name / shard for name in PATCH_TABLES},
    }


def bucket_key(table: str, shard: str) -> str:
    """The bucket key of one table's file in a part."""
    if table in IDENTIFY_TABLES:
        return f"identify/{table}/{shard}"
    return f"{table}/{shard}" if table in (LOGS, MODLISTS) else f"patches/{table}/{shard}"


def part_files(data: Path, shard: str) -> dict[str, Path]:
    """Bucket key to local file, for the six files of a part."""
    return {bucket_key(table, shard): path for table, path in part_paths(data, shard).items()}
