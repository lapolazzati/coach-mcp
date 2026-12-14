"""Google Calendar -> calendar_event.

Meetings come from ``google_calendar_ids`` (work calendars); big events from the shared
family calendar ``google_events_calendar_id``. Google is the source of truth: each run
upserts every event in the window and marks rows Google no longer returns as cancelled.

Storage rules:
- timed events: start/end as UTC ``YYYY-MM-DDTHH:MM:SSZ``;
- all-day events: the wall dates at UTC midnight (end exclusive), ``all_day = 1``;
- kind: 'big' on the events calendar, else 'meeting' when someone else is invited, else 'personal';
- status: Google's ('confirmed', 'tentative', 'cancelled'), or 'declined' when I declined.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

KEY = "gcal"
PAST = timedelta(days=35)
MEETINGS_AHEAD = timedelta(days=30)
EVENTS_AHEAD = timedelta(days=800)  # the family plans a year ahead at Christmas

COLUMNS = ("start_utc", "end_utc", "all_day", "title", "location", "attendee_count", "kind", "busy", "status")


class CalendarReader(Protocol):
    def list_events(self, calendar_id: str, time_min: datetime, time_max: datetime) -> list[dict]: ...


def _stamp(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _when(raw: Any) -> tuple[str, bool] | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("dateTime"):
        return _stamp(datetime.fromisoformat(raw["dateTime"])), False
    if raw.get("date"):
        return f"{date.fromisoformat(raw['date']).isoformat()}T00:00:00Z", True
    return None


def parse_event(raw: dict, calendar_id: str, *, big: bool) -> dict | None:
    """One Google event -> a calendar_event row, or None when it has no usable id or times."""
    gid = raw.get("id")
    status = raw.get("status") or "confirmed"
    start, end = _when(raw.get("start")), _when(raw.get("end"))
    if not gid:
        return None
    if start is None or end is None:
        # deleted instances come back with no times; keep only the cancellation
        return {"calendar_id": calendar_id, "gcal_id": gid, "status": "cancelled"} if status == "cancelled" else None
    attendees = [a for a in raw.get("attendees") or [] if isinstance(a, dict)]
    me = next((a for a in attendees if a.get("self")), None)
    if status != "cancelled" and me is not None and me.get("responseStatus") == "declined":
        status = "declined"
    if big:
        kind = "big"
    else:
        kind = "meeting" if len(attendees) > 1 else "personal"
    return {
        "calendar_id": calendar_id, "gcal_id": gid,
        "start_utc": start[0], "end_utc": end[0], "all_day": int(start[1]),
        "title": raw.get("summary"), "location": raw.get("location"),
        "attendee_count": len(attendees), "kind": kind,
        "busy": int(raw.get("transparency") != "transparent"), "status": status,
    }


def upsert(conn: sqlite3.Connection, row: dict, now: str) -> None:
    if set(row) == {"calendar_id", "gcal_id", "status"}:
        conn.execute("UPDATE calendar_event SET status = 'cancelled', updated_at = ? WHERE calendar_id = ? AND gcal_id = ?",
                     (now, row["calendar_id"], row["gcal_id"]))
        return
    cols = ("calendar_id", "gcal_id", *COLUMNS, "updated_at")
    sets = ", ".join(f"{c} = excluded.{c}" for c in (*COLUMNS, "updated_at"))
    conn.execute(
        f"INSERT INTO calendar_event ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        f" ON CONFLICT (calendar_id, gcal_id) DO UPDATE SET {sets}",
        tuple(row[c] for c in cols[:-1]) + (now,),
    )


def _sync_calendar(conn: sqlite3.Connection, client: CalendarReader, calendar_id: str, *, big: bool,
                   lo: datetime, hi: datetime, now: str) -> int:
    seen: set[str] = set()
    n = 0
    for raw in client.list_events(calendar_id, lo, hi):
        row = parse_event(raw, calendar_id, big=big)
        if row is None:
            continue
        upsert(conn, row, now)
        seen.add(row["gcal_id"])
        n += 1
    # rows in the window Google no longer returns were deleted for good
    stale = conn.execute("SELECT gcal_id FROM calendar_event WHERE calendar_id = ? AND status != 'cancelled'"
                         " AND end_utc > ? AND start_utc < ?", (calendar_id, _stamp(lo), _stamp(hi))).fetchall()
    for (gid,) in stale:
        if gid not in seen:
            conn.execute("UPDATE calendar_event SET status = 'cancelled', updated_at = ?"
                         " WHERE calendar_id = ? AND gcal_id = ?", (now, calendar_id, gid))
    return n


def sync(conn: sqlite3.Connection, client: CalendarReader, calendar_ids: list[str],
         events_calendar_id: str | None, at: datetime) -> dict[str, int]:
    """Pull every configured calendar; commit once, then record success in sync_state.

    A Google error re-raises before the commit, so a half-read calendar never cancels rows.
    """
    now = _stamp(at)
    out: dict[str, int] = {}
    for cal in calendar_ids:
        if cal == events_calendar_id:
            continue
        out[cal] = _sync_calendar(conn, client, cal, big=False, lo=at - PAST, hi=at + MEETINGS_AHEAD, now=now)
    if events_calendar_id:
        out[events_calendar_id] = _sync_calendar(conn, client, events_calendar_id, big=True,
                                                 lo=at - PAST, hi=at + EVENTS_AHEAD, now=now)
    conn.execute("INSERT INTO sync_state (key, value, updated_at) VALUES (?, ?, ?) "
                 "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                 (KEY, now, now))
    conn.commit()
    return out


def calendar_ids(settings: Any) -> list[str]:
    return [c.strip() for c in (settings.google_calendar_ids or "").split(",") if c.strip()]
