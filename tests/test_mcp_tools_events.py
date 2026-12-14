"""Family big-events tools through an in-process FastMCP client, Google faked."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from coach.db.migrate import migrate
from coach.integrations.gcal import GCalError
from coach.mcp import tools_events
from coach.store.db import connect_write

TODAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
FAM = "family@group.calendar.google.com"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def path(tmp_path: Path) -> Iterator[Path]:
    p = tmp_path / "coach.db"
    conn = connect_write(p)
    migrate(conn)
    conn.close()
    yield p


class FakeGoogle:
    def __init__(self, fail: bool = False) -> None:
        self.events: dict[str, dict] = {}
        self.fail = fail
        self.closed = 0

    def insert_event(self, calendar_id: str, body: dict) -> dict:
        if self.fail:
            raise GCalError("HTTP 403 not shared")
        gid = f"e{len(self.events) + 1}"
        self.events[gid] = {"id": gid, "status": "confirmed", **body}
        return self.events[gid]

    def patch_event(self, calendar_id: str, event_id: str, body: dict) -> dict:
        self.events[event_id].update(body)
        return self.events[event_id]

    def close(self) -> None:
        self.closed += 1


async def call(path: Path, tool: str, google: FakeGoogle | None, cal: str | None = FAM, **args: Any) -> dict:
    mcp = FastMCP("t")
    tools_events.register(mcp, path, gcal_factory=(lambda: google) if google else None, events_calendar_id=cal,
                          today=lambda: TODAY, now=lambda: NOW)
    async with Client(mcp) as c:
        result = await c.call_tool(tool, args)
    assert result.structured_content is not None
    return result.structured_content


def rows(path: Path) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT gcal_id, start_utc, end_utc, all_day, kind, title FROM calendar_event").fetchall()
    finally:
        conn.close()


@pytest.mark.anyio
async def test_add_list_move_all_day(path: Path) -> None:
    g = FakeGoogle()
    out = await call(path, "add_big_event", g, title="Sardegna", start_date="2027-07-10", end_date="2027-07-17")
    assert out["status"] == "created"
    assert g.events["e1"]["end"] == {"date": "2027-07-18"}  # Google's end is exclusive
    assert rows(path) == [("e1", "2027-07-10T00:00:00Z", "2027-07-18T00:00:00Z", 1, "big", "Sardegna")]
    assert out["event"]["end_date"] == "2027-07-17" and g.closed == 1

    again = await call(path, "add_big_event", g, title="Sardegna", start_date="2027-07-10")
    assert again["status"] == "existing" and len(g.events) == 1

    listed = await call(path, "list_big_events", None)
    assert [e["event_id"] for e in listed["events"]] == ["e1"]
    assert listed["events"][0]["days_until"] == 208

    moved = await call(path, "move_big_event", g, event_id="e1", new_start_date="2027-07-24", reason="ferry")
    assert moved["status"] == "moved" and moved["previous"]["start_date"] == "2027-07-10"
    assert moved["event"]["start_date"] == "2027-07-24" and moved["event"]["end_date"] == "2027-07-31"
    conn = sqlite3.connect(path)
    actions = [r[0] for r in conn.execute("SELECT action FROM audit WHERE entity = 'calendar_event' ORDER BY id")]
    conn.close()
    assert actions == ["create", "move"]


@pytest.mark.anyio
async def test_timed_event_in_rome_time(path: Path) -> None:
    g = FakeGoogle()
    out = await call(path, "add_big_event", g, title="Concerto", start_date="2026-12-20",
                     start_time="21:00", end_time="23:30")
    assert g.events["e1"]["start"]["dateTime"] == "2026-12-20T21:00:00+01:00"
    assert rows(path)[0][1:4] == ("2026-12-20T20:00:00Z", "2026-12-20T22:30:00Z", 0)
    assert out["event"]["time"] == "21:00-23:30"


@pytest.mark.anyio
async def test_errors_write_nothing(path: Path) -> None:
    assert "not configured" in (await call(path, "add_big_event", None, title="X", start_date="2027-01-01"))["error"]
    assert "not configured" in (await call(path, "add_big_event", FakeGoogle(), cal=None, title="X",
                                           start_date="2027-01-01"))["error"]
    assert "403" in (await call(path, "add_big_event", FakeGoogle(fail=True), title="X",
                                start_date="2027-01-01"))["error"]
    assert "YYYY-MM-DD" in (await call(path, "add_big_event", FakeGoogle(), title="X", start_date="1/1"))["error"]
    assert "before" in (await call(path, "add_big_event", FakeGoogle(), title="X", start_date="2027-01-02",
                                   end_date="2027-01-01"))["error"]
    assert "no big event" in (await call(path, "move_big_event", FakeGoogle(), event_id="nope",
                                         new_start_date="2027-01-01"))["error"]
    assert rows(path) == []
