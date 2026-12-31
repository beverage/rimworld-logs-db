"""Keeping the removed list in Supabase in step with the index."""

import gzip
import io
import urllib.error

import pytest

from rimworld_logs_db import listing, supabase
from rimworld_logs_db.common import ConfigError, UploadError

ENV = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_SECRET_KEY": "SECRET"}
REMOVED_AT = "2026-11-19T00:00:00Z"


def removed_rows(*gist_ids: str) -> dict[str, dict]:
    """Rows of the `removed_logs` table, as another machine's removals would leave them."""
    return {gist_id: {"id": gist_id, "sha256": f"hash-of-{gist_id}", "removed_at": REMOVED_AT} for gist_id in gist_ids}


def remove_here(con, count: int) -> None:
    """Put `count` logs on the local removed list, r0000 upwards, as `remove --no-supabase` leaves them."""
    rows = [(f"r{number:04d}", REMOVED_AT, f"hash-{number}") for number in range(count)]
    con.executemany("INSERT INTO removed (id, removed_at, sha256) VALUES (?, ?, ?)", rows)
    con.commit()


def test_removals_are_sent_in_batches(con, data, fake_supabase):
    remove_here(con, 502)
    assert supabase.sync_removed(con, fake_supabase.env, data) == (0, 502)
    assert [len(rows) for _, _, rows in fake_supabase.posts] == [500, 2]


def test_the_upsert_carries_the_key_on_the_apikey_header(con, data, fake_supabase):
    remove_here(con, 1)
    supabase.sync_removed(con, fake_supabase.env, data)
    path, headers, _ = fake_supabase.posts[0]
    assert path == "/rest/v1/removed_logs?on_conflict=id"
    assert headers["apikey"] == "test-key"
    assert headers["prefer"] == supabase.UPSERT
    assert "authorization" not in headers


def test_every_request_names_the_public_schema(con, data, fake_supabase):
    # The fake answers a request without the profile headers from another schema, as the project does.
    remove_here(con, 1)
    assert supabase.sync_removed(con, fake_supabase.env, data) == (0, 1)
    assert fake_supabase.posts[0][1]["content-profile"] == "public"
    assert fake_supabase.posts[0][1]["accept-profile"] == "public"


def test_a_missing_table_is_a_configuration_error(con, data, fake_supabase):
    remove_here(con, 1)
    message = "Could not find the table 'public.removed_logs' in the schema cache"
    fake_supabase.reply = (404, ('{"code":"PGRST205","message":"' + message + '"}').encode("utf-8"))
    with pytest.raises(ConfigError, match="supabase-schema.sql") as raised:
        supabase.sync_removed(con, fake_supabase.env, data)
    assert message in str(raised.value)


def test_a_refused_batch_is_sent_the_next_time(con, data, fake_supabase):
    remove_here(con, 3)
    fake_supabase.reply = (500, b"boom")
    with pytest.raises(UploadError, match="HTTP 500"):
        supabase.sync_removed(con, fake_supabase.env, data)
    fake_supabase.reply = None
    assert supabase.sync_removed(con, fake_supabase.env, data) == (0, 3)


def test_the_removed_list_is_read_in_pages(fake_supabase):
    fake_supabase.removed.update(removed_rows(*(f"{number:032x}" for number in range(1005))))
    assert len(supabase.remote_removed(fake_supabase.env)) == 1005
    assert len(fake_supabase.gets) == 2


def test_a_removal_made_here_is_sent_up_once(con, data, fake_supabase):
    con.execute("INSERT INTO removed (id, removed_at, sha256) VALUES (?, ?, 'the-hash')", ("a" * 32, REMOVED_AT))
    con.commit()
    assert supabase.sync_removed(con, fake_supabase.env, data) == (0, 1)
    assert fake_supabase.removed["a" * 32] == {"id": "a" * 32, "removed_at": REMOVED_AT, "sha256": "the-hash"}
    assert supabase.sync_removed(con, fake_supabase.env, data) == (0, 0)


def test_an_index_built_from_nothing_learns_every_removal(con, data, fake_supabase):
    fake_supabase.removed.update(removed_rows(*(letter * 32 for letter in "abcdef")))
    assert supabase.sync_removed(con, fake_supabase.env, data) == (6, 0)
    assert con.execute("SELECT sha256 FROM removed WHERE id = ?", ("c" * 32,)).fetchone() == (f"hash-of-{'c' * 32}",)


def test_a_learned_removal_is_refused_by_the_listing(con, data, fake_supabase):
    fake_supabase.removed.update(removed_rows("a" * 32))
    supabase.sync_removed(con, fake_supabase.env, data)
    gist = {"id": "a" * 32, "created_at": "2026-09-29T10:00:00Z", "description": None}
    assert listing.add_gist(con, gist, {"size": 10, "raw_url": "https://raw.test/a"}) == 0


def test_a_learned_removal_drops_a_log_already_downloaded(con, data, stage_log, fake_supabase):
    staged = stage_log("c" * 32, "2026-09-29T10:00:00Z", b"a log removed on another machine")
    fake_supabase.removed.update(removed_rows("c" * 32))
    assert supabase.sync_removed(con, fake_supabase.env, data) == (1, 0)
    assert con.execute("SELECT state FROM gists WHERE id = ?", ("c" * 32,)).fetchone() == ("removed",)
    assert not staged.exists()


class Served(io.BytesIO):
    """A response with this body, packed when asked."""

    def __init__(self, body: bytes, packed: bool = False):
        super().__init__(gzip.compress(body) if packed else body)
        self.headers = {"Content-Encoding": "gzip"} if packed else {}


def test_answers_are_asked_for_packed_and_read_either_way(monkeypatch):
    asked, answers = [], [Served(b'[{"id": 1}]', packed=True), Served(b'[{"id": 1}]')]
    monkeypatch.setattr(supabase.urllib.request, "urlopen", lambda call, timeout: asked.append(call) or answers.pop(0))
    for _ in range(2):
        assert supabase.request(ENV, "GET", "/rest/v1/x") == b'[{"id": 1}]'
    assert asked[0].get_header("Accept-encoding") == "gzip"


def test_a_packed_answer_cut_short_is_an_error_that_says_so(monkeypatch):
    cut = Served(b"")
    cut.headers = {"Content-Encoding": "gzip"}
    cut.write(gzip.compress(b"[1, 2, 3]" * 99)[:-12])
    cut.seek(0)
    monkeypatch.setattr(supabase.urllib.request, "urlopen", lambda call, timeout: cut)
    with pytest.raises(UploadError, match="cut short"):
        supabase.request(ENV, "GET", "/rest/v1/x")


def test_why_a_request_was_refused_is_read_packed_too(monkeypatch):
    def refuse(call, timeout):
        why = gzip.compress(b'{"code":"PGRST205","message":"no such table"}')
        raise urllib.error.HTTPError(call.full_url, 404, "no", {"Content-Encoding": "gzip"}, io.BytesIO(why))

    monkeypatch.setattr(supabase.urllib.request, "urlopen", refuse)
    with pytest.raises(ConfigError, match="no such table"):
        supabase.request(ENV, "GET", "/rest/v1/x")


def test_a_refusal_that_does_not_unpack_still_says_its_status(monkeypatch):
    def refuse(call, timeout):
        raise urllib.error.HTTPError(call.full_url, 502, "no", {"Content-Encoding": "gzip"}, io.BytesIO(b"<html>"))

    monkeypatch.setattr(supabase.urllib.request, "urlopen", refuse)
    with pytest.raises(UploadError, match="HTTP 502"):  # pull.patient() tries again by this
        supabase.request(ENV, "GET", "/rest/v1/x")


def test_the_databases_size_comes_from_the_metrics(monkeypatch):
    metrics = [
        b"# HELP pg_database_size_mb Disk space used by the database\n"
        b'pg_database_size_mb{service_type="postgresql"} 257.4\nother_mb 900\n',
        b"other_mb 900\n",
    ]
    monkeypatch.setattr(supabase.urllib.request, "urlopen", lambda call, timeout: io.BytesIO(metrics.pop(0)))
    assert supabase.database_mb(ENV) == 257.4
    with pytest.raises(UploadError, match="do not say how big"):
        supabase.database_mb(ENV)


def test_a_refused_look_at_the_metrics_does_not_print_the_key(monkeypatch):
    def refuse(call, timeout):
        raise urllib.error.HTTPError(call.full_url, 401, "no", {}, None)

    monkeypatch.setattr(supabase.urllib.request, "urlopen", refuse)
    with pytest.raises(UploadError, match="HTTP 401") as stopped:
        supabase.database_mb(ENV)
    assert "SECRET" not in str(stopped.value)
