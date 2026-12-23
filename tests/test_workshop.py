"""Loading the logs' Workshop ids, and Steam's record of each, into the mods schema."""

import datetime as dt
import json

import pyarrow as pa
import pyarrow.dataset as ds
import pytest

from rimworld_logs_db import identify, supabase, workshop
from rimworld_logs_db.common import ConfigError

STAMP = "2026-12-18T12:00:00Z"
DAY = dt.date(2026, 12, 1)


def part(rows):
    """One identify/workshop_ids file's table."""
    return pa.Table.from_pylist(rows, schema=identify.SCHEMAS["workshop_ids"])


def pair(package_id, workshop_id, evidence, logs, first, last):
    return {
        "package_id": package_id,
        "workshop_id": workshop_id,
        "evidence": evidence,
        "logs": logs,
        "first_seen": first,
        "last_seen": last,
    }


class Recorder:
    """Stands in for Supabase: records each call and answers GETs and DELETEs from lists."""

    def __init__(self, pages=(), deleted=()):
        self.calls = []
        self.pages = list(pages)
        self.deleted = list(deleted)

    def __call__(self, method, path, body=None, prefer=None):
        self.calls.append((method, path, body, prefer))
        if method == "GET":
            return json.dumps(self.pages.pop(0) if self.pages else []).encode()
        if method == "DELETE":
            return json.dumps(self.deleted).encode()
        return b""


def test_parts_are_summed_into_one_row_per_pair():
    first = part([pair("a.mod", 11, "listed", 3, DAY, DAY), pair("a.mod", 11, "dll", 1, DAY, DAY)])
    later = DAY + dt.timedelta(days=7)
    second = part([pair("a.mod", 11, "listed", 2, later, later), pair("b.mod", 22, "listed", 5, later, later)])
    rows = workshop.pair_rows(ds.dataset([first, second]), STAMP)
    assert rows == [
        {
            "package_id": "a.mod",
            "workshop_id": 11,
            "evidence": "dll",
            "logs": 1,
            "first_seen": "2026-12-01",
            "last_seen": "2026-12-01",
            "loaded_at": STAMP,
        },
        {
            "package_id": "a.mod",
            "workshop_id": 11,
            "evidence": "listed",
            "logs": 5,
            "first_seen": "2026-12-01",
            "last_seen": "2026-12-08",
            "loaded_at": STAMP,
        },
        {
            "package_id": "b.mod",
            "workshop_id": 22,
            "evidence": "listed",
            "logs": 5,
            "first_seen": "2026-12-08",
            "last_seen": "2026-12-08",
            "loaded_at": STAMP,
        },
    ]


def test_pairs_go_in_batches_then_older_rows_are_deleted():
    rows = [{"workshop_id": n} for n in range(workshop.BATCH + 1)]
    send = Recorder(deleted=[{"workshop_id": 5}])
    assert workshop.push_pairs(send, rows, STAMP) == 1
    posts = [call for call in send.calls if call[0] == "POST"]
    assert [len(call[2]) for call in posts] == [workshop.BATCH, 1]
    assert posts[0][1] == "/rest/v1/log_workshop_ids?on_conflict=package_id,workshop_id,evidence"
    method, path, _, _ = send.calls[-1]
    assert method == "DELETE"
    assert "loaded_at=lt.2026-12-18T12%3A00%3A00Z" in path


def test_an_empty_load_deletes_nothing():
    send = Recorder()
    with pytest.raises(ConfigError):
        workshop.push_pairs(send, [], STAMP)
    assert send.calls == []


def test_items_checked_recently_are_not_due():
    now = dt.datetime(2026, 12, 18, tzinfo=dt.UTC)
    last = {1: "2026-12-10T00:00:00+00:00", 2: "2026-10-01T00:00:00+00:00"}
    assert 1 not in workshop.due([1, 2, 3], last, now, 30)


def test_new_ids_come_first_then_the_longest_unchecked():
    now = dt.datetime(2026, 12, 18, tzinfo=dt.UTC)
    last = {1: "2026-11-01T00:00:00+00:00", 2: "2026-09-01T00:00:00+00:00", 3: "2026-10-01T00:00:00+00:00"}
    assert workshop.due([1, 2, 3, 4, 5], last, now, 30) == [4, 5, 2, 3, 1]


def test_checked_reads_every_page():
    pages = [
        [{"workshop_id": n, "checked_at": STAMP} for n in range(supabase.PAGE)],
        [{"workshop_id": 5000, "checked_at": STAMP}],
    ]
    send = Recorder(pages=pages)
    assert len(workshop.checked(send)) == supabase.PAGE + 1
    # A page starts after the last id of the one before it.
    assert "workshop_id=gt" not in send.calls[0][1]
    assert "workshop_id=gt.999" in send.calls[1][1]


def detail(workshop_id, **fields):
    base = {
        "publishedfileid": str(workshop_id),
        "result": 1,
        "creator": "76561190000000000",
        "consumer_app_id": 294100,
        "file_size": "12345",
        "hcontent_file": "987654321",
        "title": "A Mod",
        "description": "Source: https://github.com/owner/mod/tree/main and https://discord.gg/abc",
        "time_created": 1700000000,
        "time_updated": 1760000000,
        "banned": 0,
        "subscriptions": 999,
        "preview_url": "https://images.steamusercontent.com/ugc/1/ABC/",
        "tags": [{"tag": "Mod"}, {"tag": "1.7"}, {"tag": "1.6"}],
    }
    base.update(fields)
    return base


def test_a_public_item_keeps_its_facts_and_what_its_page_shows():
    row = workshop.item_row(detail(42), STAMP)
    assert row == {
        "workshop_id": 42,
        "result": 1,
        "app_id": 294100,
        "title": "A Mod",
        "creator": "76561190000000000",
        "created_at": "2023-11-14T22:13:20Z",
        "updated_at": "2025-10-09T08:53:20Z",
        "hcontent": "987654321",
        "file_size": 12345,
        "banned": False,
        "source_links": ["https://github.com/owner/mod"],
        "channel_links": ["https://discord.gg/abc"],
        "tags": ["Mod", "1.7", "1.6"],
        "description": "Source: https://github.com/owner/mod/tree/main and https://discord.gg/abc",
        "preview_url": "https://images.steamusercontent.com/ugc/1/ABC/",
        "subscriptions": 999,
        "checked_at": STAMP,
    }


def test_an_item_without_a_description_picture_or_subscribers_still_sends_every_column():
    bare = detail(42)
    for key in ("description", "preview_url", "subscriptions"):
        del bare[key]
    row = workshop.item_row(bare, STAMP)
    assert (row["description"], row["preview_url"], row["subscriptions"]) == ("", None, 0)
    assert row.keys() == workshop.item_row(detail(42), STAMP).keys()
    assert workshop.item_row(detail(42, preview_url=""), STAMP)["preview_url"] is None


def test_a_description_loses_only_what_postgres_refuses():
    text = "[b]Bold[/b]\0 caf\u00e9 \ud83d\r\n<script>"
    assert workshop.item_row(detail(42, description=text), STAMP)["description"] == "[b]Bold[/b] caf\u00e9 \r\n<script>"


def test_tags_keep_steams_order_once_each_and_skip_what_is_not_a_tag():
    tags = [{"tag": "Mod"}, {"tag": "1.7"}, {"tag": "Mod"}, {"tag": ""}, {}, "1.6", {"tag": "1.5"}]
    assert workshop.item_row(detail(42, tags=tags), STAMP)["tags"] == ["Mod", "1.7", "1.5"]
    assert workshop.item_row(detail(42, tags=None), STAMP)["tags"] == []
    no_tags = detail(42)
    del no_tags["tags"]
    assert workshop.item_row(no_tags, STAMP)["tags"] == []


def test_a_hidden_item_writes_its_result_alone_and_a_failure_writes_nothing():
    assert workshop.item_row({"publishedfileid": "7", "result": 9}, STAMP) == {
        "workshop_id": 7,
        "result": 9,
        "checked_at": STAMP,
    }
    assert workshop.item_row({"publishedfileid": "7", "result": 2}, STAMP) is None
    # Asked by id, Steam does not say what an item requires: the row must leave that column alone.
    assert "required_items" not in workshop.item_row(detail(42), STAMP)
    assert workshop.item_row({"result": 1}, STAMP) is None


def test_items_are_asked_about_a_hundred_at_a_time_and_sent_by_kind():
    asked = []

    def steam(ids):
        asked.append(ids)
        out = [detail(int(i)) for i in ids if int(i) % 3 == 0]
        out += [{"publishedfileid": i, "result": 9} for i in ids if int(i) % 3 == 1]
        return out  # every third id is left out of the answer

    send = Recorder()
    waits = []
    counts = {"asked": 0, "found": 0, "gone": 0, "no_answer": 0}
    workshop.fill_items(send, steam, list(range(1, 151)), lambda: waits.append(1), counts)
    assert [len(ids) for ids in asked] == [100, 50]
    assert len(waits) == 2
    assert counts == {"asked": 150, "found": 50, "gone": 50, "no_answer": 50}
    for _, path, body, _ in send.calls:
        assert path == "/rest/v1/workshop_items?on_conflict=workshop_id"
        assert len({tuple(sorted(row)) for row in body}) == 1


def test_an_answer_for_an_id_not_asked_about_is_dropped():
    send = Recorder()
    counts = {"asked": 0, "found": 0, "gone": 0, "no_answer": 0}
    workshop.fill_items(send, lambda ids: [detail(1), detail(99)], [1], lambda: None, counts)
    assert [row["workshop_id"] for row in send.calls[0][2]] == [1]


def test_a_run_asks_about_every_item_any_table_has_and_writes_none_of_rim_sentinels(monkeypatch, capsys):
    pairs = ds.dataset([part([pair("a.mod", 11, "listed", 3, DAY, DAY), pair("b.mod", 22, "listed", 1, DAY, DAY)])])
    tables = {
        "workshop_items": [
            {"workshop_id": 22, "checked_at": workshop.now_iso()},
            {"workshop_id": 44, "checked_at": "2026-01-01T00:00:00+00:00"},
            {"workshop_id": 55, "checked_at": workshop.now_iso()},
        ],
        "items": [{"workshop_id": 11}, {"workshop_id": 33}],
    }
    calls, asked = [], []

    def request(env, method, path, body=None, prefer=None, schema=None):
        table = path.removeprefix("/rest/v1/").split("?")[0]
        calls.append((method, table))
        return json.dumps(tables[table]).encode() if method == "GET" else b"[]"

    class Net:
        def __init__(self, *args):
            pass

        def steam(self, ids):
            asked.extend(ids)
            return [detail(int(i)) for i in ids]

    monkeypatch.setattr(workshop, "load_env", dict)
    monkeypatch.setattr(workshop, "pairs_dataset", lambda env: pairs)
    monkeypatch.setattr(workshop.identify, "yielding", lambda units: lambda: None)
    monkeypatch.setattr(workshop.supabase, "request", request)
    monkeypatch.setattr(workshop.repos, "Net", Net)
    monkeypatch.setattr(workshop.creators, "load", lambda *args, **kwargs: 0)
    assert workshop.load([], 7) == 0
    # 22 and 55 were asked about just now. 44 is in no log and not in rim-sentinel: `pull` found it.
    assert asked == ["11", "33", "44"]
    assert {table for method, table in calls if method != "GET"} == {"log_workshop_ids", "workshop_items"}
    assert "items=5 due=3 asked=3 found=3" in capsys.readouterr().out
