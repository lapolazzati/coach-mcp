"""Google Calendar v3 over httpx, authenticated as a Workspace user via service-account DWD.

The service account impersonates ``google_subject``; every calendar it reads or writes must
be visible to that user (the family big-events calendar is shared to it with edit rights).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

BASE_URL = "https://www.googleapis.com/calendar/v3"
SCOPES = ("https://www.googleapis.com/auth/calendar.events",)
PAGE_SIZE = 250
MAX_PAGES = 20

TokenProvider = Callable[[], str]


class GCalError(RuntimeError):
    pass


def _sa_token_provider(info: dict[str, Any], subject: str) -> TokenProvider:
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_info(
        info, scopes=list(SCOPES), subject=subject)

    def token() -> str:
        if not creds.valid:
            creds.refresh(Request())
        return str(creds.token)

    return token


def _iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


class GCalClient:
    def __init__(self, token: TokenProvider, *, base_url: str = BASE_URL,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._token = token
        self._http = httpx.Client(base_url=base_url, timeout=20.0, transport=transport)

    @classmethod
    def from_settings(cls, settings: Any) -> GCalClient | None:
        """None when no service account is configured (the sync and tools then stay idle)."""
        raw = settings.google_sa_json
        if raw is None:
            return None
        try:
            info = json.loads(raw.get_secret_value())
        except ValueError as exc:
            raise GCalError("GOOGLE_SA_JSON is not valid JSON") from exc
        return cls(_sa_token_provider(info, settings.google_subject))

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, path: str, **kw: Any) -> Any:
        res = self._http.request(method, path, headers={"Authorization": f"Bearer {self._token()}"}, **kw)
        if res.status_code >= 400:
            # the body names the problem (403 not shared, 404 unknown id); never echo the token
            raise GCalError(f"Google Calendar {method} {path}: HTTP {res.status_code} {res.text[:200]}")
        return res.json() if res.content else None

    @staticmethod
    def _events(calendar_id: str) -> str:
        return f"/calendars/{quote(calendar_id, safe='')}/events"

    def list_events(self, calendar_id: str, time_min: datetime, time_max: datetime) -> list[dict]:
        """Single (expanded) events overlapping the window, cancelled ones included."""
        params: dict[str, Any] = {"timeMin": _iso(time_min), "timeMax": _iso(time_max), "singleEvents": "true",
                                  "showDeleted": "true", "maxResults": PAGE_SIZE}
        out: list[dict] = []
        for _ in range(MAX_PAGES):
            data = self._call("GET", self._events(calendar_id), params=params) or {}
            out.extend(e for e in data.get("items") or [] if isinstance(e, dict))
            page = data.get("nextPageToken")
            if not page:
                break
            params = {**params, "pageToken": page}
        return out

    def insert_event(self, calendar_id: str, body: dict) -> dict:
        return dict(self._call("POST", self._events(calendar_id), json=body))

    def patch_event(self, calendar_id: str, event_id: str, body: dict) -> dict:
        return dict(self._call("PATCH", f"{self._events(calendar_id)}/{quote(event_id, safe='')}", json=body))
