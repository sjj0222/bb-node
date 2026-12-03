import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from sources.base import NormalizedRecord
from sources.bb import BBAdapter


CORE_TABLES = {
    "nodes",
    "matches",
    "markets",
    "collection_runs",
    "snapshots",
    "match_mappings",
    "market_mappings",
    "unified_snapshots",
    "pipeline_runs",
}


def record(**overrides):
    values = dict(
        source="bb",
        bookmaker=None,
        source_match_id="m1",
        canonical_match_id=None,
        source_market_id="mk1",
        market_type="1000",
        period="1001",
        home="Home",
        away="Away",
        line_raw="-0.5",
        line=-0.5,
        side=None,
        option="Home",
        odds=1.9,
        event_time=1700000000000,
        server_time=None,
        received_at=1000,
        raw_ref="raw-1",
    )
    values.update(overrides)
    return NormalizedRecord(**values)


class TempDatabase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "schema.db")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def connect(self):
        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        return c


class CoreSchemaTests(TempDatabase):
    def test_exactly_v03_core_tables_are_created(self):
        c = self.connect()
        names = {
            row["name"]
            for row in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        c.close()
        self.assertEqual(CORE_TABLES, names)

    def test_market_mapping_identity_and_unified_quote_columns(self):
        c = self.connect()
        market_cols = {
            row["name"] for row in c.execute("PRAGMA table_info(market_mappings)")
        }
        unified_cols = {
            row["name"] for row in c.execute("PRAGMA table_info(unified_snapshots)")
        }
        c.close()
        self.assertTrue(
            {"source", "source_match_id", "source_market_id", "market_type", "period", "option", "side"}
            <= market_cols
        )
        self.assertTrue({"line_raw", "line", "odds"} <= unified_cols)
        self.assertFalse({"line_raw", "line", "odds"} & market_cols)

    def test_pipeline_runs_is_independent_and_reusable(self):
        from database.pipeline_runs import start_run, finish_run, get_run

        run_id = start_run("offline", db=self.db_path)
        finish_run(run_id, db=self.db_path)
        row = get_run(run_id, db=self.db_path)
        self.assertEqual("offline", row["name"])
        self.assertEqual("success", row["status"])


class RawSelectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw_dir = os.path.join(self.tmp.name, "raw")

    def tearDown(self):
        self.tmp.cleanup()

    def test_whole_response_is_written_once_with_stable_selector(self):
        adapter = BBAdapter()
        response = {"id": "m1", "ts": [{"na": "Home"}, {"na": "Away"}]}
        first = adapter.save_raw(response, self.raw_dir)
        second = adapter.save_raw(response, self.raw_dir)
        files = sorted(os.listdir(self.raw_dir))
        self.assertEqual(first, second)
        self.assertEqual(1, len(files))
        with open(os.path.join(self.raw_dir, files[0]), "rb") as f:
            self.assertEqual(first, hashlib.sha256(f.read()).hexdigest())

    def test_selector_does_not_invent_format_when_identity_is_missing(self):
        adapter = BBAdapter()
        ref = adapter.save_raw({"ts": []}, self.raw_dir)
        self.assertIsInstance(ref, str)
        self.assertTrue(ref)


def test_collector_chain_saves_whole_response_once(self):
        import core.collector as collector

        response = {"data": {"records": [{"id": "a"}, {"id": "b"}]}}
        old_dir = collector.RAW_DIR
        collector.RAW_DIR = self.raw_dir
        old_adapter = collector.ADAPTER
        collector.ADAPTER = BBAdapter()
        try:
            matches = {"a": response["data"]["records"][0], "b": response["data"]["records"][1]}
            refs = {}
            for page in (response,):
                ref = collector.ADAPTER.save_raw(page, collector.RAW_DIR)
                for m in page["data"]["records"]:
                    refs[str(m["id"])] = ref
            collector.save_new_layers(matches, 1000, raw_refs=refs)
        finally:
            collector.RAW_DIR = old_dir
            collector.ADAPTER = old_adapter
        files = os.listdir(self.raw_dir)
        self.assertEqual(1, len(files))
        with open(os.path.join(self.raw_dir, files[0]), "rb") as f:
            self.assertEqual(refs["a"], hashlib.sha256(f.read()).hexdigest())


class NullLineTests(TempDatabase):
    def test_normalized_record_preserves_zero_and_none(self):
        self.assertEqual(0.0, record(line=0.0, line_raw="0").line)
        self.assertIsNone(record(line=None, line_raw=None).line)

    def test_unified_accepts_null_line_and_side(self):
        from mapping.unified_db import save_unified

        save_unified(record(line=None, line_raw=None, side=None))
        c = self.connect()
        row = c.execute("SELECT line, line_raw, side FROM unified_snapshots").fetchone()
        c.close()
        self.assertIsNone(row["line"])
        self.assertIsNone(row["line_raw"])
        self.assertIsNone(row["side"])


if __name__ == "__main__":
    unittest.main()
