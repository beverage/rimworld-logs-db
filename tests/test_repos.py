"""Matching mods to their GitHub repositories. A fake stands in for Steam and GitHub."""

import json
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


def meta(full_name: str, fork=False, archived=False, pushed="2026-11-01T00:00:00Z", stars=1) -> dict:
    return {
        "full_name": full_name,
        "default_branch": "main",
        "fork": fork,
        "archived": archived,
        "stargazers_count": stars,
        "pushed_at": pushed,
    }


def owner_listing(owner: str) -> str:
    return f"/users/{owner}/repos?per_page=100&type=owner&page=1"


def tree(full_name: str) -> str:
    return f"/repos/{full_name}/git/trees/main?recursive=1"


class FakeNet:
    """Steam and GitHub as scripted dictionaries, with every call counted."""

    def __init__(self) -> None:
        self.token = "test-token"
        self.api_calls = 0
        self.calls: Counter = Counter()
        self.steam_items: dict[str, dict] = {}
        self.routes: dict[str, object] = {}
        self.files: dict[tuple[str, str], bytes] = {}
        self.hits: dict[str, list[str]] = {}

    def api(self, path: str):
        self.api_calls += 1
        self.calls["api"] += 1
        return self.routes.get(path)

    def search(self, query: str) -> list[str]:
        body = self.api(f"/search/repositories?per_page=5&q={urllib.parse.quote(query)}")
        return [item["full_name"] for item in (body or {}).get("items", [])]

    def raw(self, full_name: str, ref: str, path: str) -> bytes | None:
        self.calls["raw"] += 1
        self.calls[("raw", full_name)] += 1
        return self.files.get((full_name, path))

    def steam(self, workshop_ids: list[str]) -> list[dict]:
        self.calls["steam"] += 1
        return [self.steam_items[w] for w in workshop_ids if w in self.steam_items]

    def download(self, url: str, dest) -> None:
        raise AssertionError("the test writes steamDB.json itself")


@pytest.fixture
def logs_folder(tmp_path):
    """Logs files holding only a mods column, in the bucket's layout."""
    mods = [
        ["Ludeon.RimWorld", "Author.Alpha", "author.beta", "author.gamma", "other.delta", "third.eps", "search.zeta"]
    ] * 6 + [["rare.mod"]] * 2
    folder = tmp_path / "logs" / "week=2026-W47"
    folder.mkdir(parents=True)
    pq.write_table(pa.table({"mods": pa.array(mods, pa.list_(pa.string()))}), folder / "part-000.parquet")
    return tmp_path / "logs"


@pytest.fixture
def net(data):
    """A small world: a linked repository, an owner with more mods, a profile link, a search hit."""
    (data / "repos").mkdir(parents=True)
    steamdb = {
        "100": {"packageId": "Author.Alpha"},
        "101": {"packageId": "author.alpha"},
        "200": {"packageId": "other.delta"},
        "300": {"packageId": "third.eps"},
        "400": {"packageId": "search.zeta"},
    }
    (data / "repos" / "steamDB.json").write_text(json.dumps({"version": 1, "database": steamdb}))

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
    alpha = meta("Author/alpha-repo", stars=3)
    fake.routes = {
        "/repos/Author/alpha-repo": alpha,
        tree("Author/alpha-repo"): {
            "tree": [{"path": "About/About.xml", "type": "blob"}, {"path": "Source/Alpha.cs", "type": "blob"}]
        },
        owner_listing("Author"): [
            alpha,
            meta("Author/beta-repo"),
            meta("Author/forked", fork=True),
            meta("Author/gamma-old", archived=True, pushed="2026-12-01T00:00:00Z"),
            meta("Author/gamma-new", pushed="2026-06-01T00:00:00Z"),
        ],
        owner_listing("ThirdParty"): [meta("ThirdParty/delta-repo")],
        "/search/repositories?per_page=5&q=Zeta%20Mod": {
            "items": [{"full_name": "Searcher/zeta"}, {"full_name": "Nobody/zeta-translation"}]
        },
        "/repos/Searcher/zeta": meta("Searcher/zeta"),
        tree("Searcher/zeta"): {"tree": [{"path": "About/About.xml", "type": "blob"}]},
        owner_listing("Searcher"): [meta("Searcher/zeta")],
    }
    fake.files = {
        ("Author/alpha-repo", "About/About.xml"): about("Author.Alpha", depends_on=("author.beta",)),
        ("Author/beta-repo", "About/About.xml"): about("author.beta"),
        ("Author/forked", "About/About.xml"): about("author.alpha"),
        ("Author/gamma-old", "About/About.xml"): about("author.gamma"),
        ("Author/gamma-new", "About/About.xml"): about("author.gamma"),
        ("ThirdParty/delta-repo", "About/About.xml"): about("other.delta"),
        ("Searcher/zeta", "About/About.xml"): about("search.zeta"),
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
    assert counts["rare.mod"] == 2


# The whole step.


def test_each_source_finds_the_mods_it_should(data, logs_folder, net):
    assert repos.build(data, logs_folder, search=5, net=net) == 0
    found = table(data)
    assert set(found) == {"author.alpha", "author.beta", "author.gamma", "other.delta", "search.zeta"}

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


def test_forks_are_not_swept(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    assert net.calls[("raw", "Author/forked")] == 0


def test_an_archived_copy_loses_primary_to_a_live_one_even_if_pushed_later(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    rows = {row["repo"]: row["is_primary"] for row in table(data)["author.gamma"]}
    assert rows == {"Author/gamma-new": True, "Author/gamma-old": False}


def test_name_search_is_off_unless_asked_for(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    assert "search.zeta" not in table(data)


def test_a_second_run_reuses_every_answer(data, logs_folder, net, capsys):
    repos.build(data, logs_folder, search=5, net=net)
    first = table(data)
    before = Counter(net.calls)
    assert repos.build(data, logs_folder, search=5, net=net) == 0
    assert net.calls == before
    assert table(data) == first
    assert "RESULT repos ok mods=6 matched=5" in capsys.readouterr().out


def test_a_zero_max_age_asks_again(data, logs_folder, net):
    repos.build(data, logs_folder, net=net)
    before = net.calls["steam"]
    repos.build(data, logs_folder, max_age_days=0, net=net)
    assert net.calls["steam"] > before


def test_the_command_writes_the_table_and_a_result_line(data, logs_folder, net, monkeypatch, capsys):
    monkeypatch.setattr(repos, "Net", lambda token, rps: net)
    assert cli.main(["--data", str(data), "repos", "--logs", str(logs_folder), "--top", "2"]) == 0
    assert "RESULT repos ok mods=2 matched=2 steam_link=1 owner_sweep=1" in capsys.readouterr().out
    assert (data / MOD_REPOS_KEY).is_file()
