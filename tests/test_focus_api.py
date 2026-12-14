"""Focus over HTTP (POST /api/focus/sessions, GET /api/focus/grid) and the MCP tools get_focus / reconcile_focus."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP

from coach.db.migrate import migrate
from coach.mcp import tools_read, tools_write
from coach.store.db import connect_write, fetch_all
from coach.web.ingest import MAX_BATCH, build_router

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)
TODAY = date(2026, 12, 14)
TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "coach.db"
    conn = connect_write(path)
    migrate(conn)
    conn.close()
    yield path


def client(path: Path, token: str | None = TOKEN) -> TestClient:
    app = FastAPI()
    app.include_router(build_router(path, lambda: token, now=lambda: NOW))
    return TestClient(app)


def item(ref: str = "r1", **over: Any) -> dict[str, Any]:
    return {"client_ref": ref, "kind": "focus", "mode": "deepwork", "started_utc": "2026-12-14T09:00:00Z",
            "planned_min": 90, **over}


def rows(path: Path) -> list[dict]:
    conn = sqlite3.connect(path)
    try:
        return fetch_all(conn, "SELECT * FROM focus_session ORDER BY id")
    finally:
        conn.close()


# --- HTTP -------------------------------------------------------------------


@pytest.mark.parametrize("headers,status", [
    ({}, 401), ({"Authorization": "Bearer nope"}, 401), ({"Authorization": TOKEN}, 401),
    ({"Authorization": f"bearer {TOKEN}"}, 401), ({"Authorization": f"Basic {TOKEN}"}, 401),
])
def test_post_requires_exact_bearer(db, headers, status):
    r = client(db).post("/api/focus/sessions", json={"sessions": [item()]}, headers=headers)
    assert r.status_code == status
    assert rows(db) == []


def test_post_503_when_token_unset(db):
    for token in (None, ""):
        r = client(db, token).post("/api/focus/sessions", json={"sessions": [item()]}, headers=AUTH)
        assert r.status_code == 503


def test_post_batch_reports_per_item(db):
    c = client(db)
    r = c.post("/api/focus/sessions", headers=AUTH, json={"sessions": [
        item("ok"), item("bad", mode="party"), item("ok2", kind="writing", mode="scrittura", planned_min=25)]})
    assert r.status_code == 200
    assert [x["status"] for x in r.json()["results"]] == ["created", "invalid", "created"]
    r = c.post("/api/focus/sessions", headers=AUTH, json={"sessions": [
        item("ok"), item("ok", mode="inbox"), item("ok2", kind="writing", mode="scrittura", actual_min=22, words=300)]})
    assert [x["status"] for x in r.json()["results"]] == ["unchanged", "conflict", "updated"]
    assert len(rows(db)) == 2


def test_post_rejects_oversized_batch(db):
    r = client(db).post("/api/focus/sessions", headers=AUTH,
                        json={"sessions": [item(f"r{i}") for i in range(MAX_BATCH + 1)]})
    assert r.status_code == 422
    assert rows(db) == []


def test_grid_endpoint(db):
    c = client(db)
    c.post("/api/focus/sessions", headers=AUTH, json={"sessions": [item()]})
    g = c.get("/api/focus/grid", params={"year": 2026}).json()
    assert len(g["days"]) == 365
    assert g["totals"]["minutes"] == 90
    assert c.get("/api/focus/grid", params={"year": 1999}).status_code == 422


def test_main_app_mounts_focus_router(db, monkeypatch):
    monkeypatch.setenv("COACH_DB_PATH", str(db))
    monkeypatch.setenv("COACH_INGEST_TOKEN", TOKEN)
    from coach import config
    config.get_settings.cache_clear()
    try:
        from coach.main import build_app
        with TestClient(build_app()) as c:
            assert c.post("/api/focus/sessions", headers=AUTH, json={"sessions": [item()]}).status_code == 200
            assert c.post("/api/focus/sessions", json={"sessions": [item()]}).status_code == 401
    finally:
        config.get_settings.cache_clear()


# --- MCP --------------------------------------------------------------------


def mcp_server(path: Path) -> FastMCP:
    mcp = FastMCP("t")
    tools_read.register(mcp, path, today=lambda: TODAY, now=lambda: NOW)
    tools_write.register(mcp, path, today=lambda: TODAY, now=lambda: NOW)
    return mcp


async def call(path: Path, tool: str, **args: Any) -> dict[str, Any]:
    async with Client(mcp_server(path)) as c:
        result = await c.call_tool(tool, args)
    assert result.structured_content is not None
    return result.structured_content


@pytest.mark.anyio
async def test_reconcile_then_get_focus(db):
    client(db).post("/api/focus/sessions", headers=AUTH,
                    json={"sessions": [item(started_utc="2026-12-12T09:00:00Z")]})
    out = await call(db, "reconcile_focus", since="2026-12-07T00:00:00Z", sessions=[
        {"startDate": "2026-12-12T09:00:30.000Z", "durationInSeconds": 3000, "blockEvents": [{}, {}]},
        {"startDate": "2026-12-13T15:00:00.000Z", "durationInSeconds": 1800, "blockEvents": []},
    ])
    assert (out["matched"], out["inserted"]) == (1, 1)
    assert out["summary"].startswith("Focus reconciled: 1 matched, 1 inserted")
    g = await call(db, "get_focus")
    assert g["year"] == 2026
    assert [d["date"] for d in g["days"]] == ["2026-12-12", "2026-12-13"]
    assert g["totals"]["minutes"] == 80 and g["totals"]["by_mode"] == {"deepwork": 50, "unknown": 30}
    assert g["streak"]["current"] == 2
    assert g["months"]["2026-12"] == 80
    assert g["truncated"] is False


@pytest.mark.anyio
async def test_mcp_errors(db):
    assert "error" in await call(db, "get_focus", year=2019)
    assert "error" in await call(db, "reconcile_focus", since="yesterday", sessions=[])
