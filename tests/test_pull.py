"""Reading the whole Workshop: the list, the About.xml files and the file lists."""

import base64
import gzip
import http.client
import json
import sys
import urllib.parse
from collections import Counter
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from test_workshop import Recorder

from rimworld_logs_db import bucket, pull, settings
from rimworld_logs_db.common import ConfigError, GiveUp, UploadError

READER = [sys.executable, str(Path(__file__).with_name("fake_reader.py"))]
STAMP = "2026-12-21T12:00:00Z"


def detail(workshop_id, **more):
    return {
        "result": 1,
        "publishedfileid": str(workshop_id),
        "consumer_appid": 294100,
        "creator": "76561198000000001",
        "title": f"Mod {workshop_id}",
        "file_description": "Source: https://github.com/someone/somemod",
        "preview_url": f"https://images.steamusercontent.com/ugc/{workshop_id}/",
        "subscriptions": 7,
        "maybe_inappropriate_sex": False,
        "maybe_inappropriate_violence": False,
        "time_created": 1700000000,
        "time_updated": 1700000001,
        "hcontent_file": f"9{workshop_id}",
        "file_size": "10",
        "banned": False,
        "tags": [{"tag": "Mod", "display_name": "Mod"}, {"tag": "1.6", "display_name": "1.6"}],
        **more,
    }


@pytest.fixture
def steam(monkeypatch):
    """Answers the Workshop's list with these pages in turn, and records what was asked."""

    def script(*answers):
        asked = []

        def get(path, params, key, what, hollow):
            asked.append(params["cursor"])
            answer = answers[len(asked) - 1]
            wrong = hollow(answer)
            if wrong:
                raise GiveUp(wrong)
            return answer

        monkeypatch.setattr(pull.steamapi, "get", get)
        return asked

    return script


def page(cursor, *details, total=3):
    return {"total": total, "publishedfiledetails": list(details), "next_cursor": cursor}


def test_the_walk_follows_the_cursor_to_the_end_and_makes_the_rows_workshop_makes(steam):
    asked = steam(page("b", detail(1), detail(2)), page("c", detail(3)), page("c"))
    stored = []
    rows = pull.list_items("KEY", lambda: None, stored.append)
    assert asked == ["*", "b", "c"]
    assert [len(batch) for batch in stored] == [2, 1]
    assert sorted(rows) == [1, 2, 3]
    assert rows[1]["app_id"] == 294100
    assert rows[1]["hcontent"] == "91"
    assert rows[1]["tags"] == ["Mod", "1.6"]
    assert rows[1]["source_links"] == ["https://github.com/someone/somemod"]
    assert rows[1]["description"] == "Source: https://github.com/someone/somemod"
    assert rows[1]["preview_url"] == "https://images.steamusercontent.com/ugc/1/"
    assert rows[1]["subscriptions"] == 7


@pytest.mark.parametrize("field", ["file_description", "preview_url", "subscriptions"])
def test_a_list_without_a_field_the_page_shows_stops_before_anything_is_stored(steam, field):
    bare = [detail(1), detail(2)]
    for item in bare:
        del item[field]
    steam(page("b", *bare, total=2), page("b", total=2))
    stored = []
    with pytest.raises(GiveUp, match=field):
        pull.list_items("KEY", lambda: None, stored.append)
    assert stored == []


def test_a_later_page_without_a_field_stops_the_list_and_is_not_stored(steam):
    bare = detail(2)
    del bare["preview_url"]
    steam(page("b", detail(1), total=2), page("c", bare, total=2), page("c", total=2))
    stored = []
    with pytest.raises(GiveUp, match="preview_url after 1 items"):
        pull.list_items("KEY", lambda: None, stored.append)
    assert [[row["workshop_id"] for row in rows] for rows in stored] == [[1]]


def test_a_page_of_items_hidden_meanwhile_does_not_stop_the_list(steam):
    hidden = {"publishedfileid": "2", "result": 9}
    steam(page("b", detail(1), total=2), page("c", hidden, total=2), page("c", total=2))
    stored = []
    rows = pull.list_items("KEY", lambda: None, stored.append)
    assert [len(batch) for batch in stored] == [1, 1]
    assert rows[2].keys() == {"workshop_id", "result", "checked_at"}


def test_one_item_without_a_picture_does_not_stop_the_list(steam):
    bare = detail(1)
    del bare["preview_url"]
    steam(page("b", bare, detail(2), total=2), page("b", total=2))
    assert pull.list_items("KEY", lambda: None, lambda rows: None)[1]["preview_url"] is None


def test_text_postgres_refuses_is_cleaned_out_of_the_list(steam):
    odd = detail(1, title="Cut \ud83d\0", tags=[{"tag": "Mod\0"}], file_description="https://github.com/a/b\0")
    steam(page("b", odd, total=1), page("b", total=1))
    row = pull.list_items("KEY", lambda: None, lambda rows: None)[1]
    assert (row["title"], row["tags"], row["source_links"]) == ("Cut ", ["Mod"], ["https://github.com/a/b"])


def child(workshop_id):
    return {"publishedfileid": str(workshop_id), "sortorder": 0, "file_type": 0}


@pytest.mark.parametrize(
    "said, kept",
    [
        ({"num_children": 2, "children": [child(20), child(10)]}, [20, 10]),
        ({"num_children": 2, "children": [child(20), child(20)]}, [20]),
        ({"num_children": 0}, []),
        ({"num_children": 0, "children": []}, []),
        ({}, None),
        ({"num_children": 3, "children": [child(20)]}, None),
        ({"num_children": 3}, None),
        ({"num_children": 2, "children": [child(20), {"sortorder": 1, "file_type": 0}]}, None),
    ],
)
def test_the_list_gives_required_items_and_tells_none_from_not_said(steam, said, kept):
    steam(page("b", detail(1, **said), total=1), page("b", total=1))
    assert pull.list_items("KEY", lambda: None, lambda rows: None)[1]["required_items"] == kept


@pytest.mark.parametrize(
    "said, kept",
    [
        ({"content_descriptorids": [1, 3, 4, 5], "maybe_inappropriate_sex": True}, [1, 3, 4, 5]),
        ({"content_descriptorids": [5, 5]}, [5]),
        ({"content_descriptorids": []}, []),
        ({}, []),
        ({"maybe_inappropriate_sex": True}, None),
        ({"maybe_inappropriate_violence": True}, None),
        ({"content_descriptorids": [], "maybe_inappropriate_sex": True}, None),
    ],
)
def test_the_list_gives_steams_marks_and_never_takes_a_flagged_item_for_a_clean_one(steam, said, kept):
    steam(page("b", detail(1, **said), total=1), page("b", total=1))
    assert pull.list_items("KEY", lambda: None, lambda rows: None)[1]["content_descriptors"] == kept


@pytest.mark.parametrize("flag", pull.FLAGS)
def test_marks_are_unknown_when_steam_leaves_out_a_flag_too(steam, flag):
    bare = detail(1)
    del bare[flag]
    steam(page("b", bare, total=1), page("b", total=1))
    assert pull.list_items("KEY", lambda: None, lambda rows: None)[1]["content_descriptors"] is None


def test_the_daily_lookup_leaves_the_columns_only_the_list_fills_alone():
    row = pull.workshop.item_row({**detail(1), "consumer_app_id": 294100}, STAMP)
    assert not set(pull.workshop.LISTED) & row.keys()


def test_the_walk_asks_for_required_items(monkeypatch):
    asked = []
    monkeypatch.setattr(pull.steamapi, "get", lambda path, params, *rest: asked.append(params) or page(None, total=0))
    list(pull.walk("KEY", lambda: None))
    assert asked[0]["return_children"] == "true"


@pytest.mark.parametrize(
    "answers",
    [
        [page("b", detail(1)), page("c")],
        [page(None, detail(1))],
        [{"publishedfiledetails": []}],
    ],
)
def test_a_list_that_ends_early_is_a_stop_and_not_a_small_workshop(steam, answers):
    steam(*answers)
    with pytest.raises(GiveUp):
        pull.list_items("KEY", lambda: None, lambda rows: None)


def read(items, store, wait=lambda: None):
    counts = Counter()
    with pull.Reader(READER) as reader:
        pull.read_items(reader, items, wait, store, counts)
    return counts


def test_items_are_read_in_batches_with_a_wait_before_each_and_stored_a_part_at_a_time(monkeypatch):
    monkeypatch.setattr(pull, "CHUNK", 4)
    monkeypatch.setattr(pull, "PART", 8)
    stored, waits = [], []
    counts = read([(n, "7") for n in range(100, 118)], lambda part: stored.append(len(part)), lambda: waits.append(1))
    assert stored == [8, 8, 2]
    assert len(waits) == 5
    assert counts == {"read": 18, "failed": 0, "files": 36}


def test_an_item_steam_does_not_serve_is_noted_and_one_that_failed_is_left_due():
    stored = []
    counts = read([(1, "7"), (2, "7"), (404, "8"), (500, "7")], stored.extend)
    assert sorted(a["id"] for a in stored) == ["1", "2", "404"]
    assert (counts["read"], counts["failed"], counts["error: HTTP 404"], counts["error: HTTP 500"]) == (2, 2, 1, 1)
    refused = next(a for a in stored if a["error"])
    assert pull.about_row(refused, STAMP) == {
        "about_hcontent": "8",
        "about_read_at": STAMP,
        "about_parse": "refused",
    }
    assert set(pull.files_table(stored).column("workshop_id").to_pylist()) == {1, 2}


def test_an_item_steam_was_too_busy_for_is_left_due():
    stored = []
    counts = read([(1, "7"), (2, "7"), (503, "7")], stored.extend)
    assert sorted(a["id"] for a in stored) == ["1", "2"]
    assert (counts["failed"], counts["error: no request code: Busy"]) == (1, 1)


def test_a_reader_that_stops_ends_the_run_and_keeps_what_was_read(monkeypatch):
    monkeypatch.setattr(pull, "CHUNK", 2)
    stored = []
    with pytest.raises(GiveUp, match="exit 3"):
        read([(1, "7"), (2, "7"), (86, "7"), (3, "7")], stored.extend)
    assert [a["id"] for a in stored] == ["1", "2"]


def test_most_of_a_batch_failing_stops_the_run():
    stored = []
    with pytest.raises(GiveUp, match="refused 9 of the last 12"):
        read([(404, "7")] * 9 + [(1, "7")] * 3, stored.extend)
    # Steam refusing everything says nothing about the items, so none is noted as refused.
    assert [a["error"] for a in stored] == [None] * 3


def test_a_reader_that_ends_with_a_batch_unsent_is_reported_and_not_the_broken_pipe():
    with pytest.raises(GiveUp, match="Workshop reader stopped"), pull.Reader([sys.executable, "-c", ""]) as reader:
        reader.process.wait()
        reader.read([(n, "7") for n in range(5000)])


def test_no_about_xml_stops_a_run(monkeypatch):
    long = f"<ModMetaData><packageId>{'x' * 5000}</packageId><name>Mod</name></ModMetaData>"
    answer = {"id": "1", "hcontent": "7", "files": [], "about_state": "read", "error": None}
    row = pull.about_row({**answer, "about": base64.b64encode(long.encode()).decode()}, STAMP)
    assert (row["package_id"], row["package_id_raw"], row["about_name"]) == (None, None, "Mod")

    def broken(data):
        raise RecursionError

    monkeypatch.setattr(pull.about, "parse", broken)
    assert pull.about_row({**answer, "about": ""}, STAMP)["about_parse"] == "unreadable"


def test_a_part_that_cannot_be_stored_is_not_sent_twice(monkeypatch):
    monkeypatch.setattr(pull, "PART", 1)
    tries = []

    def store(part):
        tries.append(part)
        raise UploadError("no")

    with pytest.raises(UploadError):
        read([(1, "7")], store)
    assert len(tries) == 1


def test_about_xml_becomes_columns_postgres_takes():
    with pull.Reader(READER) as reader:
        by_id = {a["id"]: a for a in reader.read([(1, "7"), (5, "8")])}
    row = pull.about_row(by_id["1"], STAMP)
    assert (row["package_id"], row["package_id_raw"]) == ("some.mod1", "Some.Mod1")
    assert (row["about_parse"], row["about_hcontent"], row["file_count"]) == ("ok", "7", 2)
    none = pull.about_row(by_id["5"], STAMP)
    assert (none["package_id"], none["about_parse"], none["file_count"]) == (None, "missing", 1)
    assert (row["dependencies_by_version"], none["dependencies_by_version"]) == ({}, {})
    assert row.keys() == none.keys()
    assert pull.text("a\0b\ud83d") == "ab"
    assert pull.text("\0") is None


def test_what_a_mod_needs_is_kept_by_game_version():
    xml = (
        "<ModMetaData><packageId>a.b</packageId>"
        "<supportedVersions><li>1.6</li><li>1.7</li></supportedVersions>"
        "<modDependencies><li><packageId>New.Lib</packageId></li></modDependencies>"
        "<modDependenciesByVersion><v1.6><li><packageId>Old.Lib</packageId></li></v1.6></modDependenciesByVersion>"
        "</ModMetaData>"
    )
    answer = {"id": "1", "hcontent": "7", "files": [], "about_state": "read", "error": None}
    row = pull.about_row({**answer, "about": base64.b64encode(xml.encode()).decode()}, STAMP)
    assert row["dependencies"] == ["new.lib", "old.lib"]
    assert row["dependencies_by_version"] == {"1.7": ["new.lib"], "1.6": ["old.lib"]}


def test_the_file_lists_go_to_the_bucket_and_then_the_rows_say_they_were_read(folder_bucket):
    send = Recorder(pages=[[{"workshop_id": 1}, {"workshop_id": 404}]])
    with pull.Reader(READER) as reader:
        answers = reader.read([(1, "7"), (5, "8"), (404, "9")])
    pull.store_live(send, bucket.r2_client({}), "stand-in", "run")(answers)
    table = pq.read_table(folder_bucket.root / "workshop_files" / "run-000.parquet")
    assert table.schema.equals(pull.FILE_SCHEMA)
    assert [(r["workshop_id"], r["path"], r["sha1"].hex()) for r in table.to_pylist()] == [
        (1, "About/About.xml", "ef" * 20),
        (1, "Defs/a.xml", "cd" * 20),
        (5, "scenario.rsc", "ab" * 20),
    ]
    (get, post, refused) = send.calls
    assert "workshop_id=in.%281%2C5%2C404%29" in get[1]
    assert [(row["workshop_id"], row["about_parse"]) for row in refused[2]] == [(404, "refused")]
    # 5 has no row any more, so none is made for it.
    assert [row["workshop_id"] for row in post[2]] == [1]
    assert post[2][0].items() >= {"package_id": "some.mod1", "about_hcontent": "7"}.items()
    assert not {"result", "checked_at"} & {column for row in post[2] + refused[2] for column in row}


def test_an_item_is_due_until_its_current_version_was_read():
    rows = [
        {"workshop_id": 1, "hcontent": "a", "about_hcontent": "a", "dependencies_by_version": None},
        {"workshop_id": 2, "hcontent": "b", "about_hcontent": "a", "dependencies_by_version": None},
        {"workshop_id": 3, "hcontent": "c", "about_hcontent": None, "dependencies_by_version": None},
    ]
    send = Recorder(pages=[rows])
    assert pull.due(send) == [(3, "c"), (2, "b")]
    asked = urllib.parse.parse_qs(urllib.parse.urlsplit(send.calls[0][1]).query)
    assert (asked["app_id"], asked["result"], asked["banned"]) == (["eq.294100"], ["eq.1"], ["is.false"])
    # Named, so a table without the column stops a run at its start.
    assert "dependencies_by_version" in asked["select"][0]


def test_mods_read_before_requirements_were_kept_by_version_are_read_again_only_when_asked():
    def row(workshop_id, now, was, needs, by_version, parse="ok"):
        return {
            "workshop_id": workshop_id,
            "hcontent": now,
            "about_hcontent": was,
            "dependencies": needs,
            "dependencies_by_version": by_version,
            "about_parse": parse,
        }

    rows = [
        row(1, "a", "a", ["x.y"], None),
        row(2, "b", "b", ["x.y"], {}),  # read since
        row(3, "c", "c", [], None),  # needs nothing
        row(4, "d", "d", ["x.y"], None, "refused"),  # Steam does not serve it
        row(5, "e", "old", ["x.y"], None),
        row(6, "f", None, None, None, None),
    ]
    assert pull.due(Recorder(pages=[rows]), requirements=True) == [(6, "f"), (5, "e"), (1, "a")]
    assert pull.due(Recorder(pages=[rows])) == [(6, "f"), (5, "e")]


def test_a_dropped_connection_or_a_server_error_is_tried_again_and_a_refusal_is_not(monkeypatch):
    monkeypatch.setattr(pull.time, "sleep", lambda seconds: None)
    script = [OSError("reset"), http.client.IncompleteRead(b""), UploadError("Supabase answered HTTP 503: x"), b"ok"]

    def send(*args):
        got = script.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    assert pull.patient(send)("GET", "/x") == b"ok"
    script[:] = [UploadError("Supabase answered HTTP 400: no column"), b"ok"]
    with pytest.raises(UploadError):
        pull.patient(send)("GET", "/x")


@pytest.fixture
def machine(monkeypatch):
    monkeypatch.setattr(pull, "load_env", lambda: {"STEAM_API_KEY": "KEY", "R2_BUCKET": "stand-in"})
    monkeypatch.setattr(pull, "reader_command", lambda env: READER)
    monkeypatch.setattr(pull.supabase, "database_mb", lambda env: 257.0)


def test_a_trial_writes_only_to_its_folder(machine, steam, monkeypatch, tmp_path, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("a trial reached Supabase or the bucket")

    monkeypatch.setattr(pull.supabase, "request", refuse)
    monkeypatch.setattr(pull.bucket, "r2_client", refuse)
    steam(
        page("b", detail(1), detail(2), detail(3), detail(4, hcontent_file="0"), detail(6, banned=True), total=5),
        page("b", total=5),
    )
    out = tmp_path / "trial"
    assert pull.pull([], sample=2, out=out) == 0
    with gzip.open(out / "items.jsonl.gz", "rt") as lines:
        assert len(lines.readlines()) == 5
    read = [json.loads(line)["workshop_id"] for line in (out / "about.jsonl").read_text().splitlines()]
    assert len(read) == 2 and set(read) <= {1, 2, 3}
    said = capsys.readouterr().out
    assert "RESULT pull-list trial listed=5 readable=3" in said
    assert "RESULT pull-read ok due=2 read=2 failed=0 files=4" in said
    with pytest.raises(ConfigError, match="not empty"):
        pull.pull([], sample=2, out=out)


def test_a_full_run_lists_asks_about_what_the_list_left_out_and_reads_what_is_due(
    machine, steam, monkeypatch, folder_bucket, capsys
):
    steam(page("b", detail(1), detail(2), total=2), page("b", total=2))
    dues = [[], [(1, "91"), (2, "92")]]
    asked, sent, named = [], [], []
    monkeypatch.setattr(pull, "due", lambda send, requirements: dues.pop(0))
    monkeypatch.setattr(pull.workshop, "checked", lambda send: {1: STAMP, 9: STAMP})
    monkeypatch.setattr(pull.workshop, "fill_items", lambda send, steam, ids, wait, counts: asked.extend(ids))
    monkeypatch.setattr(pull.creators, "load", lambda send, key, wait: named.append(key) or 0)

    def request(env, method, path, body=None, prefer=None, schema="public"):
        assert schema == "mods"
        sent.append((method, body))
        now = [{"workshop_id": n, "result": 1, "checked_at": STAMP} for n in (1, 2)]
        return json.dumps(now).encode() if method == "GET" else b""

    monkeypatch.setattr(pull.supabase, "request", request)
    assert pull.pull([]) == 0
    assert asked == [9]
    assert named == ["KEY"]
    assert [row["package_id"] for row in sent[-1][1]] == ["some.mod1", "some.mod2"]
    said = capsys.readouterr().out
    assert "RESULT pull-list ok listed=2 new=1 unseen=1" in said
    assert "RESULT pull-read ok due=2 read=2" in said


def test_a_full_run_stops_before_the_database_is_full(machine, steam, monkeypatch, capsys):
    asked = steam(page("b", detail(1), total=1), page("b", total=1))
    monkeypatch.setattr(pull.supabase, "database_mb", lambda env: 451.0)
    monkeypatch.setattr(pull, "due", lambda send, requirements: [])
    monkeypatch.setattr(pull.workshop, "checked", lambda send: {})
    assert pull.pull([]) == 1
    assert asked == []
    said = capsys.readouterr()
    assert "RESULT pull-list stopped" in said.out
    assert "451 MB, over this run's limit of 450 MB" in said.err


def test_the_size_is_looked_at_about_once_a_minute_and_stops_a_run_that_is_under_way(monkeypatch):
    clock, sizes, waits = [0.0], [300.0, 451.0], []
    monkeypatch.setattr(pull.time, "monotonic", lambda: clock[0])
    wait = pull.with_room(lambda: waits.append(1), lambda: sizes.pop(0), 450)
    wait()
    clock[0] = 59.0
    wait()
    assert (len(waits), sizes) == (2, [451.0])
    clock[0] = 60.0
    with pytest.raises(GiveUp, match="451 MB"):
        wait()


def test_a_sample_needs_a_folder_and_the_list_needs_a_key(monkeypatch, machine):
    with pytest.raises(ConfigError, match="go together"):
        pull.pull([], sample=5)
    monkeypatch.setattr(pull, "load_env", dict)
    with pytest.raises(ConfigError, match="needs a Steam key"):
        pull.pull([])


def test_the_reader_is_found_or_named_as_missing(tmp_path):
    dll = tmp_path / "workshop-reader.dll"
    with pytest.raises(ConfigError, match="is not built"):
        settings.reader_command({"DOTNET": "/x/dotnet", "WORKSHOP_READER": str(dll)})
    dll.touch()
    assert settings.reader_command({"DOTNET": "/x/dotnet", "WORKSHOP_READER": str(dll)}) == ["/x/dotnet", str(dll)]
