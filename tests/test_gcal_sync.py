import sqlite3
from datetime import UTC, datetime

import httpx
import pytest

from coach.ingest import gcal_sync
from coach.ingest.garmin_export import ensure_schema
from coach.integrations.gcal import GCalClient, GCalError

AT = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    ensure_schema(conn)
    yield conn
    conn.close()


def _rows(db):
    return {r[0]: r[1:] for r in db.execute(
        "SELECT gcal_id, start_utc, end_utc, all_day, kind, status, attendee_count, busy FROM calendar_event")}


MEETING = {"id": "m1", "status": "confirmed", "summary": "Standup",
           "start": {"dateTime": "2026-12-14T10:00:00+01:00"}, "end": {"dateTime": "2026-12-14T10:30:00+01:00"},
           "attendees": [{"email": "a@x", "self": True, "responseStatus": "accepted"}, {"email": "b@x"}]}
SOLO = {"id": "p1", "summary": "Dentist", "transparency": "transparent",
        "start": {"dateTime": "2026-12-15T08:00:00Z"}, "end": {"dateTime": "2026-12-15T09:00:00Z"}}
DECLINED = {**MEETING, "id": "d1",
            "attendees": [{"email": "a@x", "self": True, "responseStatus": "declined"}, {"email": "b@x"}]}
TRIP = {"id": "t1", "summary": "Dolomiti", "start": {"date": "2026-12-26"}, "end": {"date": "2026-12-30"}}


def test_parse_event_kinds_and_times():
    m = gcal_sync.parse_event(MEETING, "primary", big=False)
    assert m is not None
    assert (m["start_utc"], m["end_utc"], m["kind"], m["attendee_count"], m["busy"]) == (
        "2026-12-14T09:00:00Z", "2026-12-14T09:30:00Z", "meeting", 2, 1)
    p = gcal_sync.parse_event(SOLO, "primary", big=False)
    assert p is not None and (p["kind"], p["busy"]) == ("personal", 0)
    assert gcal_sync.parse_event(DECLINED, "primary", big=False)["status"] == "declined"  # type: ignore[index]
    t = gcal_sync.parse_event(TRIP, "fam", big=True)
    assert t is not None
    assert (t["start_utc"], t["end_utc"], t["all_day"], t["kind"]) == (
        "2026-12-26T00:00:00Z", "2026-12-30T00:00:00Z", 1, "big")
    assert gcal_sync.parse_event({"summary": "no id"}, "primary", big=False) is None


class FakeCal:
    def __init__(self, by_cal):
        self.by_cal = by_cal
        self.calls = []

    def list_events(self, calendar_id, time_min, time_max):
        self.calls.append((calendar_id, time_min, time_max))
        return self.by_cal.get(calendar_id, [])


def test_sync_upserts_updates_and_cancels(db):
    cal = FakeCal({"primary": [MEETING, SOLO], "fam": [TRIP]})
    assert gcal_sync.sync(db, cal, ["primary"], "fam", AT) == {"primary": 2, "fam": 1}
    rows = _rows(db)
    assert rows["m1"][3:5] == ("meeting", "confirmed") and rows["t1"][3] == "big"
    # the events calendar is read far ahead, meetings only a month
    assert cal.calls[0][2] < cal.calls[1][2]
    assert db.execute("SELECT value FROM sync_state WHERE key = 'gcal'").fetchone() == ("2026-12-14T09:00:00Z",)

    moved = {**MEETING, "start": {"dateTime": "2026-12-14T11:00:00+01:00"},
             "end": {"dateTime": "2026-12-14T11:30:00+01:00"}}
    gone = {"id": "p1", "status": "cancelled"}  # a deleted instance: no times
    gcal_sync.sync(db, FakeCal({"primary": [moved, gone], "fam": []}), ["primary"], "fam", AT)
    rows = _rows(db)
    assert rows["m1"][0] == "2026-12-14T10:00:00Z"
    assert rows["p1"][4] == "cancelled"
    assert rows["t1"][4] == "cancelled"  # vanished from Google -> cancelled here
    assert db.execute("SELECT count(*) FROM calendar_event").fetchone()[0] == 3


def test_sync_error_commits_nothing(db):
    class Boom(FakeCal):
        def list_events(self, calendar_id, time_min, time_max):
            if calendar_id == "fam":
                raise GCalError("HTTP 403")
            return [MEETING]

    with pytest.raises(GCalError):
        gcal_sync.sync(db, Boom({}), ["primary"], "fam", AT)
    db.rollback()
    assert db.execute("SELECT count(*) FROM calendar_event").fetchone()[0] == 0


def test_events_calendar_not_synced_twice(db):
    cal = FakeCal({"fam": [TRIP]})
    gcal_sync.sync(db, cal, ["primary", "fam"], "fam", AT)
    assert [c[0] for c in cal.calls] == ["primary", "fam"]


def test_client_paginates_and_hides_token():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        assert req.headers["Authorization"] == "Bearer tok"
        if "fail" in req.url.path:
            return httpx.Response(403, text="forbidden")
        if req.url.params.get("pageToken") == "2":
            return httpx.Response(200, json={"items": [{"id": "b"}]})
        return httpx.Response(200, json={"items": [{"id": "a"}], "nextPageToken": "2"})

    client = GCalClient(lambda: "tok", transport=httpx.MockTransport(handler))
    got = client.list_events("fam@group.calendar.google.com", AT, AT)
    assert [e["id"] for e in got] == ["a", "b"]
    assert "fam%40group.calendar.google.com" in str(seen[0].url)
    assert seen[0].url.params["singleEvents"] == "true"
    with pytest.raises(GCalError) as err:
        client.list_events("fail", AT, AT)
    assert "403" in str(err.value) and "tok" not in str(err.value)


def test_client_from_settings():
    class S:
        google_sa_json = None
        google_subject = "me@x"

    assert GCalClient.from_settings(S()) is None

    class Bad(S):
        class google_sa_json:
            @staticmethod
            def get_secret_value():
                return "{not json"

    with pytest.raises(GCalError):
        GCalClient.from_settings(Bad())
