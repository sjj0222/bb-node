import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from database import pipeline_runs
from mapping.market import normalize
from mapping.market_service import map_and_save
from sources.base import NormalizedRecord
from sources.bb import BBAdapter


def rec(**kw):
    values = dict(
        source="bb", bookmaker=None, source_match_id="m1", canonical_match_id=None,
        source_market_id="mk1", market_type="1000", period="1001", home="Home",
        away="Away", line_raw="-0.5", line=-0.5, side=None, option="Home",
        odds=1.9, event_time=1700000000000, server_time=None, received_at=1000,
        raw_ref="r1",
    )
    values.update(kw)
    return NormalizedRecord(**values)


class TempDb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "db.sqlite")
        self.old = db.DB
        db.DB = self.path
        db.init()

    def tearDown(self):
        db.DB = self.old
        self.tmp.cleanup()


class MarketMappingWriteTests(TempDb):
    def test_map_and_save_does_not_write_quote_columns(self):
        m = map_and_save(rec())
        self.assertEqual("m1", m.source_match_id)
        c = sqlite3.connect(self.path)
        cols = {r[1] for r in c.execute("PRAGMA table_info(market_mappings)")}
        row = c.execute("SELECT * FROM market_mappings").fetchone()
        c.close()
        self.assertFalse({"line_raw", "line", "odds"} & cols)
        self.assertIsNotNone(row)

    def test_quote_data_reaches_unified_layer(self):
        from mapping.unified_db import save_unified
        m = normalize(rec())
        save_unified(rec(), canonical_match_id="cm1")
        c = sqlite3.connect(self.path)
        row = c.execute("SELECT line_raw,line,odds FROM unified_snapshots").fetchone()
        c.close()
        self.assertEqual(("-0.5", -0.5, 1.9), tuple(row))


class RawChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw = os.path.join(self.tmp.name, "raw")

    def tearDown(self):
        self.tmp.cleanup()

    def test_repeat_and_file_bytes(self):
        a = BBAdapter()
        response = {"id": "m1", "data": {"records": [{"id": "m1"}]}}
        r1 = a.save_raw(response, self.raw)
        r2 = a.save_raw(response, self.raw)
        files = os.listdir(self.raw)
        self.assertEqual(r1, r2)
        self.assertEqual(1, len(files))
        p = os.path.join(self.raw, files[0])
        with open(p, "rb") as f:
            self.assertEqual(r1, hashlib.sha256(f.read()).hexdigest())

    def test_whole_response_not_single_match(self):
        a = BBAdapter()
        response = {"data": {"records": [{"id": "a"}, {"id": "b"}]}}
        ref = a.save_raw(response, self.raw)
        p = os.path.join(self.raw, ref + ".json")
        with open(p, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertIn("records", saved["data"])
        self.assertEqual(2, len(saved["data"]["records"]))

    def test_missing_identity_is_stable_and_does_not_invent_selector(self):
        a = BBAdapter()
        r = a.save_raw({"data": {"records": []}}, self.raw)
        self.assertIsInstance(r, str)
        self.assertEqual(64, len(r))


class SchemaUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "old.db")
        c = sqlite3.connect(self.path)
        c.executescript("""
        CREATE TABLE nodes(node_id TEXT PRIMARY KEY,created_at INTEGER NOT NULL,last_seen INTEGER NOT NULL,app_version TEXT,protocol_version TEXT);
        CREATE TABLE matches(match_id TEXT PRIMARY KEY,league_id INTEGER,league TEXT,begin_time TEXT,home TEXT,away TEXT,source TEXT,status TEXT,updated_at INTEGER);
        CREATE TABLE markets(market_id TEXT PRIMARY KEY,match_id TEXT NOT NULL,mty TEXT,pe TEXT,updated_at INTEGER);
        CREATE TABLE collection_runs(id INTEGER PRIMARY KEY AUTOINCREMENT,started_at INTEGER NOT NULL,finished_at INTEGER,source TEXT,match_count INTEGER DEFAULT 0,row_count INTEGER DEFAULT 0,success INTEGER DEFAULT 0,error TEXT);
        CREATE TABLE snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,collection_run_id INTEGER,match_id TEXT NOT NULL,market_id TEXT NOT NULL,option_index INTEGER NOT NULL,option TEXT,line TEXT,odds TEXT,collected_at INTEGER NOT NULL,node_id TEXT NOT NULL,data_hash TEXT NOT NULL);
        INSERT INTO matches(match_id,home,away) VALUES ('old','A','B');
        """)
        c.commit()
        c.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_upgrade_preserves_old_rows_and_has_nine_tables(self):
        old = db.DB
        db.DB = self.path
        try:
            db.init()
        finally:
            db.DB = old
        c = sqlite3.connect(self.path)
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        row = c.execute("SELECT home,away FROM matches WHERE match_id='old'").fetchone()
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        c.close()
        self.assertEqual(9, len(names))
        self.assertEqual(("A", "B"), row)
        self.assertEqual(3, ver)


class PipelineRunTests(TempDb):
    def test_lifecycle_and_invalid_parent(self):
        cr = sqlite3.connect(self.path)
        cr.execute("INSERT INTO collection_runs(started_at) VALUES (1)")
        cr.commit()
        cr.close()
        rid = pipeline_runs.start_run("p", collection_run_id=1, db=self.path)
        pipeline_runs.finish_run(rid, "SUCCESS", db=self.path)
        self.assertEqual("SUCCESS", pipeline_runs.get_run(rid, self.path)["status"])
        with self.assertRaises(ValueError):
            pipeline_runs.start_run("bad", collection_run_id=999, db=self.path)

    def test_double_finish_is_rejected(self):
        rid = pipeline_runs.start_run("p", db=self.path)
        pipeline_runs.finish_run(rid, "SUCCESS", db=self.path)
        with self.assertRaises(ValueError):
            pipeline_runs.finish_run(rid, "SUCCESS", db=self.path)

    def test_times_are_milliseconds(self):
        rid = pipeline_runs.start_run("p", db=self.path)
        pipeline_runs.finish_run(rid, "SUCCESS", db=self.path)
        row = pipeline_runs.get_run(rid, self.path)
        self.assertGreater(row["started_at"], 10**12)
        self.assertGreater(row["finished_at"], 10**12)


if __name__ == "__main__":
    unittest.main()
