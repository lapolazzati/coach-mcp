"""Focus ingest from the Mac, served by the dashboard container over Tailscale.

POST /api/focus/sessions  (Authorization: Bearer $COACH_INGEST_TOKEN)
    {"sessions": [{client_ref, kind, mode, started_utc, planned_min?, actual_min?, ended_utc?, words?}, ...]}
    Each item is applied on its own: the reply lists a status per item
    (created / updated / unchanged / conflict / invalid), so the client drops
    what landed and keeps only what can still succeed.
GET  /api/focus/grid?year=YYYY  the year grid (no token: same exposure as the dashboard).
"""

from __future__ import annotations

import hmac
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

from coach.store import focus
from coach.store.db import connect_write, today_local

MAX_BATCH = 200


class SessionIn(BaseModel):
    client_ref: str
    kind: str
    mode: str
    started_utc: str
    planned_min: int | None = None
    actual_min: int | None = None
    ended_utc: str | None = None
    words: int | None = None


class Batch(BaseModel):
    sessions: list[SessionIn] = Field(max_length=MAX_BATCH)


def build_router(db_path: Path, token: Callable[[], str | None],
                 now: Callable[[], datetime] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/focus")

    def check(authorization: str | None) -> None:
        expected = token()
        if not expected:
            raise HTTPException(503, "focus ingest is not configured")
        scheme, _, given = (authorization or "").partition(" ")
        if scheme != "Bearer" or not hmac.compare_digest(given.encode(), expected.encode()):
            raise HTTPException(401, "bad token")

    @router.post("/sessions")
    def post_sessions(batch: Batch, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        check(authorization)
        results: list[dict[str, Any]] = []
        conn = connect_write(db_path)
        try:
            for item in batch.sessions:
                try:
                    res = focus.record_session(conn, **item.model_dump(), now=now() if now else None)
                    results.append({"client_ref": item.client_ref, "status": res.status, "id": res.row["id"]})
                except focus.FocusConflict as exc:
                    results.append({"client_ref": item.client_ref, "status": "conflict", "error": str(exc)})
                except ValueError as exc:
                    results.append({"client_ref": item.client_ref, "status": "invalid", "error": str(exc)})
        finally:
            conn.close()
        return {"results": results}

    @router.get("/grid")
    def grid(year: int | None = Query(default=None, ge=2020, le=2100)) -> dict[str, Any]:
        today = today_local()
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return focus.year_grid(conn, year or today.year, today)
        finally:
            conn.close()

    return router
