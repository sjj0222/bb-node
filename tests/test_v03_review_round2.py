import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from sources.bb import BBAdapter


class RealLegacyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "legacy.db")
        c = sqlite3.connect(self.path)
        c.executescript("""
        CREATE TABLE nodes(node_id TEXT PRIMARY KEY,created_at INTEGER NOT NULL,last_seen INTEGER NOT NULL,app_version TEXT,protocol_version TEXT);
        CREATE TABLE matches(match_id TEXT PRIMARY KEY,league_id INTEGER,league TEXT,begin_time TEXT,home TEXT,away TEXT,source TEXT,status TEXT,updated_at INTEGER);
        CREATE TABLE markets(market_id TEXT PRIMARY KEY,match_id TEXT NOT NULL,mty TEXT,pe TEXT,updated_at INTEGER);
        CREATE TABLE collection_runs(id INTEGER PRIMARY KEY AUTOINCREMENT,started_at INTEGER NOT NULL,finished_at INTEGER,source TEXT,match_count INTEGER DEFAULT 0,row_count INTEGER DEFAULT 0,success INTEGER DEFAULT 0,error TEXT);
        CREATE TABLE snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,collection_run_id INTEGER,match_id TEXT NOT NULL,market_id TEXT NOT NULL,option_index INTEGER NOT NULL,option TEXT,line TEXT,odds TEXT,collected_at INTEGER NOT NULL,node_id TEXT NOT NULL,data_hash TEXT NOT NULL);
        CREATE TABLE market_mappings(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            canonical_match_id TEXT,
            source_match_id TEXT NOT NULL,
            source_market_id TEXT NOT NULL,
            market_type TEXT NOT NULL,
            period TEXT,
            line_raw TEXT,
            line REAL,
            side TEXT,
            option TEXT NOT NULL,
            odds REAL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(source,source_match_id,source_market_id,option)
        );
        CREATE INDEX idx_market_canonical ON market_mappings(canonical_match_id);
        CREATE INDEX idx_market_type ON market_mappings(market_type,period);
        INSERT INTO matches(match_id,home,away) VALUES ('old','A','B');
        INSERT INTO market_mappings(source,canonical_match_id,source_match_id,source_market_id,market_type,period,line_raw,line,side,option,odds,created_at,updated_at)
        VALUES
          ('bb','cm1','m1','mk1','1000','1001','-0.5',-0.5,'home','A',1.9,1,1),
          ('bb','cm1','m1','mk2','1000','1001','0/0.5',0.25,'away','B',1.8,2,2),
          ('bb',NULL,'m2','mk3','1007','1001',NULL,NULL,NULL,'C',NULL,3,3);
        """)
        c.commit()
        c.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unsafe_quote_migration_blocks_without_dropping_legacy(self):
        old = db.DB
        db.DB = self.path
        try:
            with self.assertRaises(db.MigrationBlocked):
                db.init()
        finally:
            db.DB = old
        c = sqlite3.connect(self.path)
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        legacy = c.execute("SELECT COUNT(*) FROM market_mappings").fetchone()[0]
        quotes = c.execute("SELECT COUNT(*) FROM market_mappings WHERE line_raw IS NOT NULL OR line IS NOT NULL OR odds IS NOT NULL").fetchone()[0]
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        idx = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='market_mappings'")}
        c.close()
        self.assertIn("market_mappings", names)
        self.assertEqual(3, legacy)
        self.assertEqual(2, quotes)
        self.assertNotEqual(3, ver)
        self.assertTrue({"idx_market_canonical", "idx_market_type"} <= idx)

    def test_repeat_and_rollback_do_not_create_half_state(self):
        old = db.DB
        db.DB = self.path
        try:
            with self.assertRaises(db.MigrationBlocked):
                db.init()
            with self.assertRaises(db.MigrationBlocked):
                db.init()
        finally:
            db.DB = old
        c = sqlite3.connect(self.path)
        self.assertEqual(3, c.execute("SELECT COUNT(*) FROM market_mappings").fetchone()[0])
        self.assertEqual(0, c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='market_mappings_legacy'").fetchone()[0])
        c.close()


class CollectorChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "collector.db")
        self.raw_dir = os.path.join(self.tmp.name, "raw")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def test_run_type_saves_full_pages_and_passes_raw_refs(self):
        import core.collector as collector
        page1 = {"success": True, "data": {"records": [
            {"id": "a", "lg": {"id": 11140}, "ts": [{"na": "A"}, {"na": "B"}], "mg": [{"mty": "1000", "pe": 1001, "mks": [{"id": "mka", "li": "-0.5", "op": [{"na": "A", "od": 1.9}]}]}]},
            {"id": "b", "lg": {"id": 11140}, "ts": [{"na": "C"}, {"na": "D"}], "mg": [{"mty": "1000", "pe": 1001, "mks": [{"id": "mkb", "li": "-0.5", "op": [{"na": "C", "od": 1.8}]}]}]},
        ], "total": 3, "size": 2}}
        page2 = {"success": True, "data": {"records": [
            {"id": "c", "lg": {"id": 11140}, "ts": [{"na": "E"}, {"na": "F"}], "mg": [{"mty": "1000", "pe": 1001, "mks": [{"id": "mkc", "li": "-0.5", "op": [{"na": "E", "od": 1.7}]}]}]},
        ], "total": 3, "size": 2}}
        page3 = {"success": True, "data": {"records": [], "total": 3, "size": 2}}
        old_raw, old_adapter = collector.RAW_DIR, collector.ADAPTER
        collector.RAW_DIR, collector.ADAPTER = self.raw_dir, BBAdapter()
        try:
            with mock.patch.object(collector, "fetch_response", side_effect=[page1, page2, page3, page1, page2, page3]), \
                 mock.patch.object(collector, "start_run", return_value=1) as start_mock, \
                 mock.patch.object(collector, "finish_run") as finish_mock, \
                 mock.patch.object(collector, "error"):
                collector.run_type(3, "test")
                collector.run_type(3, "test")
        finally:
            collector.RAW_DIR, collector.ADAPTER = old_raw, old_adapter
        files = sorted(os.listdir(self.raw_dir))
        self.assertEqual(3, len(files))
        refs = set()
        for name in files:
            with open(os.path.join(self.raw_dir, name), "rb") as f:
                refs.add(hashlib.sha256(f.read()).hexdigest())
        c = sqlite3.connect(self.db_path)
        rows = c.execute("SELECT source_match_id,raw_ref FROM unified_snapshots ORDER BY source_match_id").fetchall()
        c.close()
        self.assertEqual(3, len(rows))
        self.assertEqual({"a", "b", "c"}, {r[0] for r in rows})
        self.assertTrue(all(r[1] in refs for r in rows))
        self.assertEqual(2, start_mock.call_count)
        self.assertEqual(2, finish_mock.call_count)


def test_success_and_failure_collection_times_are_milliseconds(self):
        import core.collector as collector
        page = {"success": True, "data": {"records": [], "total": 0, "size": 50}}
        old_raw = collector.RAW_DIR
        collector.RAW_DIR = self.raw_dir
        try:
            with mock.patch.object(collector, "fetch_response", return_value=page), \
                 mock.patch.object(collector, "start_run", return_value=1), \
                 mock.patch.object(collector, "finish_run"), \
                 mock.patch.object(collector, "error"):
                collector.run_type(3, "ok")
            with mock.patch.object(collector, "fetch_response", side_effect=RuntimeError("boom")), \
                 mock.patch.object(collector, "start_run", return_value=2), \
                 mock.patch.object(collector, "finish_run"), \
                 mock.patch.object(collector, "error"):
                with self.assertRaises(RuntimeError):
                    collector.run_type(3, "fail")
        finally:
            collector.RAW_DIR = old_raw
        c = sqlite3.connect(self.db_path)
        rows = c.execute("SELECT source,started_at,finished_at,success FROM collection_runs ORDER BY id").fetchall()
        c.close()
        self.assertEqual(2, len(rows))
        for row in rows:
            self.assertGreater(row[1], 10**12)
            self.assertGreater(row[2], 10**12)


if __name__ == "__main__":
    unittest.main()
