"""Matching mods to their GitHub repositories. A fake stands in for Steam and GitHub."""

import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
from collections import Counter

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from rimworld_logs_db import cli, repos
from rimworld_logs_db.layout import MOD_REPOS_KEY


def about(package_id: str, depends_on: tuple[str, ...] = ()) -> bytes:
    deps = "".join(f"<li><packageId>{d}</packageId></li>" for d in depends_on)
    return (
        '﻿<?xml version="1.0" encoding="utf-8"?>\n<ModMetaData>'
        f"<name>x</name><modDependencies>{deps}</modDependencies><packageId>{package_id}</packageId>"
        "</ModMetaData>"
    ).encode()


def meta(full_name: str, fork=False, archived=False, pushed="2026-11-01T00:00:00Z", stars=1, license=None) -> dict:
    """A repository as GitHub describes it, in a listing or on its own page."""
    return {
        "full_name": full_name,
        "default_branch": "main",
        "fork": fork,
        "archived": archived,
        "stargazers_count": stars,
        "pushed_at": pushed,
        "license": {"key": license.lower(), "spdx_id": license} if license else None,
    }


def forked_from(full_name: str, parent: str, source: str | None = None) -> dict:
    """A fork's own page, which names its parent and its network's root."""
    return {
        **meta(full_name, fork=True),
        "parent": {"full_name": parent, "default_branch": "main"},
        "source": {"full_name": source or parent, "default_branch": "main"},
    }


def owner_listing(owner: str) -> str:
    return f"/users/{owner}/repos?per_page=100&type=owner&page=1"


def tree(full_name: str) -> str:
    return f"/repos/{full_name}/git/trees/main?recursive=1"


def hit(full_name: str, path: str = "About/About.xml") -> dict:
    return {"repo": full_name, "path": path, "ref": "0123abc"}


class FakeNet:
    """Steam and GitHub as scripted dictionaries, with every call counted."""

    def __init__(self) -> None:
        self.token = "test-token"
        self.api_calls = 0
        self.code_searches = 0
        self.calls: Counter = Counter()
        self.steam_items: dict[str, dict] = {}
        self.routes: dict[str, object] = {}
        self.files: dict[tuple[str, str], bytes] = {}
        self.code_hits: dict[str, list[dict]] = {}
        self.download_error: Exception | None = None

    def api(self, path: str):
        self.api_calls += 1
        self.calls["api"] += 1
        return self.routes.get(path)

    def search(self, query: str) -> list[str]:
        body = self.api(f"/search/repositories?per_page=5&q={urllib.parse.quote(query)}")
        return [item["full_name"] for item in (body or {}).get("items", [])]

    def code_search(self, query: str) -> list[dict]:
        package_id = query.split('"')[1]
        self.code_searches += 1
        self.calls["code"] += 1
        self.calls[("code", package_id)] += 1
        return self.code_hits.get(package_id, [])

    def raw(self, full_name: str, ref: str, path: str) -> bytes | None:
        self.calls["raw"] += 1
        self.calls[("raw", full_name)] += 1
        return self.files.get((full_name, path))

    def steam(self, workshop_ids: list[str]) -> list[dict]:
        self.calls["steam"] += 1
        return [self.steam_items[w] for w in workshop_ids if w in self.steam_items]

    def download(self, url: str, dest) -> None:
        if self.download_error:
            raise self.download_error
        raise AssertionError("the test writes steamDB.json itself")


@pytest.fixture
def logs_folder(tmp_path):
    """Logs files holding only a mods column, in the bucket's layout."""
    base = [
        "Ludeon.RimWorld",
        "Author.Alpha",
        "author.beta",
        "author.gamma",
        "other.delta",
        "third.eps",
        "search.zeta",
        "author.continued",
        "code.eta",
    ]
    mods = [base + ["code.theta"]] * 5 + [base] + [["rare.mod"]] * 2
    folder = tmp_path / "logs" / "week=2026-W47"
    folder.mkdir(parents=True)
    pq.write_table(pa.table({"mods": pa.array(mods, pa.list_(pa.string()))}), folder / "part-000.parquet")
    return tmp_path / "logs"


@pytest.fixture
def net(data):
    """A small world: a linked repository, an owner with more mods and two forks, a profile link, a search hit,
    and code search hits for a mod no Workshop page reaches."""
    (data / "repos").mkdir(parents=True)
    steamdb = {
        "100": {"packageId": "Author.Alpha"},
        "101": {"packageId": "author.alpha"},
        "200": {"packageId": "other.delta"},
        "300": {"packageId": "third.eps"},
        "400": {"packageId": "search.zeta"},
    }
    (data / "repos" / "steamDB.json").write_text(json.dumps({"version": 1790337009, "database": steamdb}))

    fake = FakeNet()
    fake.steam_items = {
        "100": {
            "publishedfileid": "100",
            "result": 1,
            "lifetime_subscriptions": 1000,
            "title": "Alpha",
            "description": "[url=https://github.com/Author/alpha-repo]Source[/url], log https://gist.github.com/x/abc",
        },
        "101": {
            "publishedfileid": "101",
            "result": 1,
            "lifetime_subscriptions": 5,
            "title": "Alpha (re-upload)",
            "description": "https://github.com/Copier/alpha-copy",
        },
        "200": {
            "publishedfileid": "200",
            "result": 1,
            "lifetime_subscriptions": 50,
            "title": "Delta",
            "description": "Thanks to https://github.com/ThirdParty and https://github.com/sponsors/someone",
        },
        "300": {"publishedfileid": "300", "result": 9},
        "400": {"publishedfileid": "400", "result": 1, "lifetime_subscriptions": 9, "title": "Zeta Mod"},
    }
    alpha = meta("Author/alpha-repo", stars=3, license="MIT")
    eta = meta("Coder/eta", license="NOASSERTION")
    fake.routes = {
        "/repos/Author/alpha-repo": alpha,
        tree("Author/alpha-repo"): {
            "tree": [{"path": "About/About.xml", "type": "blob"}, {"path": "Source/Alpha.cs", "type": "blob"}]
        },
        owner_listing("Author"): [
            alpha,
            meta("Author/beta-repo"),
            meta("Author/forked", fork=True),
            meta("Author/continued", fork=True),
            meta("Author/gamma-old", archived=True, pushed="2026-12-01T00:00:00Z"),
            meta("Author/gamma-new", pushed="2026-06-01T00:00:00Z"),
        ],
        "/repos/Author/forked": forked_from("Author/forked", "Author/alpha-repo"),
        "/repos/Author/continued": forked_from("Author/continued", "Middle/orig-fork", source="Upstream/orig"),
        owner_listing("ThirdParty"): [meta("ThirdParty/delta-repo")],
        "/search/repositories?per_page=5&q=Zeta%20Mod": {
            "items": [{"full_name": "Searcher/zeta"}, {"full_name": "Nobody/zeta-translation"}]
        },
        "/repos/Searcher/zeta": meta("Searcher/zeta"),
        tree("Searcher/zeta"): {"tree": [{"path": "About/About.xml", "type": "blob"}]},
        owner_listing("Searcher"): [meta("Searcher/zeta")],
        "/repos/Coder/eta": eta,
        owner_listing("Coder"): [eta, meta("Coder/theta")],
    }
    fake.files = {
        ("Author/alpha-repo", "About/About.xml"): about("Author.Alpha", depends_on=("author.beta",)),
        ("Author/beta-repo", "About/About.xml"): about("author.beta"),
        ("Author/forked", "About/About.xml"): about("author.alpha"),
        ("Author/continued", "About/About.xml"): about("author.continued"),
        ("Middle/orig-fork", "About/About.xml"): about("upstream.orig"),
        ("Author/gamma-old", "About/About.xml"): about("author.gamma"),
        ("Author/gamma-new", "About/About.xml"): about("author.gamma"),
        ("ThirdParty/delta-repo", "About/About.xml"): about("other.delta"),
        ("Searcher/zeta", "About/About.xml"): about("search.zeta"),
        ("Pack/modpack", "Mods/Eta/About/About.xml"): about("code.eta"),
        ("Dep/needs-eta", "About/About.xml"): about("dep.needs", depends_on=("code.eta",)),
        ("Coder/eta", "About/About.xml"): about("code.eta"),
        ("Coder/theta", "About/About.xml"): about("code.theta"),
    }
    fake.code_hits = {
        "code.eta": [hit("Pack/modpack", "Mods/Eta/About/About.xml"), hit("Dep/needs-eta"), hit("Coder/eta")],
    }
    return fake


def table(data) -> dict[str, list[dict]]:
    rows = pq.read_table(data / MOD_REPOS_KEY).to_pylist()
    by_mod: dict[str, list[dict]] = {}
    for row in rows:
        by_mod.setdefault(row["package_id"], []).append(row)
    return by_mod


# What a description, an About.xml and a set of candidates say.


def test_links_are_repositories_and_profiles_on_github_itself():
    text = (
        "[url=https://github.com/Owner/Repo.git]src[/url] https://www.github.com/owner/repo/releases "
        "github.com/Solo?tab=repositories https://gist.github.com/Gister/123 "
        "https://github.com/sponsors/Someone https://raw.githubusercontent.com/A/b/main/x "
        "see https://github.com/Other/thing."
    )
    assert repos.github_links(text) == (["Owner/Repo", "Other/thing"], ["Solo"])


def test_no_description_has_no_links():
    assert repos.github_links(None) == ([], [])


def test_the_packageid_is_the_mods_own_not_a_dependency():
    assert repos.about_package_id(about("Me.Mine", depends_on=("brrainz.harmony",))) == "me.mine"


def test_a_malformed_about_xml_is_read_without_its_dependency_lists():
    broken = b"<ModMetaData><modDependencies><li><packageId>dep.one</packageId></li></modDependencies>"
    assert repos.about_package_id(broken + b"<packageId>Me.Mine</packageId><unclosed>") == "me.mine"


def test_an_about_xml_without_a_packageid_names_no_mod():
    assert repos.about_package_id(b"<ModMetaData><name>old mod</name></ModMetaData>") is None


def test_the_workshop_index_keys_on_the_packageid_in_lower_case():
    steamdb = {"database": {"1": {"packageId": "A.B"}, "2": {"packageId": "a.b"}, "x": {"packageId": "c.d"}}}
    assert repos.workshop_index(steamdb) == {"a.b": ["1", "2"]}


def test_the_database_date_comes_from_its_version_stamp():
    assert str(repos.steamdb_date({"version": 1790337009})) == "2026-09-25"
    assert repos.steamdb_date({}) is None


def test_the_chosen_item_is_the_most_subscribed_that_steam_returned():
    items = [
        {"workshop_id": "1", "ok": 1, "subscriptions": 10},
        {"workshop_id": "2", "ok": 0, "subscriptions": None},
        {"workshop_id": "3", "ok": 1, "subscriptions": 900},
    ]
    assert repos.choose_item(items)["workshop_id"] == "3"
    assert repos.choose_item([items[1]]) is None


def test_most_used_leaves_out_core_rare_mods_and_ties_break_by_name():
    counts = Counter({"ludeon.rimworld": 9, "b.mod": 6, "a.mod": 6, "rare.mod": 2})
    assert repos.most_used(counts, 5, 0) == [("a.mod", 6), ("b.mod", 6)]
    assert repos.most_used(counts, 5, 1) == [("a.mod", 6)]


def test_mods_are_counted_per_log_in_lower_case(logs_folder):
    counts = repos.mod_counts(repos.logs_dataset(logs_folder))
    assert counts["author.alpha"] == 6
    assert counts["code.theta"] == 5
    assert counts["rare.mod"] == 2


# The whole step.


def test_each_source_finds_the_mods_it_should(data, logs_folder, net):
    assert repos.build(data, logs_folder, search=5, code_search=-1, net=net) == 0
    found = table(data)
    assert set(found) == {
        "author.alpha",
        "author.beta",
        "author.gamma",
        "author.continued",
        "other.delta",
        "search.zeta",
        "code.eta",
        "code.theta",
    }

    (alpha,) = found["author.alpha"]
    assert (alpha["repo"], alpha["found_by"], alpha["workshop_id"], alpha["is_primary"]) == (
        "Author/alpha-repo",
        "steam_link",
        100,
        True,
    )
    assert alpha["about_path"] == "About/About.xml"
    (beta,) = found["author.beta"]
    assert (beta["repo"], beta["found_by"], beta["workshop_id"]) == ("Author/beta-repo", "owner_sweep", None)
    (delta,) = found["other.delta"]
    assert (delta["repo"], delta["found_by"]) == ("ThirdParty/delta-repo", "owner_sweep")
    (zeta,) = found["search.zeta"]
    assert (zeta["repo"], zeta["found_by"]) == ("Searcher/zeta", "name_search")
    (eta,) = found["code.eta"]
    assert (eta["repo"], eta["found_by"]) == ("Coder/eta", "code_search")
    (theta,) = found["code.theta"]
    assert (theta["repo"], theta["found_by"]) == ("Coder/theta", "owner_sweep")


def test_a_fork_counts_only_when_it_renames_the_mod(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    found = table(data)
    assert [row["repo"] for row in found["author.alpha"]] == ["Author/alpha-repo"]
    (continued,) = found["author.continued"]
    assert (continued["repo"], continued["fork"], continued["fork_of"], continued["found_by"]) == (
        "Author/continued",
        True,
        "Upstream/orig",
        "owner_sweep",
    )
    assert found["author.beta"][0]["fork_of"] is None


def test_a_fork_is_compared_with_its_parent_not_its_network_root(data, logs_folder, net):
    net.files[("Middle/orig-fork", "About/About.xml")] = about("author.continued")
    repos.build(data, logs_folder, net=net)
    assert "author.continued" not in table(data)


def test_the_license_is_githubs_spdx_id_and_none_without_a_license_file(data, logs_folder, net, capsys):
    repos.build(data, logs_folder, code_search=-1, net=net)
    found = table(data)
    assert found["author.alpha"][0]["license"] == "MIT"
    assert found["code.eta"][0]["license"] == "NOASSERTION"
    assert found["author.beta"][0]["license"] is None
    # It came with the answers the step asked for anyway.
    assert "reading the license" not in capsys.readouterr().err


def test_code_search_reads_root_about_xml_only_and_sweeps_each_hits_owner(data, logs_folder, net):
    repos.build(data, logs_folder, code_search=-1, net=net)
    found = table(data)
    assert [row["repo"] for row in found["code.eta"]] == ["Coder/eta"]
    assert net.calls[("raw", "Pack/modpack")] == 0
    assert not any(row["repo"] == "Dep/needs-eta" for rows in found.values() for row in rows)
    assert found["code.theta"][0]["found_by"] == "owner_sweep"
    assert net.calls[("code", "code.theta")] == 0
    assert net.calls[("code", "author.beta")] == 0


def test_code_search_stops_at_the_count_asked_for(data, logs_folder, net):
    repos.build(data, logs_folder, code_search=1, net=net)
    assert net.calls["code"] == 1
    assert "code.eta" in table(data)


def test_code_search_is_off_unless_asked_for(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    assert net.calls["code"] == 0
    assert "code.eta" not in table(data)


def test_an_archived_copy_loses_primary_to_a_live_one_even_if_pushed_later(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    rows = {row["repo"]: row["is_primary"] for row in table(data)["author.gamma"]}
    assert rows == {"Author/gamma-new": True, "Author/gamma-old": False}


def test_name_search_is_off_unless_asked_for(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    assert "search.zeta" not in table(data)


def test_a_second_run_reuses_every_answer(data, logs_folder, net, capsys):
    repos.build(data, logs_folder, search=5, code_search=-1, net=net)
    first = table(data)
    before = Counter(net.calls)
    assert repos.build(data, logs_folder, search=5, code_search=-1, net=net) == 0
    assert net.calls == before
    assert table(data) == first
    assert "RESULT repos ok mods=9 matched=8" in capsys.readouterr().out


def test_a_zero_max_age_asks_again(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    before = net.calls["steam"]
    repos.build(data, logs_folder, max_age_days=0, net=net)
    assert net.calls["steam"] > before


def test_a_failed_download_uses_the_copy_on_disk(data, logs_folder, net, capsys):
    old = time.time() - 8 * 86400
    os.utime(data / "repos" / "steamDB.json", (old, old))
    net.download_error = urllib.error.URLError("offline")
    assert repos.build(data, logs_folder, net=net) == 0
    assert "author.alpha" in table(data)
    assert "steamdb=2026-09-25" in capsys.readouterr().out


def test_with_no_copy_a_failed_download_stops_the_step(data, logs_folder, net, capsys):
    (data / "repos" / "steamDB.json").unlink()
    net.download_error = urllib.error.URLError("offline")
    assert repos.build(data, logs_folder, net=net) == 1
    assert "RESULT repos failed" in capsys.readouterr().out


def test_a_cache_from_before_forks_were_read_sweeps_every_owner_again(tmp_path):
    path = tmp_path / "repos.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE repos (key TEXT PRIMARY KEY, full_name TEXT, default_branch TEXT, fork INTEGER, archived INTEGER,"
        " stars INTEGER, pushed_at TEXT, depth TEXT NOT NULL, about TEXT NOT NULL, checked_at TEXT NOT NULL);"
        "CREATE TABLE owners (owner TEXT PRIMARY KEY, repos INTEGER NOT NULL, swept_at TEXT NOT NULL);"
        "INSERT INTO owners VALUES ('author', 3, '2026-12-02T00:00:00Z');"
    )
    con.commit()
    con.close()
    con = repos.open_cache(path)
    assert {"fork_of", "license"} <= {row["name"] for row in con.execute("PRAGMA table_info(repos)")}
    assert con.execute("SELECT COUNT(*) FROM owners").fetchone()[0] == 0


def test_a_cache_from_before_licenses_were_kept_asks_github_once_per_repository(data, logs_folder, net, capsys):
    repos.build(data, logs_folder, net=net)
    first = table(data)
    con = sqlite3.connect(data / "repos" / "repos.sqlite")
    con.execute("UPDATE repos SET license = NULL")
    con.commit()
    con.close()
    in_table = {row["repo"] for rows in first.values() for row in rows}
    answered = {name for name in in_table if f"/repos/{name}" in net.routes}
    assert answered and answered != in_table
    capsys.readouterr()

    before = net.calls["api"]
    repos.build(data, logs_folder, net=net)
    assert net.calls["api"] - before == len(in_table)
    assert f"reading the license of {len(in_table)} repositories" in capsys.readouterr().err
    assert table(data) == first

    # A repository GitHub no longer has keeps no license, and the next run asks for it again.
    before = net.calls["api"]
    repos.build(data, logs_folder, net=net)
    assert net.calls["api"] - before == len(in_table - answered)


def test_the_command_writes_the_table_and_a_result_line(data, logs_folder, net, monkeypatch, capsys):
    monkeypatch.setattr(repos, "Net", lambda token, rps: net)
    assert cli.main(["--data", str(data), "repos", "--logs", str(logs_folder), "--top", "2"]) == 0
    assert "RESULT repos ok mods=2 matched=2 steam_link=1 owner_sweep=1" in capsys.readouterr().out
    assert (data / MOD_REPOS_KEY).is_file()


def test_the_command_searches_code_for_every_unmatched_mod_when_asked_for_all(
    data, logs_folder, net, monkeypatch, capsys
):
    monkeypatch.setattr(repos, "Net", lambda token, rps: net)
    assert cli.main(["--data", str(data), "repos", "--logs", str(logs_folder), "--code-search", "all"]) == 0
    out = capsys.readouterr().out
    assert "matched=7 steam_link=1 owner_sweep=5 code_search=1" in out
    assert "code_searches=3" in out


def test_the_code_search_count_is_a_number_or_all():
    assert cli.count_or_all("all") == -1
    assert cli.count_or_all("25") == 25
    with pytest.raises(Exception, match="not a number or all"):
        cli.count_or_all("-3")
