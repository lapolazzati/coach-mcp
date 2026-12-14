"""Family big-events calendar tools: add, list, move.

Google Calendar is the source of truth. Writes go to Google first, then the returned
event is upserted into calendar_event (the same row the 30-minute sync would write)
and audited. Listing reads the local table, so it works without Google.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from coach.ingest import gcal_sync
from coach.integrations.gcal import GCalError
from coach.mcp.format import Clock, Result, error, utc_now, written
from coach.store import audit
from coach.store.db import TZ, connect_write, fetch_all, fetch_one, today_local

ACTOR = "claude"
ENTITY = "calendar_event"
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_GOOGLE_ERRORS = (GCalError, httpx.HTTPError)

GCalFactory = Callable[[], Any]
Today = Callable[[], date]


def _day(value: str | None, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"{name} must be YYYY-MM-DD, got {value!r}") from exc


def _hm(value: str, name: str) -> time:
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be HH:MM, got {value!r}") from exc


def _times(start_date: str, end_date: str | None, start_time: str | None, end_time: str | None) -> dict:
    """Google start/end for an all-day span (end_date inclusive) or a timed one in Europe/Rome."""
    start = _day(start_date, "start_date")
    end = _day(end_date, "end_date") if end_date else start
    if end < start:
        raise ValueError("end_date is before start_date")
    if start_time is None:
        if end_time is not None:
            raise ValueError("end_time needs start_time")
        return {"start": {"date": start.isoformat()}, "end": {"date": (end + timedelta(days=1)).isoformat()}}
    if end_time is None:
        raise ValueError("a timed event needs end_time too")
    lo = datetime.combine(start, _hm(start_time, "start_time"), TZ)
    hi = datetime.combine(end, _hm(end_time, "end_time"), TZ)
    if hi <= lo:
        raise ValueError("the event ends before it starts")
    return {"start": {"dateTime": lo.isoformat(), "timeZone": str(TZ)},
            "end": {"dateTime": hi.isoformat(), "timeZone": str(TZ)}}


def _view(row: dict[str, Any], today: date) -> Result:
    """A calendar_event row as Lapo reads it: local dates, inclusive end for all-day."""
    start = datetime.fromisoformat(row["start_utc"])
    end = datetime.fromisoformat(row["end_utc"])
    if row["all_day"]:
        first, last = start.date(), end.date() - timedelta(days=1)
        when = None
    else:
        first, last = start.astimezone(TZ).date(), end.astimezone(TZ).date()
        when = f"{start.astimezone(TZ):%H:%M}-{end.astimezone(TZ):%H:%M}"
    return {"event_id": row["gcal_id"], "title": row["title"], "start_date": first.isoformat(),
            "end_date": last.isoformat(), "time": when, "location": row["location"],
            "days_until": (first - today).days}


def register(mcp: FastMCP, db_path: Path | str, *, gcal_factory: GCalFactory | None,
             events_calendar_id: str | None, today: Today = today_local, now: Clock = utc_now) -> None:

    @contextmanager
    def db() -> Iterator[sqlite3.Connection]:
        conn = connect_write(db_path)
        try:
            yield conn
        finally:
            conn.close()

    def google() -> Any:
        if gcal_factory is None or not events_calendar_id:
            raise GCalError("the family events calendar is not configured (GOOGLE_SA_JSON, "
                            "GOOGLE_EVENTS_CALENDAR_ID)")
        client = gcal_factory()
        if client is None:
            raise GCalError("Google Calendar is not configured (GOOGLE_SA_JSON)")
        return client

    def save(conn: sqlite3.Connection, raw: dict, action: str, before: Any, reason: str | None) -> Result:
        assert events_calendar_id is not None
        row = gcal_sync.parse_event(raw, events_calendar_id, big=True)
        if row is None or "start_utc" not in row:
            raise GCalError("Google returned an event without times")
        gcal_sync.upsert(conn, row, gcal_sync._stamp(now()))
        audit_id = audit.record(conn, actor=ACTOR, action=action, entity=ENTITY, entity_id=row["gcal_id"],
                                before=before, after=row, reason=reason)
        conn.commit()
        return {"event": _view(row, today()), "audit_id": audit_id}

    @mcp.tool(annotations=WRITE)
    def add_big_event(title: str, start_date: str, end_date: str | None = None, start_time: str | None = None,
                      end_time: str | None = None, location: str | None = None) -> Result:
        """Add a big event (holiday, trip, race, family occasion) to the shared family calendar.

        All-day by default; end_date is the last day (inclusive). Give start_time and end_time
        (HH:MM, Rome time) for a timed event. Re-adding the same title on the same start date
        returns the existing event instead of a duplicate.
        """
        title = (title or "").strip()
        if not title:
            return error("title is required")
        try:
            body: dict[str, Any] = {"summary": title, **_times(start_date, end_date, start_time, end_time)}
        except ValueError as exc:
            return error(str(exc))
        if location:
            body["location"] = location
        with db() as conn:
            same = [r for r in fetch_all(
                conn, "SELECT * FROM calendar_event WHERE calendar_id = ? AND kind = 'big' AND title = ?"
                " AND status NOT IN ('cancelled', 'declined')", (events_calendar_id or "", title))
                if _view(r, today())["start_date"] == start_date]
            if same:
                return written(f"Already on the family calendar: {title} on {start_date}",
                               status="existing", event=_view(same[0], today()))
            try:
                client = google()
                try:
                    raw = client.insert_event(events_calendar_id, body)
                finally:
                    client.close()
                out = save(conn, raw, "create", None, None)
            except _GOOGLE_ERRORS as exc:
                return error(f"not added: {exc}")
        return written(f"Added {title} on {out['event']['start_date']} to the family calendar", status="created", **out)

    @mcp.tool(annotations=READ)
    def list_big_events(from_date: str | None = None, to_date: str | None = None) -> Result:
        """Big events on the family calendar, soonest first (default: from today, the next 13 months)."""
        try:
            lo = _day(from_date, "from_date") if from_date else today()
            hi = _day(to_date, "to_date") if to_date else lo + timedelta(days=400)
        except ValueError as exc:
            return error(str(exc))
        lo_s, hi_s = f"{lo.isoformat()}T00:00:00Z", f"{(hi + timedelta(days=1)).isoformat()}T00:00:00Z"
        with db() as conn:
            rows = fetch_all(conn, "SELECT * FROM calendar_event WHERE kind = 'big'"
                             " AND status NOT IN ('cancelled', 'declined') AND end_utc > ? AND start_utc < ?"
                             " ORDER BY start_utc", (lo_s, hi_s))
            synced = fetch_one(conn, "SELECT updated_at FROM sync_state WHERE key = ?", (gcal_sync.KEY,))
        return {"events": [_view(r, today()) for r in rows],
                "synced_at": synced["updated_at"] if synced else None}

    @mcp.tool(annotations=WRITE)
    def move_big_event(event_id: str, new_start_date: str, new_end_date: str | None = None,
                       new_start_time: str | None = None, new_end_time: str | None = None,
                       reason: str | None = None) -> Result:
        """Move a family-calendar event (event_id from list_big_events) to new dates or times.

        Without new_end_date the event keeps its length in days; an all-day event stays
        all-day unless new_start_time and new_end_time are given.
        """
        with db() as conn:
            before = fetch_one(conn, "SELECT * FROM calendar_event WHERE calendar_id = ? AND gcal_id = ?"
                               " AND kind = 'big'", (events_calendar_id or "", event_id))
            if before is None:
                return error(f"no big event {event_id!r}; use list_big_events for ids")
            old = _view(before, today())
            if new_end_date is None:
                span = date.fromisoformat(old["end_date"]) - date.fromisoformat(old["start_date"])
                try:
                    new_end_date = (_day(new_start_date, "new_start_date") + span).isoformat()
                except ValueError as exc:
                    return error(str(exc))
            try:
                body = _times(new_start_date, new_end_date, new_start_time, new_end_time)
            except ValueError as exc:
                return error(str(exc))
            try:
                client = google()
                try:
                    raw = client.patch_event(events_calendar_id, event_id, body)
                finally:
                    client.close()
                out = save(conn, raw, "move", dict(before), reason)
            except _GOOGLE_ERRORS as exc:
                return error(f"not moved: {exc}")
        return written(f"Moved {before['title']} from {old['start_date']} to {out['event']['start_date']}",
                       status="moved", previous=old, **out)
