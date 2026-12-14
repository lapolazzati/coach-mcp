"""Focus sessions: Mac ingest, nightly Raycast reconcile, the year grid."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

import pytest

from coach.store import focus
from coach.store.db import fetch_all, fetch_one
from tests.store_helpers import fresh_db

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    yield from fresh_db()


def rec(conn: sqlite3.Connection, ref: str = "a", **over: object) -> focus.FocusResult:
    args: dict[str, object] = {"client_ref": ref, "kind": "focus", "mode": "deepwork",
                               "started_utc": "2026-12-14T09:00:00Z", "planned_min": 90}
    args.update(over)
    return focus.record_session(conn, now=NOW, **args)  # type: ignore[arg-type]


def row(conn: sqlite3.Connection, ref: str = "a") -> dict:
    r = fetch_one(conn, "SELECT * FROM focus_session WHERE client_ref = ?", (ref,))
    assert r is not None
    return r


def audits(conn: sqlite3.Connection) -> int:
    return len(fetch_all(conn, "SELECT id FROM audit WHERE entity = 'focus_session'"))


def rc(start: str, seconds: float, blocks: int = 0) -> dict:
    return {"startDate": start, "source": "deeplink", "durationInSeconds": seconds,
            "pauseEvents": [], "blockEvents": [{}] * blocks, "snoozeEvents": []}


# --- record_session ----------------------------------------------------------


def test_create_then_replay_is_unchanged(conn):
    assert rec(conn).status == "created"
    assert rec(conn).status == "unchanged"
    r = row(conn)
    assert (r["status"], r["planned_min"], r["actual_min"], r["local_date"]) == ("planned", 90, None, "2026-12-14")
    assert audits(conn) == 1


def test_end_event_confirms_with_client_minutes_and_null_never_clears(conn):
    rec(conn, kind="writing", mode="scrittura", planned_min=25)
    res = rec(conn, kind="writing", mode="scrittura", planned_min=None, actual_min=23, words=412,
              ended_utc="2026-12-14T09:23:00Z")
    assert res.status == "updated"
    r = row(conn)
    assert (r["planned_min"], r["actual_min"], r["actual_source"], r["status"], r["words"]) == (25, 23, "client",
                                                                                               "confirmed", 412)
    assert audits(conn) == 2


@pytest.mark.parametrize("field,value", [("kind", "writing"), ("mode", "inbox"),
                                         ("started_utc", "2026-12-14T09:05:00Z")])
def test_immutable_fields_conflict(conn, field, value):
    rec(conn)
    over = {field: value}
    if field == "kind":
        over["mode"] = "scrittura"
    with pytest.raises(focus.FocusConflict):
        rec(conn, **over)


@pytest.mark.parametrize("over", [
    {"started_utc": "2026-12-14T09:00:00"},          # naive
    {"started_utc": "2026-12-16T09:00:00Z"},         # > 1 day ahead
    {"started_utc": "2025-01-01T09:00:00Z"},         # > 400 days back
    {"mode": "unknown"}, {"mode": "party"}, {"kind": "nap"},
    {"kind": "writing", "mode": "deepwork"},
    {"client_ref": ""}, {"client_ref": "raycast:x"}, {"client_ref": "x" * 201},
    {"planned_min": -1}, {"planned_min": 1441}, {"words": -3},
    {"ended_utc": "2026-12-14T08:00:00Z"},
])
def test_rejects_bad_input(conn, over):
    with pytest.raises(ValueError):
        rec(conn, **over)
    assert fetch_all(conn, "SELECT * FROM focus_session") == []


def test_local_date_is_rome_day(conn):
    rec(conn, "late", started_utc="2026-12-13T23:30:00Z")       # 00:30 CET on the 14th
    assert row(conn, "late")["local_date"] == "2026-12-14"
    rec(conn, "summer", started_utc="2026-07-01T22:30:00+00:00")  # 00:30 CEST on 2 July
    assert row(conn, "summer")["local_date"] == "2026-07-02"


def test_offset_timestamp_normalised_to_utc(conn):
    rec(conn, started_utc="2026-12-14T10:00:00+01:00")
    assert row(conn)["started_utc"] == "2026-12-14T09:00:00Z"
    assert rec(conn, started_utc="2026-12-14T09:00:00Z").status == "unchanged"


# --- reconcile_raycast --------------------------------------------------------


def test_reconcile_matches_nearest_and_sets_actual(conn):
    rec(conn, "a", started_utc="2026-12-13T09:00:00Z")
    rec(conn, "b", started_utc="2026-12-13T09:03:00Z", mode="inbox", planned_min=30)
    res = focus.reconcile_raycast(conn, [rc("2026-12-13T09:02:10.500Z", 1500, blocks=3)],
                                  since="2026-12-07T00:00:00Z", now=NOW)
    assert (res.matched, res.inserted, res.aborted) == (1, 0, 1)   # b matched (50s away), a aborted
    b, a = row(conn, "b"), row(conn, "a")
    assert (b["actual_min"], b["actual_source"], b["status"], b["blocks"]) == (25, "raycast", "confirmed", 3)
    assert b["raycast_start_utc"] == "2026-12-13T09:02:10.500Z"
    assert (a["status"], a["actual_min"]) == ("aborted", 0)


def test_reconcile_is_idempotent_and_raycast_wins_over_client(conn):
    rec(conn, kind="writing", mode="scrittura", started_utc="2026-12-13T09:00:00Z", planned_min=25)
    sessions = [rc("2026-12-13T09:00:01.000Z", 20 * 60)]
    focus.reconcile_raycast(conn, sessions, since="2026-12-07T00:00:00Z", now=NOW)
    n = audits(conn)
    again = focus.reconcile_raycast(conn, sessions, since="2026-12-07T00:00:00Z", now=NOW)
    assert (again.matched, again.unchanged, again.inserted) == (0, 1, 0)
    assert audits(conn) == n
    # a late client end event does not override Raycast minutes, but words still land
    rec(conn, kind="writing", mode="scrittura", started_utc="2026-12-13T09:00:00Z", actual_min=25, words=300)
    r = row(conn)
    assert (r["actual_min"], r["actual_source"], r["words"]) == (20, "raycast", 300)


def test_unmatched_raycast_session_inserted_as_unknown_and_short_ones_skipped(conn):
    res = focus.reconcile_raycast(conn, [rc("2026-12-12T15:00:00.000Z", 45 * 60), rc("2026-12-12T18:00:00.000Z", 20)],
                                  since="2026-12-07T00:00:00Z", now=NOW)
    assert (res.inserted, res.skipped) == (1, 1)
    r = row(conn, "raycast:2026-12-12T15:00:00.000Z")
    assert (r["mode"], r["source"], r["actual_min"], r["status"]) == ("unknown", "raycast-history", 45, "confirmed")
    assert focus.reconcile_raycast(conn, [rc("2026-12-12T15:00:00.000Z", 45 * 60)],
                                   since="2026-12-07T00:00:00Z", now=NOW).inserted == 0


def test_duration_capped_by_next_start_and_max(conn):
    sessions = [rc("2026-12-12T08:00:00.000Z", 3 * 3600), rc("2026-12-12T09:00:00.000Z", 10 * 3600)]
    focus.reconcile_raycast(conn, sessions, since="2026-12-07T00:00:00Z", now=NOW)
    assert row(conn, "raycast:2026-12-12T08:00:00.000Z")["actual_min"] == 60
    assert row(conn, "raycast:2026-12-12T09:00:00.000Z")["actual_min"] == focus.MAX_SESSION_MIN


def test_recent_and_client_confirmed_rows_not_aborted(conn):
    rec(conn, "recent", started_utc="2026-12-14T09:00:00Z")                          # < 24h old
    rec(conn, "done", kind="writing", mode="scrittura", started_utc="2026-12-12T09:00:00Z", actual_min=25)
    rec(conn, "before", started_utc="2026-12-01T09:00:00Z")                          # before `since`
    res = focus.reconcile_raycast(conn, [], since="2026-12-07T00:00:00Z", now=NOW)
    assert res.aborted == 0
    assert {row(conn, r)["status"] for r in ("recent", "before")} == {"planned"}
    assert row(conn, "done")["status"] == "confirmed"


def test_reconcile_skips_garbage_items(conn):
    res = focus.reconcile_raycast(conn, [{"startDate": "nope", "durationInSeconds": 5}, {"durationInSeconds": 9}],
                                  since="2026-12-07T00:00:00Z", now=NOW)
    assert res.skipped == 2


# --- year_grid / streaks ----------------------------------------------------


def day_session(conn, d: date, minutes: int, ref: str | None = None, **over):
    start = datetime(d.year, d.month, d.day, 9, 0, tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = max(NOW, datetime(d.year, d.month, d.day, 12, tzinfo=UTC))
    focus.record_session(conn, client_ref=ref or f"s-{d}-{minutes}", kind="focus", mode=over.pop("mode", "deepwork"),
                         started_utc=start, planned_min=minutes, now=now, **over)


def test_grid_covers_every_day_including_leap_year(conn):
    assert len(focus.year_grid(conn, 2026, date(2026, 12, 14))["days"]) == 365
    assert len(focus.year_grid(conn, 2028, date(2026, 12, 14))["days"]) == 366


def test_grid_minutes_modes_levels_and_provisional(conn):
    d = date(2026, 12, 10)
    day_session(conn, d, 90, mode="deepwork")
    day_session(conn, d, 30, mode="inbox", actual_min=20)
    day_session(conn, date(2026, 12, 11), 45, ref="ab")
    focus.reconcile_raycast(conn, [], since="2026-12-11T00:00:00Z", now=NOW)   # "ab" never ran -> aborted
    g = focus.year_grid(conn, 2026, date(2026, 12, 14))
    cell = next(x for x in g["days"] if x["date"] == "2026-12-10")
    assert (cell["minutes"], cell["minutes_confirmed"], cell["sessions"], cell["provisional"], cell["level"]) == (
        110, 20, 2, True, 3)
    assert cell["by_mode"] == {"deepwork": 90, "inbox": 20}
    ab = next(x for x in g["days"] if x["date"] == "2026-12-11")
    assert (ab["minutes"], ab["sessions"], ab["aborted"], ab["level"]) == (0, 0, 1, 0)
    assert g["totals"]["minutes"] == 110 and g["totals"]["active_days"] == 1


def test_streaks_current_through_yesterday_and_best_across_years(conn):
    for d in (date(2025, 12, 30), date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2)):
        day_session(conn, d, 30)
    for d in (date(2026, 12, 12), date(2026, 12, 13)):
        day_session(conn, d, 30)
    s = focus.year_grid(conn, 2026, date(2026, 12, 14))["streak"]
    assert (s["current"], s["best"], s["today_done"]) == (2, 4, False)
    day_session(conn, date(2026, 12, 14), 30)
    s = focus.streaks(conn, date(2026, 12, 14))
    assert (s["current"], s["today_done"]) == (3, True)
    assert focus.streaks(conn, date(2026, 12, 16))["current"] == 0


def test_undo_restores_focus_row(conn):
    from coach.store import audit
    rec(conn)
    res = rec(conn, actual_min=80)
    assert res.audit_id
    audit.undo(conn, res.audit_id)
    r = row(conn)
    assert (r["actual_min"], r["status"]) == (None, "planned")


def test_since_window_is_enforced(conn):
    with pytest.raises(ValueError):
        focus.reconcile_raycast(conn, [], since="not a date", now=NOW)
    assert focus.ABORT_AFTER == timedelta(hours=24)
