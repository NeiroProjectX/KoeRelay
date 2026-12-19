from __future__ import annotations

import sqlite3

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA temp_store = MEMORY;
PRAGMA journal_size_limit = 16777216;
PRAGMA wal_autocheckpoint = 1000;

CREATE TABLE IF NOT EXISTS channel_state (
    chat_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    alias_tag TEXT NOT NULL DEFAULT '',
    last_msg_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS circles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    anchor_msg_id INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    rj_code TEXT,
    source_id TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'telegram',
    title TEXT NOT NULL,
    raw_text TEXT NOT NULL DEFAULT '',
    circle_id INTEGER REFERENCES circles(id) ON DELETE SET NULL,
    circle_name TEXT NOT NULL DEFAULT '',
    age TEXT NOT NULL DEFAULT 'adult',
    nsfw INTEGER NOT NULL DEFAULT 1,
    release_date TEXT NOT NULL,
    has_subtitle INTEGER NOT NULL DEFAULT 0,
    duration INTEGER NOT NULL DEFAULT 0,
    rate_average_2dp REAL,
    dl_count INTEGER NOT NULL DEFAULT 0,
    price INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    rate_count INTEGER NOT NULL DEFAULT 0,
    cover_msg_id INTEGER,
    cover_kind TEXT,
    manual_edited INTEGER NOT NULL DEFAULT 0,
    dlsite_status TEXT NOT NULL DEFAULT 'pending',
    dlsite_fetched_at INTEGER NOT NULL DEFAULT 0,
    dlsite_retry_count INTEGER NOT NULL DEFAULT 0,
    dlsite_cover_url TEXT NOT NULL DEFAULT '',
    dir_mode TEXT NOT NULL DEFAULT 'auto',
    dir_folder_name TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(chat_id, anchor_msg_id)
);

CREATE INDEX IF NOT EXISTS idx_works_created_at ON works(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_works_release_date ON works(release_date DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_works_rj_code ON works(rj_code);
CREATE INDEX IF NOT EXISTS idx_works_nsfw ON works(nsfw);
CREATE INDEX IF NOT EXISTS idx_works_state ON works(chat_id, state);

CREATE TABLE IF NOT EXISTS channel_messages (
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    grouped_id INTEGER,
    date_ts INTEGER NOT NULL,
    edit_date_ts INTEGER,
    text TEXT NOT NULL DEFAULT '',
    msg_kind TEXT NOT NULL,
    media_json TEXT,
    work_id INTEGER REFERENCES works(id) ON DELETE SET NULL,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, msg_id)
);

CREATE INDEX IF NOT EXISTS idx_channel_messages_work ON channel_messages(work_id, msg_id);
CREATE INDEX IF NOT EXISTS idx_channel_messages_group ON channel_messages(chat_id, grouped_id);

CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    file_index INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    media_kind TEXT NOT NULL,
    title TEXT NOT NULL,
    folder_path TEXT NOT NULL DEFAULT '',
    ext TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0.0,
    tg_type TEXT NOT NULL DEFAULT 'document',
    doc_id INTEGER NOT NULL,
    access_hash INTEGER NOT NULL,
    dc_id INTEGER NOT NULL,
    file_reference BLOB NOT NULL,
    file_ref_updated_at INTEGER NOT NULL,
    thumb_size_type TEXT NOT NULL DEFAULT '',
    UNIQUE(work_id, file_index)
);

CREATE INDEX IF NOT EXISTS idx_tracks_work ON tracks(work_id, file_index);
CREATE INDEX IF NOT EXISTS idx_tracks_msg ON tracks(chat_id, msg_id);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS work_tags (
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (work_id, tag_id)
);

CREATE INDEX IF NOT EXISTS idx_work_tags_tag ON work_tags(tag_id, work_id);

CREATE TABLE IF NOT EXISTS vas (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS work_vas (
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    va_id TEXT NOT NULL REFERENCES vas(id) ON DELETE CASCADE,
    PRIMARY KEY (work_id, va_id)
);

CREATE INDEX IF NOT EXISTS idx_work_vas_va ON work_vas(va_id, work_id);

CREATE TABLE IF NOT EXISTS user_reviews (
    user_name TEXT NOT NULL,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    progress TEXT,
    rating INTEGER,
    review_text TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_name, work_id)
);

CREATE TABLE IF NOT EXISTS playlists (
    id TEXT PRIMARY KEY,
    user_name TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    privacy INTEGER NOT NULL DEFAULT 0,
    locale TEXT NOT NULL DEFAULT 'zh-CN',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_playlists_user ON playlists(user_name, updated_at DESC);

CREATE TABLE IF NOT EXISTS playlist_works (
    playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    PRIMARY KEY (playlist_id, work_id)
);

CREATE INDEX IF NOT EXISTS idx_playlist_works_list ON playlist_works(playlist_id, position ASC, added_at DESC);

CREATE TABLE IF NOT EXISTS va_aliases (
    alias_key TEXT PRIMARY KEY,
    alias_name TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_va_aliases_canonical ON va_aliases(canonical_name);

CREATE TABLE IF NOT EXISTS channel_dir_hints (
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    dir_mode TEXT NOT NULL DEFAULT 'auto',
    dir_folder_name TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (chat_id, msg_id)
);

CREATE TABLE IF NOT EXISTS curator_state (
    user_id INTEGER PRIMARY KEY,
    mode TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS works_fts USING fts5(
    work_id UNINDEXED,
    title,
    source_id,
    circle_name,
    tag_names,
    va_names,
    raw_text
);
"""


def init_schema(conn: sqlite3.Connection) -> None:
    """Initialize all SQLite tables, indexes, idempotent column migrations, and FTS5 virtual table."""
    conn.executescript(SCHEMA_SQL)
    existing_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(works)").fetchall()
    }
    migrations = [
        ("manual_edited", "ALTER TABLE works ADD COLUMN manual_edited INTEGER NOT NULL DEFAULT 0"),
        ("dlsite_status", "ALTER TABLE works ADD COLUMN dlsite_status TEXT NOT NULL DEFAULT 'pending'"),
        ("dlsite_fetched_at", "ALTER TABLE works ADD COLUMN dlsite_fetched_at INTEGER NOT NULL DEFAULT 0"),
        ("dlsite_retry_count", "ALTER TABLE works ADD COLUMN dlsite_retry_count INTEGER NOT NULL DEFAULT 0"),
        ("dlsite_cover_url", "ALTER TABLE works ADD COLUMN dlsite_cover_url TEXT NOT NULL DEFAULT ''"),
        ("cover_override", "ALTER TABLE works ADD COLUMN cover_override TEXT NOT NULL DEFAULT ''"),
        ("dir_mode", "ALTER TABLE works ADD COLUMN dir_mode TEXT NOT NULL DEFAULT 'auto'"),
        ("dir_folder_name", "ALTER TABLE works ADD COLUMN dir_folder_name TEXT NOT NULL DEFAULT ''"),
    ]
    for col, ddl in migrations:
        if col not in existing_cols:
            conn.execute(ddl)
    conn.commit()
