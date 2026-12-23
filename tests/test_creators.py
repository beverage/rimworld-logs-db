"""Naming the creators of the logs' Workshop items."""

import datetime as dt
import io
import json
import urllib.error

import pytest
from test_workshop import Recorder

from rimworld_logs_db import creators, settings, steamapi, supabase, workshop
from rimworld_logs_db.common import ConfigError, GiveUp

NOW = dt.datetime(2026, 12, 21, 12, tzinfo=dt.UTC)
CHECKED = "2026-12-20T00:30:00+00:00"


def item(workshop_id, creator, name_checked_at=None, result=1):
    return {
        "workshop_id": workshop_id,
        "result": result,
        "checked_at": CHECKED,
        "creator": creator,
        "name_checked_at": name_checked_at,
    }


def ago(days):
    return (NOW - dt.timedelta(days=days)).isoformat()


def zero():
    return {"asked": 0, "named": 0, "no_name": 0, "items": 0}


def test_an_account_is_due_when_an_item_has_no_check_or_the_oldest_check_is_over_a_week_old():
    items = [
        item(1, "fresh", ago(2)),
        item(2, "stale", ago(8)),
        item(3, "staler", ago(20)),
        item(4, "new"),
        item(5, "known", ago(2)),
        item(6, "known"),
    ]
    due = creators.due(items, NOW)
    assert due == ["known", "new", "staler", "stale"]


def posts(send):
    return [call for call in send.calls if call[0] == "POST"]


def test_a_name_goes_to_every_item_of_the_account_with_the_columns_an_upsert_needs():
    send, counts = Recorder(pages=[[item(1, "A"), item(2, "A", result=9)]]), zero()
    creators.fill(send, lambda ids: {"A": "Mehni"}, ["A"], lambda: None, counts)
    ((_, path, body, prefer),) = posts(send)
    assert path == "/rest/v1/log_items?on_conflict=workshop_id"
    assert "merge-duplicates" in prefer
    stamps = {row.pop("name_checked_at") for row in body}
    assert len(stamps) == 1
    assert body == [
        {"workshop_id": 1, "result": 1, "checked_at": CHECKED, "creator_name": "Mehni"},
        {"workshop_id": 2, "result": 9, "checked_at": CHECKED, "creator_name": "Mehni"},
    ]
    assert counts == {"asked": 1, "named": 1, "no_name": 0, "items": 2}


def test_the_rows_are_read_after_steam_answers_so_a_newer_check_is_kept():
    order, send = [], Recorder(pages=[[item(1, "A", result=9)]])

    def ask(ids):
        order.append(len(send.calls))
        return {"A": "Mehni"}

    creators.fill(send, ask, ["A", "B"], lambda: None, zero())
    assert order == [0]
    assert "creator=in.%28A%2CB%29" in send.calls[0][1]
    assert posts(send)[0][2][0]["result"] == 9


def test_an_account_steam_leaves_out_gets_a_check_time_and_its_name_is_not_touched():
    send, counts = Recorder(pages=[[item(1, "A")]]), zero()
    creators.fill(send, lambda ids: {}, ["A"], lambda: None, counts)
    ((_, _, body, _),) = posts(send)
    assert "creator_name" not in body[0]
    assert body[0]["name_checked_at"]
    assert counts == {"asked": 1, "named": 0, "no_name": 1, "items": 0}


def test_accounts_go_a_hundred_a_call_and_rows_in_batches_that_share_their_keys(monkeypatch):
    monkeypatch.setattr(creators, "BATCH", 60)
    pages = [[item(n, str(n)) for n in range(100)], [item(n, str(n)) for n in range(100, 150)]]
    asked, waits, send, counts = [], [], Recorder(pages=pages), zero()

    def ask(ids):
        asked.append(len(ids))
        return {i: f"n{i}" for i in ids if int(i) % 10}

    creators.fill(send, ask, [str(n) for n in range(150)], lambda: waits.append(1), counts)
    assert asked == [100, 50]
    assert len(waits) == 2
    assert counts == {"asked": 150, "named": 135, "no_name": 15, "items": 135}
    bodies = [call[2] for call in posts(send)]
    assert sum(map(len, bodies)) == 150
    assert all(len(body) <= 60 and len({tuple(row) for row in body}) == 1 for body in bodies)


def test_every_page_of_items_is_read():
    send = Recorder(pages=[[item(n, "A") for n in range(supabase.PAGE)], [item(5000, "A")]])
    assert len(creators.read_items(send)) == supabase.PAGE + 1
    assert "creator=not.is.null" in send.calls[0][1]
    assert "creator=not.is.null" in send.calls[1][1]
    assert "workshop_id=gt.999" in send.calls[1][1]


class Steam:
    """Stands in for urlopen: answers from a list, raising what is an exception."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())


def http_error(code):
    return urllib.error.HTTPError("https://api.steampowered.com/", code, "no", {}, None)


@pytest.fixture
def steam(monkeypatch):
    def install(*answers):
        fake = Steam(*answers)
        monkeypatch.setattr(steamapi.urllib.request, "urlopen", fake)
        monkeypatch.setattr(steamapi.time, "sleep", lambda seconds: None)
        return fake

    return install


def test_names_are_read_and_the_key_stays_out_of_the_url(steam):
    fake = steam(
        {
            "response": {
                "players": [
                    {"steamid": "1", "personaname": "Meh\0ni"},
                    {"steamid": "2", "personaname": ""},
                    {"steamid": "3"},
                    {"steamid": "5", "personaname": "Half\ud83d \U0001f600"},
                ]
            }
        }
    )
    assert creators.names("SECRET", ["1", "2", "3", "4"]) == {
        "1": "Mehni",
        "5": "Half \U0001f600",
    }
    assert "SECRET" not in fake.requests[0].full_url
    assert fake.requests[0].get_header("X-webapi-key") == "SECRET"


def test_a_busy_or_odd_answer_is_asked_again(steam):
    fake = steam(http_error(503), {"response": {}}, {"response": {"players": [{"steamid": "1", "personaname": "A"}]}})
    assert creators.names("SECRET", ["1"]) == {"1": "A"}
    assert len(fake.requests) == 3


def test_a_refused_key_stops_at_once_without_naming_it(steam):
    fake = steam(http_error(403))
    with pytest.raises(GiveUp) as stopped:
        creators.names("SECRET", ["1"])
    assert "SECRET" not in str(stopped.value)
    assert len(fake.requests) == 1


def test_none_of_many_accounts_is_a_failed_answer_but_none_of_a_few_is_not(steam):
    empty = {"response": {"players": []}}
    fake = steam(empty, {"response": {"players": [{"steamid": "1", "personaname": "A"}]}})
    assert creators.names("SECRET", [str(n) for n in range(creators.HOLLOW)]) == {"1": "A"}
    assert len(fake.requests) == 2
    steam(empty)
    assert creators.names("SECRET", ["1"]) == {}


def test_an_error_about_the_header_does_not_print_the_key(monkeypatch):
    monkeypatch.setattr(steamapi.time, "sleep", lambda seconds: None)

    def refuse(request, timeout):
        request.get_header("X-webapi-key").encode("latin-1")

    monkeypatch.setattr(steamapi.urllib.request, "urlopen", refuse)
    with pytest.raises(GiveUp) as stopped:
        creators.names("SECRET\u201d", ["1"])
    assert "SECRET" not in str(stopped.value)
    assert "UnicodeEncodeError" in str(stopped.value)


def test_without_a_key_nothing_is_read_or_written(capsys):
    send = Recorder()
    assert creators.load(send, None, lambda: None) == 0
    assert send.calls == []
    assert "RESULT creators skipped" in capsys.readouterr().out


def test_a_dry_run_counts_and_writes_nothing(capsys):
    send = Recorder(pages=[[item(1, "A"), item(2, "B")]])
    assert creators.load(send, "SECRET", lambda: None, dry_run=True) == 0
    assert [call[0] for call in send.calls] == ["GET"]
    assert "due=2" in capsys.readouterr().out


def test_a_stop_partway_reports_what_was_done(monkeypatch, capsys):
    def ask(key, ids):
        if "0" not in ids:
            raise GiveUp("Steam is busy")
        return dict.fromkeys(ids, "A")

    monkeypatch.setattr(creators, "names", ask)
    pages = [[item(n, f"{n}") for n in range(150)]]
    assert creators.load(Recorder(pages=pages), "SECRET", lambda: None) == 1
    assert "RESULT creators stopped due=150 asked=100 named=100" in capsys.readouterr().out


def test_the_key_comes_from_the_env_file_or_the_one_it_names(tmp_path):
    other = tmp_path / "env"
    assert settings.steam_key({}) is None
    assert settings.steam_key({"STEAM_API_KEY": "own", "STEAM_ENV": str(other)}) == "own"
    with pytest.raises(ConfigError, match="cannot read"):
        settings.steam_key({"STEAM_ENV": str(other)})
    other.write_text("# a comment\nSTEAM_API_KEY=theirs\n")
    assert settings.steam_key({"STEAM_ENV": str(other)}) == "theirs"
    other.write_text("STEAM_API_KEY=\n")
    with pytest.raises(ConfigError, match="STEAM_API_KEY is not set"):
        settings.steam_key({"STEAM_ENV": str(other)})


@pytest.mark.parametrize(("steam_stops", "named"), [(False, True), (True, False)])
def test_workshop_names_the_creators_after_the_items_unless_steam_stopped(monkeypatch, steam_stops, named):
    ran = []

    def fill_items(send, steam, todo, wait, counts):
        ran.append("items")
        if steam_stops:
            raise GiveUp("Steam is busy")

    row = {"package_id": "a.mod", "workshop_id": 1}
    monkeypatch.setattr(workshop, "load_env", lambda: {"STEAM_API_KEY": "SECRET"})
    monkeypatch.setattr(workshop, "pairs_dataset", lambda env: None)
    monkeypatch.setattr(workshop, "pair_rows", lambda dataset, stamp: [row])
    monkeypatch.setattr(workshop, "checked", lambda send: {})
    monkeypatch.setattr(workshop, "sentinel_ids", lambda send: set())
    monkeypatch.setattr(workshop, "push_pairs", lambda send, rows, stamp: 0)
    monkeypatch.setattr(workshop, "fill_items", fill_items)
    monkeypatch.setattr(workshop.creators, "load", lambda send, key, wait: ran.append(key) or 0)
    assert workshop.load([], 30) == int(steam_stops)
    assert ran == (["items", "SECRET"] if named else ["items"])
