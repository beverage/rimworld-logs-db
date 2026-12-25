"""Reading an item's co-creators off each account's list of files."""

import datetime as dt

import pytest
from test_workshop import Recorder

from rimworld_logs_db import co_creators, steamapi, supabase
from rimworld_logs_db.common import GiveUp


def item(workshop_id, creator, co=None):
    return {"workshop_id": workshop_id, "creator": creator, "co_creators": co}


def run(items, answers, accounts=None):
    """The rows written when each account answers with (ids, whole), and the counts."""
    send, counts = Recorder(), {"asked": 0, "none": 0, "short": 0, "items": 0}
    credits = co_creators.Credits(items)
    try:
        co_creators.fill(send, lambda a: answers[a], credits, accounts or credits.accounts(), counts)
    finally:
        run.rows = {row["workshop_id"]: row["co_creators"] for call in send.calls for row in call[2]}
    assert all(set(row) == {"workshop_id", "co_creators"} for call in send.calls for row in call[2])
    return run.rows, counts


def test_an_item_someone_else_owns_has_the_account_as_co_creator():
    rows, counts = run(
        [item(1, "30"), item(2, "20"), item(3, "10")], {"10": ({1, 3}, True), "20": ({1, 2}, True), "30": ({1}, True)}
    )
    assert rows == {1: ["10", "20"]}
    assert counts == {"asked": 3, "none": 0, "short": 0, "items": 1}


def test_what_is_stored_already_is_not_written_again():
    assert run([item(1, "30", ["10"]), item(3, "10")], {"10": ({1, 3}, True), "30": ({1}, True)})[0] == {}


def test_a_credit_steam_no_longer_gives_is_taken_away_and_leaves_an_empty_list():
    assert run([item(1, "30", ["10"]), item(3, "10")], {"10": ({3}, True), "30": ({1}, True)})[0] == {1: []}


@pytest.mark.parametrize("answer", [(set(), True), ({3}, False)])
def test_an_empty_or_short_list_takes_no_credit_away(answer):
    rows, counts = run([item(1, "30", ["10"]), item(3, "10")], {"10": answer, "30": ({1}, True)})
    assert rows == {}
    assert counts["none"] + counts["short"] == 1


def test_a_known_co_creator_that_owns_nothing_is_asked_too():
    credits = co_creators.Credits([item(1, "30", ["10"]), item(2, None)])
    assert credits.accounts() == ["10", "30"]


def test_the_accounts_with_the_most_subscribers_are_asked_first():
    items = [item(1, "10") | {"subscriptions": 5}, item(2, "20") | {"subscriptions": None}]
    items += [item(3, "30", ["40"]) | {"subscriptions": 4}, item(4, "30") | {"subscriptions": 4}]
    assert co_creators.Credits(items).accounts() == ["30", "10", "20", "40"]


def test_an_item_handed_over_to_its_co_creator_no_longer_lists_it():
    assert run([item(1, "10", ["10", "20"])], {"10": ({1}, True), "20": ({1}, True)})[0] == {1: ["20"]}


def test_a_file_the_table_has_no_row_for_makes_none():
    assert run([item(1, "30")], {"30": ({1, 99}, True)})[0] == {}


def test_a_run_that_stops_writes_what_it_learned():
    def ask(account):
        if account == "20":
            raise GiveUp("no")
        return {1}, True

    send, counts = Recorder(), {"asked": 0, "none": 0, "short": 0, "items": 0}
    with pytest.raises(GiveUp):
        co_creators.fill(send, ask, co_creators.Credits([item(1, "30")]), ["10", "20"], counts)
    assert send.calls == [
        (
            "POST",
            "/rest/v1/workshop_items?on_conflict=workshop_id",
            [{"workshop_id": 1, "co_creators": ["10"]}],
            supabase.UPSERT,
        )
    ]


def test_seven_days_ask_every_account_once():
    accounts = [str(76561197960265728 + n) for n in range(100)]
    asked = [a for n in range(7) for a in co_creators.todays(accounts, dt.date(2026, 12, 25) + dt.timedelta(n))]
    assert sorted(asked) == accounts


def test_files_reads_every_page_and_says_when_the_list_came_short(monkeypatch):
    pages = {1: range(500), 2: range(500, 1000), 3: range(1000, 1139)}
    asked = []

    def get(path, params, key, what, hollow, pause):
        asked.append((params["page"], params["numperpage"], params["ids_only"], key))
        ids = pages.get(params["page"], ())
        answer = {"total": 1139, "publishedfiledetails": [{"publishedfileid": str(i)} for i in ids]}
        assert hollow(answer) is None and hollow({})
        return answer

    monkeypatch.setattr(steamapi, "get", get)
    assert co_creators.files("k", "10") == (set(range(1139)), True)
    assert asked == [(1, 500, 1, "k"), (2, 500, 1, "k"), (3, 500, 1, "k")]
    pages[2] = range(500, 990)
    assert co_creators.files("k", "10")[1] is False


def test_an_account_with_no_files_answers_with_no_list(monkeypatch):
    monkeypatch.setattr(steamapi, "get", lambda *a: {"total": 0, "startindex": 1})
    assert co_creators.files("k", "10") == (set(), True)


def test_without_a_key_nothing_is_read(monkeypatch, capsys):
    monkeypatch.setattr(co_creators, "load_env", dict)
    monkeypatch.setattr(supabase, "request", lambda *a, **k: pytest.fail("asked the database"))
    assert co_creators.load() == 0
    assert "skipped reason=no-key" in capsys.readouterr().out
