import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

# 在任何项目模块导入之前隔离 HOME，确保导入期副作用只发生在临时目录。
_HOME_SANDBOX = tempfile.TemporaryDirectory(prefix="bbnode_status_home_")
os.environ["HOME"] = _HOME_SANDBOX.name

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from core import log as core_log
from core import status as core_status


CORE_TABLES = {
    "nodes", "matches", "markets", "collection_runs", "snapshots",
    "match_mappings", "market_mappings", "unified_snapshots", "pipeline_runs",
}


class StatusLogDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "core.db")
        self.old_db = db.DB
        self.old_log_db = core_log.LOG_DB
        db.DB = self.db_path
        core_log.LOG_DB = os.path.join(self.tmp.name, "logs", "pipeline_logs.db")
        core_log.log_db = lambda: core_log.LOG_DB
        db.init()
        core_log.init()

    def tearDown(self):
        db.DB = self.old_db
        core_log.LOG_DB = self.old_log_db
        core_log.log_db = lambda: core_log.LOG_DB
        self.tmp.cleanup()

    def _tables(self, path):
        c = sqlite3.connect(path)
        names = sorted(r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
        c.close()
        return names

    def test_get_status_reads_log_db_and_core_stays_nine_tables(self):
        self.assertEqual(sorted(CORE_TABLES), self._tables(self.db_path))

        run_id = core_log.start("COLLECT", "bb")
        core_log.finish(run_id, "OK", input_count=5, output_count=5)

        rows = core_status.get_status()
        by_stage = {r["stage"]: r for r in rows}

        self.assertEqual(core_status.STAGES, [r["stage"] for r in rows])
        collect = by_stage["COLLECT"]
        self.assertEqual("OK", collect["status"])
        self.assertEqual("bb", collect["source"])
        self.assertEqual(5, collect["input_count"])
        self.assertEqual(5, collect["output_count"])
        self.assertIsNotNone(collect["start_time"])
        self.assertIsNotNone(collect["end_time"])
        self.assertEqual(
            collect["end_time"] - collect["start_time"], collect["duration_ms"]
        )
        self.assertGreater(collect["duration_ms"], 0)
        self.assertGreater(collect["start_time"], 10 ** 12)

        for stage in core_status.STAGES[1:]:
            self.assertEqual("NO_RUN", by_stage[stage]["status"])
            self.assertIsNone(by_stage[stage]["start_time"])
            self.assertEqual(0, by_stage[stage]["input_count"])

        # 核心库仍然严格九张表，日志不在核心库
        self.assertEqual(sorted(CORE_TABLES), self._tables(self.db_path))
        log_tables = self._tables(core_log.LOG_DB)
        self.assertEqual(["pipeline_logs"], log_tables)

        c = sqlite3.connect(core_log.LOG_DB)
        n = c.execute("SELECT count(*) FROM pipeline_logs WHERE stage='COLLECT'").fetchone()[0]
        c.close()
        self.assertEqual(1, n)

        c = sqlite3.connect(self.db_path)
        has_log = c.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='pipeline_logs'"
        ).fetchone()[0]
        c.close()
        self.assertEqual(0, has_log)

    def test_print_status_reads_unified_from_core_db(self):
        c = sqlite3.connect(self.db_path)
        c.execute(
            "INSERT INTO unified_snapshots(canonical_match_id,source,source_match_id,"
            "source_market_id,market_type,option,received_at,created_at) "
            "VALUES ('cm1','bb','m1','mk1','1000','A',?,?)",
            (1700000000000, 1700000000000),
        )
        c.commit()
        c.close()

        core_log.init()
        run_id = core_log.start("COLLECT", "bb")
        core_log.finish(run_id, "OK")

        buf = io.StringIO()
        with redirect_stdout(buf):
            core_status.print_status()
        out = buf.getvalue()

        self.assertIn("UNIFIED", out)
        self.assertIn("rows=1", out)
        self.assertIn("COLLECT", out)
        self.assertIn("OK", out)
        # Unified 查询必须来自核心库，而不是日志库
        c = sqlite3.connect(core_log.LOG_DB)
        log_has_unified = c.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='unified_snapshots'"
        ).fetchone()[0]
        c.close()
        self.assertEqual(0, log_has_unified)


if __name__ == "__main__":
    unittest.main()
