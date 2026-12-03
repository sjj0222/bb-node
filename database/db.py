import hashlib
import json
import os
import sqlite3
import time

BASE = os.path.expanduser("~/bb_node")
DB = os.path.join(BASE, "data", "bb.db")

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes(
    node_id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    app_version TEXT,
    protocol_version TEXT
);

CREATE TABLE IF NOT EXISTS matches(
    match_id TEXT PRIMARY KEY,
    league_id INTEGER,
    league TEXT,
    begin_time TEXT,
    home TEXT,
    away TEXT,
    source TEXT,
    status TEXT,
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS markets(
    market_id TEXT PRIMARY KEY,
    match_id TEXT NOT NULL,
    mty TEXT,
    pe TEXT,
    updated_at INTEGER,
    FOREIGN KEY(match_id) REFERENCES matches(match_id)
);

CREATE TABLE IF NOT EXISTS collection_runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    source TEXT,
    match_count INTEGER DEFAULT 0,
    row_count INTEGER DEFAULT 0,
    success INTEGER DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS snapshots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection_run_id INTEGER,
    match_id TEXT NOT NULL,
    market_id TEXT NOT NULL,
    option_index INTEGER NOT NULL,
    option TEXT,
    line TEXT,
    odds TEXT,
    collected_at INTEGER NOT NULL,
    node_id TEXT NOT NULL,
    data_hash TEXT NOT NULL,
    FOREIGN KEY(collection_run_id) REFERENCES collection_runs(id),
    FOREIGN KEY(match_id) REFERENCES matches(match_id),
    FOREIGN KEY(market_id) REFERENCES markets(market_id),
    UNIQUE(node_id,match_id,market_id,option_index,collected_at,data_hash)
);

CREATE TABLE IF NOT EXISTS match_mappings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_match_id TEXT NOT NULL,
    canonical_match_id TEXT,
    home TEXT,
    away TEXT,
    event_time INTEGER,
    confidence REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(source,source_match_id)
);

CREATE TABLE IF NOT EXISTS market_mappings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    canonical_match_id TEXT,
    source_match_id TEXT NOT NULL,
    source_market_id TEXT NOT NULL,
    market_type TEXT NOT NULL,
    period TEXT,
    side TEXT,
    option TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(source,source_match_id,source_market_id,option)
);

CREATE TABLE IF NOT EXISTS unified_snapshots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_match_id TEXT,
    source TEXT NOT NULL,
    bookmaker TEXT,
    source_match_id TEXT NOT NULL,
    source_market_id TEXT NOT NULL,
    market_type TEXT NOT NULL,
    period TEXT,
    line_raw TEXT,
    line REAL,
    side TEXT,
    option TEXT NOT NULL,
    odds REAL,
    event_time INTEGER,
    server_time INTEGER,
    received_at INTEGER NOT NULL,
    raw_ref TEXT,
    created_at INTEGER NOT NULL,
    UNIQUE(source,source_match_id,source_market_id,option,received_at)
);

CREATE TABLE IF NOT EXISTS pipeline_runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    collection_run_id INTEGER,
    error TEXT,
    FOREIGN KEY(collection_run_id) REFERENCES collection_runs(id)
);

CREATE INDEX IF NOT EXISTS idx_snap_match ON snapshots(match_id,collected_at);
CREATE INDEX IF NOT EXISTS idx_snap_market ON snapshots(market_id,collected_at);
CREATE INDEX IF NOT EXISTS idx_snap_time ON snapshots(collected_at);
CREATE INDEX IF NOT EXISTS idx_run_time ON collection_runs(started_at);
CREATE INDEX IF NOT EXISTS idx_mm_canonical ON match_mappings(canonical_match_id);
CREATE INDEX IF NOT EXISTS idx_mm_event ON match_mappings(event_time);
CREATE INDEX IF NOT EXISTS idx_market_canonical ON market_mappings(canonical_match_id);
CREATE INDEX IF NOT EXISTS idx_market_identity ON market_mappings(source,source_match_id,source_market_id);
CREATE INDEX IF NOT EXISTS idx_unified_match ON unified_snapshots(canonical_match_id,received_at);
CREATE INDEX IF NOT EXISTS idx_unified_market ON unified_snapshots(canonical_match_id,market_type,period,line,received_at);
CREATE INDEX IF NOT EXISTS idx_unified_source ON unified_snapshots(source,source_match_id,received_at);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_time ON pipeline_runs(started_at);
"""


def connect(db=None):
    c = sqlite3.connect(db or DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init(db=None):
    c = connect(db)
    c.executescript(SCHEMA)
    _upgrade_existing(c)
    c.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
    c.commit()
    c.close()


def _upgrade_existing(c):
    """Add V0.3 tables/columns without dropping or rewriting existing rows."""
    for table, column, decl in (
        ("market_mappings", "side", "TEXT"),
        ("unified_snapshots", "raw_ref", "TEXT"),
        ("pipeline_runs", "collection_run_id", "INTEGER"),
    ):
        cols = {r[1] for r in c.execute("PRAGMA table_info(%s)" % table)}
        if cols and column not in cols:
            c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))

    # Recreate legacy tables only when their old definition lacks the new
    # identity/quote shape. Copy every old row; never delete history.
    market_cols = {r[1] for r in c.execute("PRAGMA table_info(market_mappings)")}
    if market_cols and ({"line_raw", "line", "odds"} & market_cols):
        c.executescript("""
        ALTER TABLE market_mappings RENAME TO market_mappings_legacy;
        CREATE TABLE market_mappings(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            canonical_match_id TEXT,
            source_match_id TEXT NOT NULL,
            source_market_id TEXT NOT NULL,
            market_type TEXT NOT NULL,
            period TEXT,
            side TEXT,
            option TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(source,source_match_id,source_market_id,option)
        );
        INSERT INTO market_mappings(
            source,canonical_match_id,source_match_id,source_market_id,
            market_type,period,side,option,created_at,updated_at)
        SELECT source,canonical_match_id,source_match_id,source_market_id,
               market_type,period,side,option,created_at,updated_at
        FROM market_mappings_legacy;
        DROP TABLE market_mappings_legacy;
        """)


def data_hash(row):
    s = json.dumps(row, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(s.encode()).hexdigest()


if __name__ == "__main__":
    init()
    print("DB OK:", DB)
