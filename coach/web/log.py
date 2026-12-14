"""Life-log context for GET /: one row per day, 24 hour cells, numbers in the margin.

Every cell and number comes from real rows: sleep windows (wellness_day), training
(activity), focus and writing sprints (focus_session), meetings and big events
(calendar_event, filled by the Google Calendar sync). A day with nothing recorded
shows empty cells and a "·", never an estimate.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from coach.store.db import fetch_all, fetch_one
from coach.web import course
from coach.web.context import _fitness, _label, _session

TZ = ZoneInfo("Europe/Rome")

DAY_CHOICES = (14, 30)
YEAR_METRICS = ("words", "meetings", "sleep", "steps")
# Margin thresholds: a number is coloured only when it crosses one of these.
SLEEP_SHORT_S = 6 * 3600
MEETINGS_HEAVY = 5
WORDS_GOOD = 1000
# Training sport groups that paint a cell; "other" (walks, yoga…) does not.
TRAINING_GROUPS = ("cycling", "running", "strength", "swimming")
# Cell fill priority, highest first: one hour shows the most telling thing in it.
PRIORITY = ("train", "write", "focus", "meet", "sleep")
MIN_OVERLAP_S = 20 * 60  # an hour counts when the interval covers this much of it (or all of a short one)


@dataclass(frozen=True)
class Span:
    kind: str
    start: datetime  # aware UTC
    end: datetime


def _utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _day_bounds(d: date) -> tuple[datetime, datetime]:
    start = datetime.combine(d, time(0), TZ).astimezone(UTC)
    return start, datetime.combine(d + timedelta(days=1), time(0), TZ).astimezone(UTC)


def _spans(db: sqlite3.Connection, oldest: date, newest: date) -> list[Span]:
    lo, _ = _day_bounds(oldest - timedelta(days=1))
    _, hi = _day_bounds(newest + timedelta(days=1))
    lo_s, hi_s = lo.strftime("%Y-%m-%dT%H:%M:%SZ"), hi.strftime("%Y-%m-%dT%H:%M:%SZ")
    out: list[Span] = []
    for r in fetch_all(db, "SELECT sleep_start_utc, sleep_end_utc FROM wellness_day WHERE date BETWEEN ? AND ?"
                       " AND sleep_start_utc IS NOT NULL AND sleep_end_utc IS NOT NULL",
                       ((oldest - timedelta(days=1)).isoformat(), (newest + timedelta(days=1)).isoformat())):
        out.append(Span("sleep", _utc(r["sleep_start_utc"]), _utc(r["sleep_end_utc"])))
    marks = ",".join("?" for _ in TRAINING_GROUPS)
    for r in fetch_all(db, "SELECT start_utc, coalesce(elapsed_s, duration_s, moving_s) AS secs FROM activity"
                       f" WHERE sport_group IN ({marks}) AND start_utc BETWEEN ? AND ?",
                       (*TRAINING_GROUPS, lo_s, hi_s)):
        if r["secs"]:
            start = _utc(r["start_utc"])
            out.append(Span("train", start, start + timedelta(seconds=float(r["secs"]))))
    for r in fetch_all(db, "SELECT kind, mode, started_utc, ended_utc, coalesce(actual_min, planned_min) AS mins"
                       " FROM focus_session WHERE status != 'aborted' AND started_utc BETWEEN ? AND ?", (lo_s, hi_s)):
        start = _utc(r["started_utc"])
        end = _utc(r["ended_utc"]) if r["ended_utc"] else start + timedelta(minutes=int(r["mins"] or 0))
        writing = r["kind"] == "writing" or r["mode"] == "scrittura"
        out.append(Span("write" if writing else "focus", start, end))
    for r in fetch_all(db, "SELECT kind, start_utc, end_utc, all_day FROM calendar_event"
                       " WHERE kind IN ('meeting', 'big') AND status NOT IN ('cancelled', 'declined')"
                       " AND end_utc > ? AND start_utc < ? AND (kind = 'big' OR all_day = 0)", (lo_s, hi_s)):
        start, end = _utc(r["start_utc"]), _utc(r["end_utc"])
        if r["all_day"]:
            # all-day rows hold the wall dates at UTC midnight (end exclusive): span Rome midnights
            start = datetime.combine(start.date(), time(0), TZ).astimezone(UTC)
            end = datetime.combine(end.date(), time(0), TZ).astimezone(UTC)
        out.append(Span("meet" if r["kind"] == "meeting" else "event", start, end))
    return out


def _hours(d: date, spans: list[Span]) -> list[dict]:
    _, day_hi = _day_bounds(d)
    cells: list[dict] = []
    # DST days have 23 or 25 hours; the grid shows the 24 wall-clock hours from 00:00.
    for h in range(24):
        lo = datetime.combine(d, time(h), TZ).astimezone(UTC)
        hi = min(lo + timedelta(hours=1), day_hi)
        kinds = set()
        for s in spans:
            overlap = (min(s.end, hi) - max(s.start, lo)).total_seconds()
            if overlap > 0 and overlap >= min(MIN_OVERLAP_S, (s.end - s.start).total_seconds()):
                kinds.add(s.kind)
        fill = next((k for k in PRIORITY if k in kinds), None)
        cells.append({"fill": fill, "event": "event" in kinds})
    return cells


def _hm(secs: float | None) -> str:
    if not secs:
        return "·"
    m = round(secs / 60)
    return f"{m // 60}h{m % 60:02d}"


def _days(db: sqlite3.Connection, today: date, n: int) -> list[dict]:
    oldest = today - timedelta(days=n - 1)
    spans = _spans(db, oldest, today)
    sleep = {r["date"]: r["sleep_secs"] for r in fetch_all(
        db, "SELECT date, sleep_secs FROM wellness_day WHERE date BETWEEN ? AND ?", (oldest.isoformat(), today.isoformat()))}
    words = {r["local_date"]: r["words"] for r in fetch_all(
        db, "SELECT local_date, sum(words) AS words FROM focus_session WHERE status != 'aborted'"
        " AND local_date BETWEEN ? AND ? GROUP BY local_date", (oldest.isoformat(), today.isoformat()))}
    meetings = _meeting_counts(db, oldest, today)
    rows = []
    for i in range(n):
        d = today - timedelta(days=i)
        key = d.isoformat()
        s, w, m = sleep.get(key), words.get(key), meetings.get(key, 0)
        rows.append({
            "date": key,
            "label": f"{d:%a}"[:2].upper() + f" {d.day:02d}",
            "today": i == 0,
            "weekend": d.weekday() >= 5,
            "hours": _hours(d, spans),
            "sleep": {"text": _hm(s), "flag": "bad" if s and s < SLEEP_SHORT_S else ""},
            "meetings": {"text": str(m) if m else "·", "flag": "bad" if m >= MEETINGS_HEAVY else ""},
            "words": {"text": f"{w:,}" if w else "·", "flag": "good" if w and w > WORDS_GOOD else ""},
        })
    return rows


def _meeting_counts(db: sqlite3.Connection, oldest: date, newest: date) -> dict[str, int]:
    lo, _ = _day_bounds(oldest)
    _, hi = _day_bounds(newest)
    counts: dict[str, int] = {}
    for r in fetch_all(db, "SELECT start_utc FROM calendar_event WHERE kind = 'meeting' AND all_day = 0"
                       " AND status NOT IN ('cancelled', 'declined') AND start_utc >= ? AND start_utc < ?",
                       (lo.strftime("%Y-%m-%dT%H:%M:%SZ"), hi.strftime("%Y-%m-%dT%H:%M:%SZ"))):
        key = _utc(r["start_utc"]).astimezone(TZ).date().isoformat()
        counts[key] = counts.get(key, 0) + 1
    return counts


def _next_event(db: sqlite3.Connection, today: date) -> dict | None:
    now = datetime.combine(today, time(0), TZ).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = fetch_one(db, "SELECT title, start_utc, all_day FROM calendar_event WHERE kind = 'big'"
                    " AND status NOT IN ('cancelled', 'declined') AND end_utc > ? ORDER BY start_utc LIMIT 1", (now,))
    event: dict | None = None
    if row is not None:
        start = _utc(row["start_utc"])
        day = start.astimezone(TZ).date()
        event = {"title": row["title"] or "Untitled", "date": day, "race": False}
    if course.RACE_DAY >= today and (event is None or course.RACE_DAY <= event["date"]):
        event = {"title": course.RACE_NAME, "date": course.RACE_DAY, "race": True}
    if event is None:
        return None
    days = (event["date"] - today).days
    event["when"] = "today" if days <= 0 else f"{days}d"
    event["label"] = _label(event["date"])
    event["fitness"] = _fitness(db, today) if event["race"] else None
    return event


def _year_value(db: sqlite3.Connection, metric: str, oldest: date, today: date) -> dict[str, float]:
    lo, hi = oldest.isoformat(), today.isoformat()
    if metric == "words":
        sql = ("SELECT local_date AS d, sum(words) AS v FROM focus_session WHERE status != 'aborted'"
               " AND local_date BETWEEN ? AND ? GROUP BY local_date")
    elif metric == "sleep":
        sql = "SELECT date AS d, sleep_secs / 3600.0 AS v FROM wellness_day WHERE date BETWEEN ? AND ?"
    elif metric == "steps":
        sql = "SELECT date AS d, steps AS v FROM wellness_day WHERE date BETWEEN ? AND ?"
    else:
        return {k: float(v) for k, v in _meeting_counts(db, oldest, today).items()}
    return {r["d"]: float(r["v"]) for r in fetch_all(db, sql, (lo, hi)) if r["v"] is not None}


# Level cut-offs per metric: value >= cut[i] reaches level i+1 (1..3); 0 means no data/none.
YEAR_LEVELS = {
    "words": (1, 500, 1000),
    "meetings": (1, 3, MEETINGS_HEAVY),
    "sleep": (0.01, 6, 7),
    "steps": (1, 5000, 10000),
}


def _year(db: sqlite3.Connection, today: date, metric: str) -> dict:
    # 53 week columns ending with this week; Monday on top.
    end = today + timedelta(days=6 - today.weekday())
    start = end - timedelta(days=53 * 7 - 1)
    values = _year_value(db, metric, start, today)
    cuts = YEAR_LEVELS[metric]
    cells = []
    for i in range(53 * 7):
        d = start + timedelta(days=i)
        v = values.get(d.isoformat())
        level = 0 if v is None else sum(1 for c in cuts if v >= c)
        cells.append({"date": d.isoformat(), "level": level, "future": d > today,
                      "title": f"{d.isoformat()} · {_fmt_year(metric, v)}"})
    # grid-auto-flow: column fills Mon..Sun down each week column
    return {"metric": metric, "metrics": YEAR_METRICS, "cells": cells}


def _fmt_year(metric: str, v: float | None) -> str:
    if v is None:
        return "no data"
    if metric == "sleep":
        return _hm(v * 3600)
    return f"{int(v):,} {metric}"


def _today_line(db: sqlite3.Connection, today: date) -> str | None:
    s = _session(db, today)
    if s is None:
        return None
    parts = [s["title"]]
    if s["slot"]:
        parts.append(s["slot"])
    if s["duration_min"]:
        parts.append(f"{s['duration_min']}'")
    if s["status"] == "done":
        parts.append("done")
    return " · ".join(parts)


def build_log_context(db: sqlite3.Connection, today: date, *, days: int = 14, year: str = "words") -> dict:
    days = days if days in DAY_CHOICES else DAY_CHOICES[0]
    year = year if year in YEAR_METRICS else YEAR_METRICS[0]
    return {
        "today": {"label": f"{today:%a}".upper() + f" · {today:%d-%m-%Y}", "date": today.isoformat()},
        "days_n": days,
        "day_choices": DAY_CHOICES,
        "event": _next_event(db, today),
        "session_line": _today_line(db, today),
        "days": _days(db, today, days),
        "year": _year(db, today, year),
    }
