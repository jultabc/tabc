PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS observations (
    recipient     TEXT NOT NULL,
    message_id    TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (recipient, message_id)
);
CREATE TABLE IF NOT EXISTS rings (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL,
    high_id   INTEGER NOT NULL,
    unread    INTEGER NOT NULL,
    mode      TEXT NOT NULL,
    outcome   TEXT,
    at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rings_sup ON rings(recipient, outcome, high_id);
CREATE TABLE IF NOT EXISTS rounds (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    mode       TEXT NOT NULL,
    status     TEXT NOT NULL,
    recipients INTEGER,
    unread     INTEGER,
    would_ring INTEGER,
    err        TEXT
);
CREATE INDEX IF NOT EXISTS idx_rounds_at ON rounds(at);
CREATE TABLE IF NOT EXISTS starts (
    id      INTEGER PRIMARY KEY,
    at      TEXT NOT NULL,
    mode    TEXT NOT NULL,
    pid     INTEGER,
    ppid    INTEGER,
    os_user TEXT,
    by_who  TEXT,
    why     TEXT
);
