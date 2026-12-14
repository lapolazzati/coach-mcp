import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient

from coach.ingest.garmin_export import ensure_schema
from coach.web import course
from coach.web.app import create_app
from coach.web.log import build_log_context

TODAY = date(2026, 12, 14)  # a Monday; Rome is UTC+1 in December
NOW = "2026-12-14T00:00:00Z"


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    ensure_schema(conn)
    yield conn
    conn.close()


def _event(db, start, end, *, kind="meeting", all_day=0, title="Standup", cal="primary", gid=None, status="confirmed"):
    db.execute(
        "INSERT INTO calendar_event (calendar_id, gcal_id, start_utc, end_utc, all_day, title, kind, status, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (cal, gid or f"{start}-{title}", start, end, all_day, title, kind, status, NOW))


def _focus(db, ref, start, end, *, kind="focus", mode="deepwork", day="2026-12-14", words=None, status="confirmed"):
    db.execute(
        "INSERT INTO focus_session (client_ref, kind, mode, started_utc, ended_utc, local_date, actual_min, status,"
        " words, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ref, kind, mode, start, end, day, 60, status, words, "raycast-ext", NOW, NOW))


def _today(ctx):
    return ctx["days"][0]


def test_empty_db_renders_empty_grid_and_race_countdown(db):
    ctx = build_log_context(db, TODAY)
    assert len(ctx["days"]) == 14
    assert ctx["days"][0]["date"] == "2026-12-14" and ctx["days"][0]["today"]
    assert ctx["days"][-1]["date"] == "2026-12-01"
    assert all(c["fill"] is None for d in ctx["days"] for c in d["hours"])
    assert _today(ctx)["sleep"] == {"text": "·", "flag": ""}
    ev = ctx["event"]
    assert ev["race"] and ev["title"] == course.RACE_NAME
    assert ev["when"] == f"{(course.RACE_DAY - TODAY).days}d"
    assert ev["fitness"] is None  # no CTL rows yet
    assert ctx["session_line"] is None
    assert len(ctx["year"]["cells"]) == 53 * 7


def test_days_toggle_only_accepts_known_values(db):
    assert len(build_log_context(db, TODAY, days=30)["days"]) == 30
    assert len(build_log_context(db, TODAY, days=999)["days"]) == 14
    assert build_log_context(db, TODAY, year="bogus")["year"]["metric"] == "words"


def test_hours_use_rome_wall_clock_and_priority(db):
    # 09:00-10:00 Rome = 08:00-09:00Z meeting; 09:30-11:00 Rome writing sprint wins hour 10.
    _event(db, "2026-12-14T08:00:00Z", "2026-12-14T09:00:00Z")
    _focus(db, "w1", "2026-12-14T08:30:00Z", "2026-12-14T10:00:00Z", kind="writing", mode="scrittura", words=1200)
    # sleep 23:00 Rome (13th) -> 06:30 Rome
    db.execute("INSERT INTO wellness_day (date, sleep_secs, sleep_start_utc, sleep_end_utc, updated_at)"
               " VALUES ('2026-12-14', 27000, '2026-12-13T22:00:00Z', '2026-12-14T05:30:00Z', ?)", (NOW,))
    hours = _today(build_log_context(db, TODAY))["hours"]
    fills = [c["fill"] for c in hours]
    assert fills[0:6] == ["sleep"] * 6 and fills[6] == "sleep"  # 06:00-06:30 covers 30 min
    assert fills[7] is None
    assert fills[9] == "write"   # meeting 09-10 overlaps writing 09:30-10 -> writing wins
    assert fills[10] == "write"
    yesterday = build_log_context(db, TODAY)["days"][1]["hours"]
    assert yesterday[23]["fill"] == "sleep"


def test_margin_thresholds(db):
    for i in range(5):
        _event(db, f"2026-12-14T{8 + i:02d}:00:00Z", f"2026-12-14T{8 + i:02d}:30:00Z", title=f"m{i}")
    _event(db, "2026-12-14T00:00:00Z", "2026-12-15T00:00:00Z", all_day=1, title="Holiday")  # all-day: not a meeting
    _event(db, "2026-12-14T15:00:00Z", "2026-12-14T16:00:00Z", title="gone", status="cancelled")
    _focus(db, "w1", "2026-12-14T17:00:00Z", "2026-12-14T18:00:00Z", kind="writing", words=1500)
    db.execute("INSERT INTO wellness_day (date, sleep_secs, updated_at) VALUES ('2026-12-14', 20000, ?)", (NOW,))
    row = _today(build_log_context(db, TODAY))
    assert row["meetings"] == {"text": "5", "flag": "bad"}
    assert row["words"] == {"text": "1,500", "flag": "good"}
    assert row["sleep"] == {"text": "5h33", "flag": "bad"}


def test_big_event_before_race_wins_and_outlines_cells(db):
    _event(db, "2026-12-26T00:00:00Z", "2026-12-30T00:00:00Z", kind="big", all_day=1, title="Sardinia trip", cal="family")
    _event(db, "2026-12-14T17:00:00Z", "2026-12-14T21:00:00Z", kind="big", title="Concert", cal="family")
    ev = build_log_context(db, TODAY)["event"]
    assert ev["title"] == "Concert" and ev["when"] == "today" and not ev["race"]
    hours = _today(build_log_context(db, TODAY))["hours"]
    assert [h for h, c in enumerate(hours) if c["event"]] == [18, 19, 20, 21]


def test_all_day_event_spans_rome_midnights_and_declined_is_ignored(db):
    _event(db, "2026-12-14T00:00:00Z", "2026-12-15T00:00:00Z", kind="big", all_day=1, title="Ski day", cal="family")
    _event(db, "2026-12-14T08:00:00Z", "2026-12-14T09:00:00Z", title="nope", status="declined")
    ctx = build_log_context(db, TODAY)
    assert ctx["event"]["title"] == "Ski day" and ctx["event"]["when"] == "today"
    today = _today(ctx)
    assert all(c["event"] for c in today["hours"])  # 00-24 Rome, not shifted by the UTC offset
    assert not any(c["event"] for c in ctx["days"][1]["hours"])
    assert today["hours"][9]["fill"] is None and today["meetings"]["text"] == "·"


def test_race_countdown_carries_fitness(db):
    for i, d in enumerate(("2026-12-13", "2026-12-14")):
        db.execute("INSERT INTO wellness_day (date, ctl, atl, updated_at) VALUES (?,?,?,?)", (d, 40 + i, 50 + i, NOW))
    fit = build_log_context(db, TODAY)["event"]["fitness"]
    assert fit["ctl_now"] == 41 and fit["atl_now"] == 51 and fit["tsb_now"] == -10


def test_year_levels(db):
    _focus(db, "a", "2026-12-10T09:00:00Z", "2026-12-10T10:00:00Z", kind="writing", day="2026-12-10", words=1200)
    db.execute("INSERT INTO wellness_day (date, steps, sleep_secs, updated_at) VALUES ('2026-12-10', 6000, 25200, ?)", (NOW,))
    by_date = {c["date"]: c for c in build_log_context(db, TODAY)["year"]["cells"]}
    assert by_date["2026-12-10"]["level"] == 3
    assert by_date["2026-12-11"]["level"] == 0
    assert by_date["2026-12-20"]["future"]
    steps = {c["date"]: c for c in build_log_context(db, TODAY, year="steps")["year"]["cells"]}
    assert steps["2026-12-10"]["level"] == 2
    sleep = {c["date"]: c for c in build_log_context(db, TODAY, year="sleep")["year"]["cells"]}
    assert sleep["2026-12-10"]["level"] == 3


def test_route_renders_log_and_toggles(tmp_path):
    path = tmp_path / "coach.sqlite"
    conn = sqlite3.connect(path)
    ensure_schema(conn)
    conn.close()
    client = TestClient(create_app(path))
    res = client.get("/")
    assert res.status_code == 200
    assert "Next big event" in res.text and 'aria-current="page">Log' in res.text
    assert 'href="/fitness"' in res.text
    assert client.get("/?days=30&year=sleep").status_code == 200
    assert client.get("/static/log.css").status_code == 200
