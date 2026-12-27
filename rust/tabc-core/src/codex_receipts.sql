CREATE TABLE IF NOT EXISTS codex_threads (
    thread_id TEXT PRIMARY KEY,
    phase TEXT NOT NULL,
    next_item_seq INTEGER NOT NULL DEFAULT 1,
    held_item_seq INTEGER,
    held_client_msg_id TEXT,
    held_added_at REAL,
    submission_id TEXT,
    body_hash TEXT,
    intent_item_seq INTEGER,
    intent_version INTEGER,
    intent_client_msg_id TEXT,
    intent_added_at REAL,
    intent_reason TEXT,
    server TEXT,
    noted TEXT,
    refused_hash TEXT,
    refused_at REAL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS codex_thread_nodes (
    thread_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0,
    prev_notified INTEGER NOT NULL DEFAULT 0,
    in_item INTEGER NOT NULL DEFAULT 0,
    eligible INTEGER NOT NULL DEFAULT 0,
    fence_item_seq INTEGER,
    fence_version INTEGER,
    gone_floor INTEGER,
    PRIMARY KEY (thread_id, node_id)
);
CREATE TABLE IF NOT EXISTS codex_item_versions (
    thread_id TEXT NOT NULL,
    item_seq INTEGER NOT NULL,
    version INTEGER NOT NULL,
    client_msg_id TEXT NOT NULL,
    submission_id TEXT,
    text TEXT NOT NULL,
    highs TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('intent','confirmed')),
    created_at REAL NOT NULL,
    PRIMARY KEY (thread_id, item_seq, version)
);
CREATE TABLE IF NOT EXISTS codex_thread_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT,
    at REAL NOT NULL
);
