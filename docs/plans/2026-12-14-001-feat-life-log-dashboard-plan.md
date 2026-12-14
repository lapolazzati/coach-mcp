---
artifact_contract: ce-unified-plan/v1
artifact_readiness: implemented
product_contract_source: ce-brainstorm
status: Active
---

# Life log dashboard

## Product contract
- `/` becomes the Log: monospace ledger, hour grid per day (C1 · grid + margin), colour per kind (training, meetings, focus, big events), writing-first margin notes.
- Calendar context per day: meeting count and blocks from Google Calendar; family "big events" calendar (filled at Christmas) shown as banners and next-event header.
- Race countdown with CTL/ATL/TSB when the next big event is the race.
- Old dashboard moves to `/fitness`.
- MCP: `add_big_event`, `list_big_events`, `move_big_event`.
- Garmin daily kcal (active + resting).

## Implementation (feat/life-log)
- Migration 008: daily kcal; `calendar_event` table. `REQUIRED_SCHEMA_VERSION=8`.
- `coach/integrations/gcal.py`: service-account client (list/insert/patch).
- `coach/ingest/gcal_sync.py`: 30-min job; meetings -35d/+30d, big events -35d/+800d; missing rows marked cancelled; declined excluded.
- All-day events stored as wall date `T00:00:00Z`, exclusive end; rendered Rome midnight to midnight.
- `coach/mcp/tools_events.py`: writes Google first, then local upsert + audit.
- `coach/web/log.py` + templates: log view; `/fitness` keeps the old dashboard.

## Rollout
1. Set `GOOGLE_SA_JSON` (domain-wide delegation for the calendar owner) and `GOOGLE_EVENTS_CALENDAR_ID` (family calendar shared with edit rights).
2. Deploy: app lifespan runs migration 008 on the prod DB automatically — needs explicit approval and a DB backup first.
3. Verify: `sync_state` key `gcal` updates, `calendar_event` row counts match Google for this week, `/` renders today.

## Tests
pytest (500 passed), ruff clean, mypy clean except pre-existing `garmin_sync.py:248`.
