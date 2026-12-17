"""Reading Workshop ids and DLL names off logs."""

import datetime as dt
import time

import pyarrow.fs as pafs
import pyarrow.parquet as pq
import pytest

from rimworld_logs_db import bucket, identify, removal
from rimworld_logs_db.common import ConfigError
from rimworld_logs_db.layout import IDENTIFY_TABLES, bucket_key

BUCKET = "stand-in"
WINDOWS = r"C:\Program Files (x86)\Steam\steamapps\workshop\content\294100"
MODS = (
    "Loaded mods:\n"
    "Core(Ludeon.RimWorld): (no assemblies)\n"
    "Alpha (beta)(Some.Alpha)[v:1.0][mv:1.0]: 0Harmony(av:3.0.0,fv:1.2.0.1), Alpha(1.0.0)\n"
    "Gamma(some.gamma): 0Harmony(2.3.3), Gamma.Core(av:1.0.0,fv:1.0.0)\n"
    "\n"
)


def ids(text: str) -> set:
    return identify.workshop_ids_of(MODS + text, identify.assemblies_of(MODS))


def test_dll_names_are_read_per_mod():
    assert identify.assemblies_of(MODS) == {
        ("some.alpha", "0Harmony"),
        ("some.alpha", "Alpha"),
        ("some.gamma", "0Harmony"),
        ("some.gamma", "Gamma.Core"),
    }


@pytest.mark.parametrize(
    "line",
    [
        rf"  Adding Some.Alpha({WINDOWS}\1234567890)",
        "  Adding some.alpha(/home/x/.steam/steam/steamapps/workshop/content/294100/1234567890)\r",
        "  Adding Some.Alpha(/x/294100/1234567890/)",
    ],
)
def test_the_games_mod_listing_ties_a_folder_to_its_mod(line):
    assert ids(line) == {("some.alpha", 1234567890, "listed")}


def test_the_listing_counts_mods_that_are_not_loaded():
    assert ids("  Adding not.loaded(/x/294100/1234567890)\n") == {("not.loaded", 1234567890, "listed")}


def test_a_made_up_package_id_is_left_out():
    assert ids("  Adding anonymous189.workshophmodh1234567890(/x/294100/1234567890)\n") == set()


def test_a_local_mod_has_no_workshop_id():
    assert ids("  Adding some.alpha(/x/RimWorld/Mods/1234567890)\n") == set()


@pytest.mark.parametrize(
    "path", [rf"{WINDOWS}\1234567890\1.6\Assemblies\Gamma.Core.dll", "/x/294100/1234567890/g/gamma.core.DLL"]
)
def test_a_dll_path_ties_a_folder_to_the_one_mod_with_that_dll(path):
    assert ids(f"Could not load '{path}' now\n") == {("some.gamma", 1234567890, "dll")}


@pytest.mark.parametrize(
    "line",
    [
        "/x/294100/1234567890/Assemblies/0Harmony.dll",  # two loaded mods have it
        "/x/294100/1234567890/Assemblies/Other.dll",  # no loaded mod has it
        "/x/294100/1234567890/Compat/some.alpha/Patch.xml",  # names the mod it patches, not its own
        "some.alpha failed on /x/294100/1234567890/About/About.xml",
        "/x/294100/1234567890/a.xml: 'Alpha.dll'",  # the DLL is not part of the path
        "/x/1294100/1234567890/Alpha.dll",  # another number's folder
        "Adding patch(foo) for mod (/x/294100/1234567890)",  # another mod's message
        "Error while Adding some.alpha(/x/294100/1234567890)",
        "  Adding some.alpha(/x/294100/1234567890) failed",
    ],
)
def test_other_lines_tie_nothing(line):
    assert ids(line + "\n") == set()


def test_an_item_whose_dlls_lead_to_two_mods_is_tied_to_neither():
    assert ids("/x/294100/1234567890/Alpha.dll\n/x/294100/1234567890/Gamma.Core.dll\n") == set()


def test_a_long_line_of_paths_is_read_in_little_time():
    line = "/x/294100/1234567890/abc" * 20_000
    began = time.monotonic()
    assert ids(line) == set()
    assert time.monotonic() - began < 5


def test_each_path_on_a_line_is_read():
    line = "'/x/294100/1234567890/Alpha.dll' and '/x/294100/1234567891/Gamma.Core.dll'"
    assert ids(line) == {("some.alpha", 1234567890, "dll"), ("some.gamma", 1234567891, "dll")}


@pytest.fixture
def stored(archive, folder_bucket):
    """The archive's part in the stand-in bucket, and a function that runs the step over it."""
    assert bucket.push_parts(archive.con, archive.data, folder_bucket, BUCKET, keep_local=False)[0] == 1
    archive.bucket = folder_bucket
    work = archive.data / "work"
    work.mkdir()

    def run(**options) -> dict[str, int]:
        files = pafs.SubTreeFileSystem(str(folder_bucket.root), pafs.LocalFileSystem())
        return identify.identify_parts(folder_bucket, files, "", BUCKET, work, **options)

    def rows(table: str) -> list[dict]:
        return pq.read_table(folder_bucket.root / bucket_key(table, archive.shard)).to_pylist()

    archive.run, archive.rows = run, rows
    return archive


def test_a_part_gets_both_files_with_counts_and_dates(stored):
    assert stored.run() == {"parts": 1, "logs": 6, "already": 0, "changed": 0}
    assert stored.rows("workshop_ids") == []
    seen = {row["package_id"]: row for row in stored.rows("assemblies")}
    assert {name: (row["assembly"], row["logs"]) for name, row in seen.items()} == {
        "author.mod1": ("Mod1", 1),
        "author.mod2": ("Mod2", 2),
        "author.mod3": ("Mod3", 2),
        "author.mod4": ("Mod4", 1),
    }
    assert seen["author.mod2"]["first_seen"] == seen["author.mod2"]["last_seen"] == dt.date(2026, 9, 29)


def test_a_part_already_read_is_skipped(stored):
    stored.run()
    assert stored.run() == {"parts": 0, "logs": 0, "already": 1, "changed": 0}


def test_new_rules_read_every_part_again(stored, monkeypatch):
    stored.run()
    monkeypatch.setattr(identify, "RULES", "next")
    assert stored.run()["parts"] == 1


def test_a_part_with_one_file_missing_is_read_again(stored):
    stored.run()
    (stored.bucket.root / bucket_key(IDENTIFY_TABLES[1], stored.shard)).unlink()
    assert stored.run()["parts"] == 1


def test_a_removed_log_leaves_the_counts_on_the_next_run(stored):
    stored.run()
    assert removal.remove(stored.data, [stored.ids.A], dry_run=True, level=3) == 0
    assert all((stored.bucket.root / bucket_key(table, stored.shard)).exists() for table in IDENTIFY_TABLES)
    assert removal.remove(stored.data, [stored.ids.A], level=3) == 0
    assert not any((stored.bucket.root / bucket_key(table, stored.shard)).exists() for table in IDENTIFY_TABLES)
    assert stored.run()["logs"] == 5
    assert "author.mod1" not in {row["package_id"] for row in stored.rows("assemblies")}


def test_a_part_rewritten_while_it_is_read_is_left_for_the_next_run(stored):
    calls = []

    def wait():
        calls.append(None)
        if len(calls) == 2:  # the first row group: the part's tag has been read
            assert removal.remove(stored.data, [stored.ids.A], level=3) == 0

    assert stored.run(wait=wait) == {"parts": 0, "logs": 0, "already": 0, "changed": 1}
    assert not (stored.bucket.root / bucket_key("workshop_ids", stored.shard)).exists()


def test_a_read_that_fails_on_an_unchanged_part_is_an_error(stored):
    path = stored.bucket.root / bucket_key("logs", stored.shard)
    path.write_bytes(b"not a Parquet file")
    with pytest.raises((OSError, identify.pa.ArrowException)):
        stored.run()


def test_waiting_lasts_until_no_named_unit_runs(monkeypatch):
    states = iter(["activating", "inactive", "active", "inactive", "inactive"])
    slept = []
    monkeypatch.setattr(identify, "unit_property", lambda unit, name: "loaded" if name == "LoadState" else next(states))
    monkeypatch.setattr(identify.time, "sleep", slept.append)
    identify.yielding(["a.service", "b.service"])()
    assert slept == [identify.YIELD_PAUSE] * 2
    assert next(states, None) is None


def test_a_unit_systemd_does_not_know_is_an_error(monkeypatch):
    monkeypatch.setattr(identify, "unit_property", lambda unit, name: "not-found")
    with pytest.raises(ConfigError, match="typo.service"):
        identify.yielding(["typo.service"])
