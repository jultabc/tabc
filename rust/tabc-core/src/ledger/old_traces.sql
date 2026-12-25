-- What ledgers begun before 0.2 may still hold, as those versions declared it. Only the parts
-- named in old_traces.rs count; the rest of a table is left out here.
CREATE TABLE messages (
    sender_verified INTEGER NOT NULL DEFAULT 0,
    verify_reason   TEXT NOT NULL DEFAULT 'legacy'
);
CREATE TABLE sig_rejects (
    id            INTEGER PRIMARY KEY,
    at            TEXT NOT NULL,
    mid           TEXT,
    sender_id     TEXT NOT NULL,
    recipients    TEXT,
    verify_reason TEXT NOT NULL,
    subject       TEXT
);
CREATE TABLE tab_routes (
    target     TEXT NOT NULL,
    revoked_at TEXT
);
CREATE UNIQUE INDEX ux_tab_routes_target_active
    ON tab_routes(target) WHERE revoked_at IS NULL;
