"""Turning a page of GitHub's gist list into index rows, and a listing that is cut short."""

import datetime as dt
from types import SimpleNamespace

import pytest

from rimworld_logs_db import listing
from rimworld_logs_db.common import GiveUp, week_of

GIST = {
    "id": "a" * 32,
    "created_at": "2026-09-29T10:00:00Z",
    "description": "Rimworld output log published using HugsLib",
    "files": {"output_log.txt": {"size": 10, "raw_url": "https://raw.test/a"}},
}


@pytest.mark.parametrize(
    ("timestamp", "week"),
    [("2025-12-29T00:00:00Z", "2026-W01"), ("2025-07-11T12:00:00Z", "2025-W28")],
)
def test_week_is_the_iso_week_even_across_a_year_boundary(timestamp, week):
    assert week_of(timestamp) == week


@pytest.mark.parametrize(
    ("description", "uploader"),
    [
        ("Rimworld output log published using HugsLib Standalone Log Publisher", "standalone"),
        ("Rimworld output log published using HugsLib", "hugslib"),
        (None, "other"),
    ],
)
def test_uploader_is_read_from_the_gist_description(description, uploader):
    assert listing.uploader_of(description) == uploader


def test_the_log_is_output_log_txt_when_a_gist_has_several_files():
    gist = {"files": {"a.txt": {"size": 5}, "output_log.txt": {"size": 1}}}
    assert listing.log_file(gist)["size"] == 1


def test_a_gist_with_no_files_has_no_log():
    assert listing.log_file({"files": {}}) is None


def test_a_page_is_indexed_once(con):
    assert listing.add_page(con, [GIST], "2026-01-01T00:00:00Z") == (1, 0)
    assert listing.add_page(con, [GIST], "2026-01-01T00:00:00Z") == (0, 1)
    row = con.execute("SELECT week, size, uploader, state FROM gists").fetchone()
    assert row == ("2026-W40", 10, "hugslib", "pending")


def test_uploads_older_than_the_cutoff_are_skipped(con):
    assert listing.add_page(con, [GIST], "2026-10-01T00:00:00Z") == (0, 0)


def test_a_gist_on_the_removed_list_is_not_indexed(con):
    con.execute("INSERT INTO removed (id, removed_at) VALUES (?, '2026-11-19T00:00:00Z')", (GIST["id"],))
    assert listing.add_page(con, [GIST], "2026-01-01T00:00:00Z") == (0, 1)
    assert con.execute("SELECT COUNT(*) FROM gists").fetchone()[0] == 0


@pytest.fixture
def github(monkeypatch):
    """A stand-in for GitHub's gist list: 100 uploads a page, newest first.

    `upload(n)` adds n uploads, a minute apart. `fail[page]` is raised the next
    time that page is asked for, once. `asked` holds the pages asked for.
    """
    state = SimpleNamespace(gists=[], fail={}, asked=[])

    def upload(count: int) -> None:
        for number in range(len(state.gists), len(state.gists) + count):
            uploaded = dt.datetime(2026, 9, 1) + dt.timedelta(minutes=number)
            state.gists.append(GIST | {"id": f"{number:032x}", "created_at": f"{uploaded.isoformat()}Z"})

    def api_get(path: str, token: str | None):
        page = int(path.rsplit("=", 1)[1])
        state.asked.append(page)
        if page in state.fail:
            raise state.fail.pop(page)
        return state.gists[::-1][(page - 1) * 100 : page * 100], {}

    state.upload = upload
    monkeypatch.setattr(listing, "api_get", api_get)
    monkeypatch.setattr(listing, "github_token", lambda: "test-token")
    return state


def list_uploads(data, **options) -> int:
    return listing.index(data, "2026-01-01", no_supabase=True, **options)


def indexed(con) -> int:
    return con.execute("SELECT COUNT(*) FROM gists").fetchone()[0]


@pytest.mark.parametrize("cut", [GiveUp("page 2: HTTP 502"), KeyboardInterrupt()], ids=["failed", "interrupted"])
def test_a_new_listing_cut_short_is_finished_by_the_next_one(data, con, github, capsys, cut):
    github.upload(100)
    assert list_uploads(data, new_only=True) == 0
    github.upload(250)
    github.fail[2] = cut
    assert list_uploads(data, new_only=True) == 1
    assert list_uploads(data, new_only=True) == 0
    assert indexed(con) == 350
    _, cut_short, second = capsys.readouterr().out.splitlines()
    assert cut_short.endswith("pages=1 last_page=1 new=0 known=0")
    assert second == "RESULT index ok pages=4 last_page=4 new=250 known=100 total=350"


def test_a_new_listing_stops_at_the_first_page_with_nothing_new(data, con, github):
    github.upload(500)
    assert list_uploads(data) == 0
    github.upload(150)
    github.asked.clear()
    assert list_uploads(data, new_only=True) == 0
    assert github.asked == [1, 2, 3]
    assert indexed(con) == 650


def test_a_new_listing_stopped_by_its_page_limit_saves_nothing(data, con, github, capsys):
    github.upload(100)
    assert list_uploads(data) == 0
    github.upload(250)
    assert list_uploads(data, new_only=True, max_pages=1) == 1
    assert "RESULT index incomplete" in capsys.readouterr().out
    assert indexed(con) == 100


def test_a_full_listing_cut_short_keeps_its_pages_and_resumes_at_a_page(data, con, github):
    github.upload(350)
    github.fail[3] = GiveUp("page 3: HTTP 502")
    assert list_uploads(data) == 1
    assert indexed(con) == 200
    github.asked.clear()
    assert list_uploads(data, start_page=3) == 0
    assert github.asked == [3, 4, 5]
    assert indexed(con) == 350
