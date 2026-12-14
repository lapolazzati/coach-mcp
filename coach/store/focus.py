"""Focus and writing sessions from the Mac, and the yearly focus grid.

Two writers, one table (`focus_session`, migration 007):

- record_session: the Scrittura Raycast extension posts a session when it starts
  (planned minutes) and when a writing sprint ends (client minutes, words).
  Idempotent on client_ref. kind, mode and started_utc never change after creation
  (FocusConflict). A missing value never clears a stored one, and minutes confirmed
  from Raycast's history are never overwritten by the client.
- reconcile_raycast: the nightly job hands over Raycast's own focus history (the
  explore-focus-activity sessions, which carry no mode). Matching is deterministic:
  each Raycast session takes the nearest unmatched local row started within
  MATCH_WINDOW_S. Matched rows get the real minutes; Raycast sessions with no local
  row are kept with mode "unknown"; local rows Raycast never saw are marked aborted
  once ABORT_AFTER has passed. Safe to rerun over the same window.

A session counts entirely on the Europe/Rome day it started.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

from coach.store import audit
from coach.store.db import Row, fetch_all, fetch_one, local_date_of, transaction

MODES = ("deepwork", "inbox", "shutdown", "scrittura", "unknown")
CLIENT_MODES = MODES[:-1]
KINDS = ("focus", "writing")
ACTOR = "job:focus-ingest"

MATCH_WINDOW_S = 120
MAX_SESSION_MIN = 240           # a Shutdown session nobody stopped must not count a whole night
MIN_UNMATCHED_S = 60            # Raycast-only sessions shorter than this are noise (test starts)
ABORT_AFTER = timedelta(hours=24)
FUTURE_SKEW = timedelta(days=1)
MAX_AGE = timedelta(days=400)
MAX_REF_LEN = 200

# GitHub-style intensity buckets on a day's minutes: level n when minutes >= LEVELS[n - 1].
LEVELS = (1, 30, 60, 120)


class FocusConflict(ValueError):
    """A replayed client_ref disagrees on a field that cannot change."""


@dataclass
class FocusResult:
    status: str  # created | updated | unchanged
    row: Row
    audit_id: int | None = None


@dataclass
class ReconcileResult:
    matched: int = 0
    inserted: int = 0
    aborted: int = 0
    unchanged: int = 0
    skipped: int = 0
    details: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"matched": self.matched, "inserted": self.inserted, "aborted": self.aborted,
                "unchanged": self.unchanged, "skipped": self.skipped}


# --- helpers ---------------------------------------------------------------


def _now(now: datetime | None) -> datetime:
    return now.astimezone(UTC) if now else datetime.now(UTC)


def parse_ts(value: str, now: datetime, what: str = "timestamp") -> datetime:
    """A timezone-aware ISO-8601 instant within [now - MAX_AGE, now + FUTURE_SKEW], in UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} is required")
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"{what} is not ISO-8601: {value!r}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"{what} needs a timezone (e.g. a trailing Z): {value!r}")
    dt = dt.astimezone(UTC)
    if dt > now + FUTURE_SKEW:
        raise ValueError(f"{what} is in the future: {value!r}")
    if dt < now - MAX_AGE:
        raise ValueError(f"{what} is older than {MAX_AGE.days} days: {value!r}")
    return dt


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_ms(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _minutes(value: int | None, what: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1440:
        raise ValueError(f"{what} must be a whole number of minutes between 0 and 1440, got {value!r}")
    return value


def _update(conn: sqlite3.Connection, before: Row, changes: dict[str, Any], *, actor: str,
            action: str, stamp: str) -> FocusResult:
    changes = {**changes, "updated_at": stamp}
    sets = ", ".join(f"{k} = ?" for k in changes)
    conn.execute(f"UPDATE focus_session SET {sets} WHERE id = ?", (*changes.values(), before["id"]))
    after = fetch_one(conn, "SELECT * FROM focus_session WHERE id = ?", (before["id"],))
    assert after is not None
    aid = audit.record(conn, actor=actor, action=action, entity="focus_session", entity_id=before["id"],
                       before=before, after=after)
    return FocusResult("updated", after, aid)


def _insert(conn: sqlite3.Connection, values: dict[str, Any], *, actor: str, action: str) -> FocusResult:
    cols = ", ".join(values)
    cur = conn.execute(f"INSERT INTO focus_session ({cols}) VALUES ({', '.join('?' for _ in values)})",
                       tuple(values.values()))
    row = fetch_one(conn, "SELECT * FROM focus_session WHERE id = ?", (cur.lastrowid,))
    assert row is not None
    aid = audit.record(conn, actor=actor, action=action, entity="focus_session", entity_id=row["id"],
                       before=None, after=row)
    return FocusResult("created", row, aid)


# --- writes ----------------------------------------------------------------


def record_session(
    conn: sqlite3.Connection,
    *,
    client_ref: str,
    kind: str,
    mode: str,
    started_utc: str,
    planned_min: int | None = None,
    actual_min: int | None = None,
    ended_utc: str | None = None,
    words: int | None = None,
    now: datetime | None = None,
    actor: str = ACTOR,
) -> FocusResult:
    """Create or complete one session the Mac reported (see module docstring for the rules)."""
    now = _now(now)
    ref = (client_ref or "").strip()
    if not ref or len(ref) > MAX_REF_LEN or ref.startswith("raycast:"):
        raise ValueError("client_ref must be 1-200 characters and not start with 'raycast:'")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}, got {kind!r}")
    if mode not in CLIENT_MODES:
        raise ValueError(f"mode must be one of {', '.join(CLIENT_MODES)}, got {mode!r}")
    if kind == "writing" and mode != "scrittura":
        raise ValueError("a writing session has mode 'scrittura'")
    start = parse_ts(started_utc, now, "started_utc")
    end = parse_ts(ended_utc, now, "ended_utc") if ended_utc else None
    if end is not None and end < start:
        raise ValueError("ended_utc is before started_utc")
    planned_min = _minutes(planned_min, "planned_min")
    actual_min = _minutes(actual_min, "actual_min")
    if words is not None and (isinstance(words, bool) or not isinstance(words, int) or words < 0):
        raise ValueError(f"words must be a non-negative integer, got {words!r}")
    stamp = iso(now)

    with transaction(conn):
        existing = fetch_one(conn, "SELECT * FROM focus_session WHERE client_ref = ?", (ref,))
        if existing is None:
            return _insert(conn, {
                "client_ref": ref, "kind": kind, "mode": mode, "started_utc": iso(start),
                "ended_utc": iso(end) if end else None, "local_date": local_date_of(iso(start)),
                "planned_min": planned_min, "actual_min": actual_min,
                "actual_source": "client" if actual_min is not None else None,
                "status": "confirmed" if actual_min is not None else "planned",
                "words": words, "source": "raycast-ext", "created_at": stamp, "updated_at": stamp,
            }, actor=actor, action="record_focus")

        for name, value in (("kind", kind), ("mode", mode), ("started_utc", iso(start))):
            if existing[name] != value:
                raise FocusConflict(f"session {ref} already has {name}={existing[name]!r}, got {value!r}")
        changes: dict[str, Any] = {}
        if planned_min is not None and planned_min != existing["planned_min"]:
            changes["planned_min"] = planned_min
        if words is not None and words != existing["words"]:
            changes["words"] = words
        if existing["actual_source"] != "raycast":
            if actual_min is not None and (actual_min != existing["actual_min"] or existing["status"] != "confirmed"):
                changes.update(actual_min=actual_min, actual_source="client", status="confirmed")
            if end is not None and iso(end) != existing["ended_utc"]:
                changes["ended_utc"] = iso(end)
        if not changes:
            return FocusResult("unchanged", existing)
        return _update(conn, existing, changes, actor=actor, action="record_focus", stamp=stamp)


@dataclass
class _RaycastSession:
    start: datetime
    seconds: float
    blocks: int


def _parse_raycast(sessions: list[dict[str, Any]], since: datetime, now: datetime,
                   result: ReconcileResult) -> list[_RaycastSession]:
    out: list[_RaycastSession] = []
    for raw in sessions:
        try:
            start = parse_ts(raw.get("startDate", ""), now, "startDate")
            seconds = float(raw["durationInSeconds"])
        except (KeyError, TypeError, ValueError) as exc:
            result.skipped += 1
            result.details.append(f"skipped: {exc}")
            continue
        if start < since or seconds < 0:
            result.skipped += 1
            continue
        out.append(_RaycastSession(start, seconds, len(raw.get("blockEvents") or [])))
    out.sort(key=lambda s: s.start)
    # A new focus session replaces the running one: never count past the next start.
    for cur, nxt in pairwise(out):
        cur.seconds = max(0.0, min(cur.seconds, (nxt.start - cur.start).total_seconds()))
    return out


def reconcile_raycast(
    conn: sqlite3.Connection,
    sessions: list[dict[str, Any]],
    *,
    since: str,
    now: datetime | None = None,
    actor: str = ACTOR,
) -> ReconcileResult:
    """Correct minutes from Raycast's history for sessions started at or after `since`.

    `sessions` are explore-focus-activity items ({startDate, durationInSeconds, blockEvents, ...})
    covering the whole window [since, now]: local rows in that window that no Raycast session
    matches are marked aborted once they are older than ABORT_AFTER.
    """
    now = _now(now)
    since_dt = parse_ts(since, now, "since")
    result = ReconcileResult()
    raycast = _parse_raycast(sessions, since_dt, now, result)
    stamp = iso(now)
    window = timedelta(seconds=MATCH_WINDOW_S)

    with transaction(conn):
        local = fetch_all(conn, "SELECT * FROM focus_session WHERE started_utc BETWEEN ? AND ?",
                          (iso(since_dt - window), iso(now + window)))
        by_key = {r["raycast_start_utc"]: r for r in local if r["raycast_start_utc"]}
        free = [r for r in local if not r["raycast_start_utc"] and r["source"] == "raycast-ext"]
        used: set[int] = set()

        for rc in raycast:
            key = iso_ms(rc.start)
            minutes = min(round(rc.seconds / 60), MAX_SESSION_MIN)
            row = by_key.get(key)
            if row is None:
                near = [r for r in free if r["id"] not in used
                        and abs((datetime.fromisoformat(r["started_utc"]) - rc.start).total_seconds())
                        <= MATCH_WINDOW_S]
                if near:
                    row = min(near, key=lambda r: abs(
                        (datetime.fromisoformat(r["started_utc"]) - rc.start).total_seconds()))
            if row is not None:
                used.add(row["id"])
                changes = {k: v for k, v in {
                    "actual_min": minutes, "actual_source": "raycast", "status": "confirmed",
                    "ended_utc": iso(rc.start + timedelta(seconds=rc.seconds)), "blocks": rc.blocks,
                    "raycast_start_utc": key,
                }.items() if row[k] != v}
                if changes:
                    _update(conn, row, changes, actor=actor, action="reconcile_focus", stamp=stamp)
                    result.matched += 1
                else:
                    result.unchanged += 1
                continue
            if rc.seconds < MIN_UNMATCHED_S:
                result.skipped += 1
                continue
            _insert(conn, {
                "client_ref": f"raycast:{key}", "kind": "focus", "mode": "unknown", "started_utc": iso(rc.start),
                "ended_utc": iso(rc.start + timedelta(seconds=rc.seconds)), "local_date": local_date_of(iso(rc.start)),
                "planned_min": None, "actual_min": minutes, "actual_source": "raycast", "status": "confirmed",
                "blocks": rc.blocks, "raycast_start_utc": key, "source": "raycast-history",
                "created_at": stamp, "updated_at": stamp,
            }, actor=actor, action="reconcile_focus")
            result.inserted += 1

        cutoff = now - ABORT_AFTER
        for row in free:
            if row["id"] in used or row["status"] == "aborted":
                continue
            started = datetime.fromisoformat(row["started_utc"])
            # A writing sprint the client confirmed stands even if Raycast has no record of it.
            if since_dt <= started <= cutoff and row["actual_source"] is None:
                _update(conn, row, {"status": "aborted", "actual_min": 0}, actor=actor,
                        action="reconcile_focus", stamp=stamp)
                result.aborted += 1
    return result


# --- reads -----------------------------------------------------------------


def effective_minutes(row: Row) -> int:
    if row["status"] == "aborted":
        return 0
    value = row["actual_min"] if row["actual_min"] is not None else row["planned_min"]
    return int(value or 0)


def _level(minutes: int) -> int:
    return sum(1 for threshold in LEVELS if minutes >= threshold)


def _active_days(conn: sqlite3.Connection, through: date) -> list[date]:
    rows = fetch_all(conn, "SELECT local_date, status, actual_min, planned_min FROM focus_session"
                           " WHERE local_date <= ?", (through.isoformat(),))
    totals: dict[str, int] = {}
    for r in rows:
        totals[r["local_date"]] = totals.get(r["local_date"], 0) + effective_minutes(r)
    return sorted(date.fromisoformat(d) for d, m in totals.items() if m >= 1)


def streaks(conn: sqlite3.Connection, today: date) -> dict[str, Any]:
    """Current streak (through yesterday while today is still empty) and best streak, all years."""
    days = _active_days(conn, today)
    active = set(days)
    cursor = today if today in active else today - timedelta(days=1)
    current = 0
    while cursor in active:
        current += 1
        cursor -= timedelta(days=1)
    best = run = 0
    prev: date | None = None
    for d in days:
        run = run + 1 if prev is not None and d - prev == timedelta(days=1) else 1
        best = max(best, run)
        prev = d
    return {"current": current, "best": best, "today_done": today in active}


def year_grid(conn: sqlite3.Connection, year: int, today: date) -> dict[str, Any]:
    """Every day of `year` (zero days included) with minutes, sessions, split by mode, words."""
    first, last = date(year, 1, 1), date(year, 12, 31)
    rows = fetch_all(conn, "SELECT * FROM focus_session WHERE local_date BETWEEN ? AND ? ORDER BY started_utc",
                     (first.isoformat(), last.isoformat()))
    per_day: dict[str, dict[str, Any]] = {}
    for r in rows:
        day = per_day.setdefault(r["local_date"], {"minutes": 0, "minutes_confirmed": 0, "sessions": 0,
                                                   "aborted": 0, "words": 0, "blocks": 0, "by_mode": {}})
        if r["status"] == "aborted":
            day["aborted"] += 1
            continue
        minutes = effective_minutes(r)
        day["minutes"] += minutes
        if r["status"] == "confirmed":
            day["minutes_confirmed"] += r["actual_min"] or 0
        day["sessions"] += 1
        day["words"] += r["words"] or 0
        day["blocks"] += r["blocks"] or 0
        day["by_mode"][r["mode"]] = day["by_mode"].get(r["mode"], 0) + minutes

    days: list[dict[str, Any]] = []
    totals: dict[str, Any] = {"minutes": 0, "sessions": 0, "active_days": 0, "words": 0, "blocks": 0,
                              "by_mode": {}}
    d = first
    while d <= last:
        cell = per_day.get(d.isoformat())
        if cell is None:
            days.append({"date": d.isoformat(), "minutes": 0, "minutes_confirmed": 0, "sessions": 0,
                         "aborted": 0, "words": 0, "blocks": 0, "by_mode": {}, "provisional": False, "level": 0})
        else:
            cell["minutes"] = min(cell["minutes"], 1440)
            cell["provisional"] = cell["minutes_confirmed"] < cell["minutes"]
            cell["level"] = _level(cell["minutes"])
            days.append({"date": d.isoformat(), **cell})
            totals["minutes"] += cell["minutes"]
            totals["sessions"] += cell["sessions"]
            totals["active_days"] += 1 if cell["minutes"] >= 1 else 0
            totals["words"] += cell["words"]
            totals["blocks"] += cell["blocks"]
            for mode, minutes in cell["by_mode"].items():
                totals["by_mode"][mode] = totals["by_mode"].get(mode, 0) + minutes
        d += timedelta(days=1)
    return {"year": year, "levels_min": list(LEVELS), "totals": totals, "streak": streaks(conn, today),
            "days": days}
