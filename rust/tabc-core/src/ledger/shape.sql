-- The shape of a new ledger made by tabc 0.3.1: tables, columns, indexes and foreign keys.
-- Run only in an empty database.
CREATE TABLE nodes (
    node_id              TEXT PRIMARY KEY,
    instance_id          TEXT,
    boot_id              TEXT,
    boot_at              TEXT,
    kind                 TEXT,
    protocol_version     TEXT NOT NULL DEFAULT 'tabus.v1',
    capabilities         TEXT NOT NULL DEFAULT '{}',
    last_heartbeat_at    TEXT NOT NULL,
    activity_status      TEXT CHECK (activity_status IN ('busy', 'idle')),
    activity_updated_at  TEXT,
    registered_at        TEXT NOT NULL,
    owner_email          TEXT,
    owner_email_verified INTEGER NOT NULL DEFAULT 0,
    node_pubkey          TEXT,
    dnd                  INTEGER NOT NULL DEFAULT 0,
    snooze_until         TEXT,
    is_program           INTEGER NOT NULL DEFAULT 0,
    is_team              INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE removed_nodes (
    node_id    TEXT PRIMARY KEY,
    removed_at TEXT NOT NULL
);
CREATE TABLE removals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id    TEXT NOT NULL,
    removed_by TEXT,
    at         TEXT NOT NULL,
    mode       TEXT NOT NULL
);
CREATE TABLE key_rotations (
    node_id    TEXT NOT NULL,
    old_pubkey TEXT,
    new_pubkey TEXT NOT NULL,
    rotated_by TEXT NOT NULL,
    at         TEXT NOT NULL
);
CREATE TABLE tacs (
    tac_id        TEXT PRIMARY KEY,
    label         TEXT,
    name          TEXT,
    name_key      TEXT,
    created_at    TEXT NOT NULL,
    created_by    TEXT,
    closed_at     TEXT,
    close_summary TEXT,
    closed_by     TEXT
);
CREATE UNIQUE INDEX ux_tacs_name_key ON tacs(name_key);
CREATE TABLE tac_name_changes (
    tac_id     TEXT NOT NULL,
    old_name   TEXT NOT NULL,
    new_name   TEXT NOT NULL,
    changed_by TEXT,
    changed_at TEXT NOT NULL
);
CREATE TABLE tac_legacy_ids (
    old_id      TEXT PRIMARY KEY,
    tac_id      TEXT NOT NULL UNIQUE REFERENCES tacs(tac_id),
    migrated_at TEXT NOT NULL
);
CREATE TABLE tac_members (
    tac_id         TEXT NOT NULL,
    member_node_id TEXT NOT NULL,
    added_at       TEXT NOT NULL,
    added_by       TEXT,
    PRIMARY KEY (tac_id, member_node_id)
);
CREATE INDEX idx_tac_members_grp ON tac_members(tac_id);
CREATE TABLE tac_links (
    child_tac  TEXT NOT NULL REFERENCES tacs(tac_id),
    parent_tac TEXT NOT NULL REFERENCES tacs(tac_id),
    linked_at  TEXT NOT NULL,
    linked_by  TEXT,
    PRIMARY KEY (child_tac, parent_tac)
);
CREATE INDEX idx_tac_links_parent ON tac_links(parent_tac);
CREATE TABLE messages (
    id             TEXT PRIMARY KEY,
    sender_id      TEXT NOT NULL REFERENCES nodes(node_id),
    client_ts      TEXT,
    accepted_at    TEXT NOT NULL,
    subject        TEXT NOT NULL,
    body           TEXT NOT NULL,
    body_hash      TEXT NOT NULL,
    reply_to       TEXT REFERENCES messages(id),
    thread_id      TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT 'tabus.v1',
    expires_at     TEXT,
    priority       TEXT NOT NULL DEFAULT 'next'
                   CHECK (priority IN ('now', 'next', 'batch')),
    tac_id         TEXT,
    broadcast      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_messages_thread ON messages(thread_id, accepted_at);
CREATE INDEX idx_messages_tac ON messages(tac_id, accepted_at);
CREATE TABLE deliveries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id   TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    recipient_id TEXT NOT NULL REFERENCES nodes(node_id),
    state        TEXT NOT NULL DEFAULT 'ACCEPTED'
                 CHECK (state IN ('ACCEPTED', 'CLAIMED', 'INJECTED', 'READ', 'PROCESSED',
                                  'QUARANTINED', 'DEAD')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    lease_until  TEXT,
    claimed_by   TEXT,
    injected_at  TEXT,
    read_at      TEXT,
    processed_at TEXT,
    last_error   TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (message_id, recipient_id)
);
CREATE INDEX idx_deliveries_pull ON deliveries(recipient_id, state, created_at);
CREATE TABLE tab_routes (
    node_id             TEXT PRIMARY KEY REFERENCES nodes(node_id),
    adapter             TEXT NOT NULL,
    target              TEXT NOT NULL,
    host_id             TEXT,
    registered_at       TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL,
    revoked_at          TEXT,
    provenance_verified INTEGER NOT NULL DEFAULT 0,
    auto_enter          INTEGER NOT NULL DEFAULT 0 CHECK (auto_enter IN (0, 1))
);
CREATE UNIQUE INDEX ux_tab_routes_target_active
    ON tab_routes(COALESCE(host_id, ''), target) WHERE revoked_at IS NULL;
CREATE TABLE mailbox_opens (
    node      TEXT PRIMARY KEY,
    opened_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE messages_fts
    USING fts5(subject, body, content='messages', content_rowid='rowid');
