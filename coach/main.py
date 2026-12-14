"""Production entry point: migrate, then serve the dashboard plus /healthz.

    uvicorn coach.main:app --host <tailscale-ip> --port 8000
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from coach.config import get_settings
from coach.db import migrate as db_migrate
from coach.integrations.garmin import GarminClient
from coach.integrations.gcal import GCalClient, GCalError
from coach.integrations.intervals import IntervalsClient
from coach.jobs.scheduler import build_scheduler
from coach.store import db as store_db
from coach.web.app import create_app
from coach.web.ingest import build_router as build_focus_router

log = logging.getLogger(__name__)


def build_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        conn = db_migrate.connect(settings.coach_db_path)
        try:
            db_migrate.migrate(conn)
        finally:
            conn.close()
        scheduler = None
        if settings.coach_scheduler_enabled:
            # one Garmin client for the process, so its 24h bearer token is reused across runs
            garmin = GarminClient.from_settings(settings) if settings.garmin_personal_api_key else None
            try:
                gcal = GCalClient.from_settings(settings)
            except GCalError:
                log.exception("google calendar: bad GOOGLE_SA_JSON, calendar sync off")
                gcal = None
            scheduler = build_scheduler(settings, lambda: store_db.connect_write(settings.coach_db_path),
                                        lambda: IntervalsClient.from_settings(settings),
                                        garmin_factory=(lambda: garmin) if garmin else None,
                                        gcal_factory=(lambda: gcal) if gcal else None)
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)

    app = create_app(settings.coach_db_path)
    app.router.lifespan_context = lifespan

    def ingest_token() -> str | None:
        secret = settings.coach_ingest_token
        return secret.get_secret_value() if secret else None

    app.include_router(build_focus_router(settings.coach_db_path, ingest_token))

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        try:
            conn = sqlite3.connect(f"file:{settings.coach_db_path}?mode=ro", uri=True)
            try:
                version = db_migrate.current_version(conn)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return JSONResponse({"ok": False, "db": str(exc)}, status_code=503)
        return JSONResponse({
            "ok": True,
            "schema_version": version,
            "intervals_configured": bool(settings.intervals_api_key and settings.intervals_athlete_id),
            "garmin_key_expires": settings.garmin_personal_api_key_expires.isoformat()
            if settings.garmin_personal_api_key_expires else None,
        })

    return app


app = build_app()
