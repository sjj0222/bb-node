import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from database import pipeline_runs
from sources.bb import BBAdapter


def _isolate_home(cls):
    orig_setup = cls.setUp
    orig_teardown = cls.tearDown

    def setUp(self):
        self._orig_home = os.environ.get("HOME")
        self._orig_db = db.DB
        self._home_sandbox = tempfile.TemporaryDirectory(prefix="bbnode_r4_home_")
        os.environ["HOME"] = self._home_sandbox.name
        orig_setup(self)

    def tearDown(self):
        try:
            orig_teardown(self)
        finally:
            db.DB = self._orig_db
            if self._orig_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = self._orig_home
            self._home_sandbox.cleanup()

    cls.setUp = setUp
    cls.tearDown = tearDown
    return cls


COLD_START_SCRIPT = r'''
import os, sys, json, sqlite3
os.environ["HOME"] = sys.argv[1]
sys.path.insert(0, sys.argv[2])
from database import db
db.DB = os.path.join(os.environ["HOME"], "bb_node", "data", "bb.db")
db.init()
c = sqlite3.connect(db.DB)
tables = sorted(r[0] for r in c.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
c.close()
print("DB=%s" % db.DB)
print("TABLES=%s" % json.dumps(tables))
'''


class DbParentDirTests(unittest.TestCase):
    """P1-1：全新 HOME、data/ 不存在、只导入 database.db 直接 init()。"""

    def test_init_creates_parent_dir_without_core_log(self):
        tmp = tempfile.TemporaryDirectory()
        home = os.path.join(tmp.name, "home")
        os.makedirs(home)
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = (
            "import os, sys\n"
            "os.environ['HOME'] = sys.argv[1]\n"
            "sys.path.insert(0, sys.argv[2])\n"
            "exec(open(sys.argv[3]).read())\n"
        )
        child = os.path.join(tmp.name, "cold_db_child.py")
        with open(child, "w") as f:
            f.write(COLD_START_SCRIPT)
        if True:
            proc = subprocess.run(
                [sys.executable, "-c", script, home, project_root, child],
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(0, proc.returncode, proc.stderr)
            out = dict(
                (k, v) for k, v in (
                    line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line
                )
            )
            expected = ["collection_runs", "market_mappings", "markets",
                        "match_mappings", "matches", "nodes", "pipeline_runs",
                        "snapshots", "unified_snapshots"]
            import json
            self.assertEqual(expected, json.loads(out["TABLES"]))
            self.assertTrue(os.path.exists(out["DB"]))
        tmp.cleanup()


@_isolate_home
class PageFailureTests(unittest.TestCase):
    """P1-3：第一页成功、第二页 fetch_response 返回 None。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "db.sqlite")
        self.raw_dir = os.path.join(self.tmp.name, "raw")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()
        __import__("core.log", fromlist=["init"]).init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def test_page_failure_marks_run_failed_and_keeps_raw(self):
        import core.collector as collector
        page1 = {"success": True, "data": {"records": [
            {"id": "a", "lg": {"id": 11140}, "ts": [{"na": "A"}, {"na": "B"}],
             "mg": [{"mty": "1000", "pe": 1001,
                     "mks": [{"id": "mka", "li": "-0.5",
                              "op": [{"na": "A", "od": 1.9}]}]}]},
        ], "total": 2, "size": 1}}
        old_raw = collector.RAW_DIR
        collector.RAW_DIR = self.raw_dir
        collector.raw_dir = lambda: self.raw_dir
        try:
            with mock.patch.object(collector, "fetch_response",
                                   side_effect=[page1, None, None, None]), \
                 mock.patch.object(collector, "error"):
                result = collector.run_type(3, "partial")
            self.assertFalse(result["success"])
            self.assertIn("page 2", result.get("error", ""))
        finally:
            collector.RAW_DIR = old_raw
            collector.raw_dir = lambda: old_raw

        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        cr = c.execute("SELECT success,error FROM collection_runs").fetchone()
        pr = c.execute("SELECT status,error FROM pipeline_runs").fetchone()
        c.close()
        self.assertEqual(0, cr["success"])
        self.assertIn("page 2", cr["error"])
        self.assertEqual(pipeline_runs.ERROR, pr["status"])
        # 已取得的 RAW 不应被静默丢弃
        self.assertTrue(os.listdir(self.raw_dir))


@_isolate_home
class RawAtomicWriteTests(unittest.TestCase):
    """P2-2：RAW 原子写入与损坏文件处理。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw_dir = os.path.join(self.tmp.name, "raw")

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_once_and_repeat(self):
        a = BBAdapter()
        payload = {"id": "m1", "v": 1}
        r1 = a.save_raw(payload, self.raw_dir)
        r2 = a.save_raw(payload, self.raw_dir)
        self.assertEqual(r1, r2)
        files = [f for f in os.listdir(self.raw_dir) if not f.startswith(".")]
        self.assertEqual(1, len(files))
        with open(os.path.join(self.raw_dir, files[0]), "rb") as f:
            self.assertEqual(r1, hashlib.sha256(f.read()).hexdigest())

    def test_corrupted_existing_file_raises(self):
        a = BBAdapter()
        payload = {"id": "m2"}
        ref = a.save_raw(payload, self.raw_dir)
        path = os.path.join(self.raw_dir, ref + ".json")
        with open(path, "w") as f:
            f.write("corrupted")
        with self.assertRaises(RuntimeError):
            a.save_raw(payload, self.raw_dir)

    def test_no_tmp_left_behind(self):
        a = BBAdapter()
        a.save_raw({"id": "m3"}, self.raw_dir)
        self.assertEqual([], [f for f in os.listdir(self.raw_dir)
                              if f.endswith(".tmp")])


@_isolate_home
class WalModeTests(unittest.TestCase):
    """P2-3：确认 WAL 行为与并发读取。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "wal.db")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def test_wal_mode_enabled_and_concurrent_read(self):
        c = db.connect()
        mode = c.execute("PRAGMA journal_mode").fetchone()[0]
        c.close()
        self.assertEqual("wal", mode.lower())
        # 并发只读连接不应报错
        readers = [db.connect() for _ in range(4)]
        for r in readers:
            r.execute("SELECT count(*) FROM nodes").fetchone()
        for r in readers:
            r.close()


@_isolate_home
class PipelineStatusTests(unittest.TestCase):
    """P2-4：状态枚举一致性。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "status.db")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def test_status_enum_consistency(self):
        c = sqlite3.connect(self.db_path)
        c.execute("INSERT INTO collection_runs(started_at,source) VALUES (1,'bb')")
        c.commit()
        c.close()
        rid = pipeline_runs.start_run("COLLECT", collection_run_id=1, db=self.db_path)
        row = pipeline_runs.get_run(rid, self.db_path)
        self.assertEqual(pipeline_runs.RUNNING, row["status"])
        pipeline_runs.finish_run(rid, pipeline_runs.SUCCESS, db=self.db_path)
        self.assertEqual(pipeline_runs.SUCCESS,
                         pipeline_runs.get_run(rid, self.db_path)["status"])
        with self.assertRaises(ValueError):
            pipeline_runs.finish_run(rid, "OK", db=self.db_path)
        with self.assertRaises(ValueError):
            pipeline_runs.finish_run(99999, pipeline_runs.SUCCESS, db=self.db_path)


if __name__ == "__main__":
    unittest.main()
