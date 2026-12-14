-- 007: focus and writing sessions from the Mac (Raycast Focus + Scrittura sprints).
-- One row per focus session. The Mac records planned minutes at start; the nightly
-- reconcile against Raycast's focus history (coach.store.focus) fills the real minutes.
-- Timestamps are UTC ISO-8601; local_date is the Europe/Rome day of started_utc.

CREATE TABLE IF NOT EXISTS focus_session (
    id INTEGER PRIMARY KEY,
    client_ref TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('focus', 'writing')),
    mode TEXT NOT NULL CHECK (mode IN ('deepwork', 'inbox', 'shutdown', 'scrittura', 'unknown')),
    started_utc TEXT NOT NULL,
    ended_utc TEXT,
    local_date TEXT NOT NULL,
    planned_min INTEGER CHECK (planned_min IS NULL OR planned_min BETWEEN 0 AND 1440),
    actual_min INTEGER CHECK (actual_min IS NULL OR actual_min BETWEEN 0 AND 1440),
    actual_source TEXT CHECK (actual_source IS NULL OR actual_source IN ('client', 'raycast')),
    status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned', 'confirmed', 'aborted')),
    words INTEGER CHECK (words IS NULL OR words >= 0),
    blocks INTEGER CHECK (blocks IS NULL OR blocks >= 0),  -- distracting apps/sites blocked
    raycast_start_utc TEXT UNIQUE,                         -- the Raycast session this row matched
    source TEXT NOT NULL,                                  -- 'raycast-ext' | 'raycast-history'
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS focus_session_day ON focus_session(local_date);
CREATE INDEX IF NOT EXISTS focus_session_start ON focus_session(started_utc);
