import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from core import log as core_log
from core import status as core_status


CORE_TABLES = {
    "nodes", "matches", "markets", "collection_runs", "snapshots",
    "match_mappings", "market_mappings", "unified_snapshots", "pipeline_runs",
}


class StatusLogDatabaseTests(unittest.TestCase):
    """状态查询回归测试。

    所有全局状态（HOME、core_log.log_db、db.DB、core_log.LOG_DB）都在
    setUp 中保存原对象、在 tearDown 中恢复原对象，测试不污染同一进程
    中后续运行的测试。
    """

    def setUp(self):
        # 保存原始全局状态（原函数对象，而非新 lambda）
        self._orig_home = os.environ.get("HOME")
        self._orig_log_db_func = core_log.log_db
        self._orig_log_db_const = core_log.LOG_DB
        self._orig_db = db.DB

        # 建立临时 HOME 与临时数据库
        self._home_sandbox = tempfile.TemporaryDirectory(prefix="bbnode_status_home_")
        os.environ["HOME"] = self._home_sandbox.name

        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "core.db")
        self.log_db_path = os.path.join(self.tmp.name, "logs", "pipeline_logs.db")

        db.DB = self.db_path
        core_log.LOG_DB = self.log_db_path
        core_log.log_db = lambda: self.log_db_path

        db.init()
        core_log.init()

    def tearDown(self):
        # 恢复原函数对象（不是新 lambda）
        core_log.log_db = self._orig_log_db_func
        core_log.LOG_DB = self._orig_log_db_const
        db.DB = self._orig_db

        # 恢复原始 HOME
        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home

        self.tmp.cleanup()
        self._home_sandbox.cleanup()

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
        log_tables = self._tables(self.log_db_path)
        self.assertEqual(["pipeline_logs"], log_tables)

        c = sqlite3.connect(self.log_db_path)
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
        c = sqlite3.connect(self.log_db_path)
        log_has_unified = c.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='unified_snapshots'"
        ).fetchone()[0]
        c.close()
        self.assertEqual(0, log_has_unified)


if __name__ == "__main__":
    unittest.main()
