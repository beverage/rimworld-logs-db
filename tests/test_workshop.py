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


NOW = dt.datetime(2026, 12, 31, 12, tzinfo=dt.UTC)


def new_item(workshop_id, published, asked):
    """A row of published_since's: published and last asked about so many hours ago."""
    ago = [(NOW - dt.timedelta(hours=hours)).isoformat() for hours in (published, asked)]
    return {"workshop_id": workshop_id, "created_at": ago[0], "checked_at": ago[1]}


def test_a_new_item_is_asked_about_every_three_hours_then_daily_then_not_here():
    day = 24
    items = [
        new_item(1, 1, 1),  # just read
        new_item(2, 2 * day, 3),
        new_item(3, 4 * day, 3),  # past three days: once a day
        new_item(4, 4 * day, 21),
        new_item(5, 13 * day, 30),
        new_item(6, 15 * day, 30),  # past two weeks: the weekly refresh has it
    ]
    assert workshop.due_new(items, NOW) == [5, 4, 2]  # the longest unchecked first


def test_new_items_are_read_from_the_highest_id_down_until_a_page_is_older():
    top = [new_item(9000 - n, 5, 1) for n in range(supabase.PAGE)]
    # No publication date, an older item, and one that was published lately but kept an older id.
    mixed = [
        {"workshop_id": 7000, "created_at": None, "checked_at": STAMP},
        new_item(6999, 500, 1),
        new_item(6998, 6, 1),
    ]
    mixed += [new_item(6000 - n, 500, 1) for n in range(supabase.PAGE - 3)]
    older = [new_item(4000 - n, 600, 1) for n in range(supabase.PAGE)]
    send = Recorder(pages=[top, mixed, older, [new_item(1, 700, 1)]])
    found = workshop.published_since(send, NOW - dt.timedelta(days=14))
    assert [row["workshop_id"] for row in found] == [*(row["workshop_id"] for row in top), 6998]
    assert len(send.calls) == 3  # nothing below the older page is read
    assert "order=workshop_id.desc" in send.calls[0][1] and "workshop_id=lt" not in send.calls[0][1]
    assert f"workshop_id=lt.{top[-1]['workshop_id']}" in send.calls[1][1]


def test_a_short_page_is_the_last():
    send = Recorder(pages=[[new_item(1, 5, 1)]])
    assert len(workshop.published_since(send, NOW - dt.timedelta(days=14))) == 1
    assert len(send.calls) == 1


@pytest.fixture
def new_items(monkeypatch):
    """Runs new-items against one page of the table. Gives the ids Steam was asked about and the rows written."""
    now = dt.datetime.now(dt.UTC)
    hours = [(now - dt.timedelta(hours=n)).isoformat() for n in (4, 30)]
    page = [
        {"workshop_id": 3, "created_at": hours[0], "checked_at": hours[0]},
        {"workshop_id": 2, "created_at": hours[1], "checked_at": now.isoformat()},
        {"workshop_id": 1, "created_at": hours[1], "checked_at": hours[1]},
    ]
    asked, written = [], []

    def request(env, method, path, body=None, prefer=None, schema=None):
        assert schema == "mods"
        assert path.startswith("/rest/v1/workshop_items?")  # no other table is read or written
        if method == "GET":
            return json.dumps(page).encode()
        written.extend(body)
        return b""

    class Net:
        def __init__(self, *args):
            pass

        def steam(self, ids):
            asked.append(ids)
            return [detail(int(i), subscriptions=24) for i in ids]

    monkeypatch.setattr(workshop, "load_env", dict)
    monkeypatch.setattr(workshop.identify, "yielding", lambda units: lambda: None)
    monkeypatch.setattr(workshop.supabase, "request", request)
    monkeypatch.setattr(workshop.repos, "Net", Net)
    return asked, written


def test_a_run_writes_steams_new_count_of_the_items_due(new_items, capsys):
    asked, written = new_items
    assert workshop.load_new([]) == 0
    assert asked == [["1", "3"]]
    assert [(row["workshop_id"], row["subscriptions"]) for row in written] == [(1, 24), (3, 24)]
    assert "RESULT new-items ok items=3 due=2 asked=2 found=2" in capsys.readouterr().out


def test_a_dry_run_of_new_items_asks_and_writes_nothing(new_items, capsys):
    asked, written = new_items
    assert workshop.load_new([], dry_run=True) == 0
    assert (asked, written) == ([], [])
    assert "RESULT new-items dry-run items=3 due=2" in capsys.readouterr().out


def test_a_run_steam_stops_answering_says_so_and_fails(new_items, monkeypatch, capsys):
    def steam(self, ids):
        raise workshop.GiveUp("Steam's item details: still failing")

    monkeypatch.setattr(workshop.repos.Net, "steam", steam)
    assert workshop.load_new([]) == 1
    assert "RESULT new-items stopped items=3 due=2 asked=0" in capsys.readouterr().out
