import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

# 不在模块导入阶段修改全局 HOME。
# 需要隔离 HOME 的测试在 setUp 中建立临时 HOME、在 tearDown 中恢复，
# 导入期初始化行为由独立子进程测试覆盖。

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from sources.bb import BBAdapter


def _isolate_home(cls):
    orig_setup = cls.setUp
    orig_teardown = cls.tearDown

    def setUp(self):
        self._orig_home = os.environ.get("HOME")
        self._orig_db = db.DB
        self._home_sandbox = tempfile.TemporaryDirectory(prefix="bbnode_home_")
        os.environ["HOME"] = self._home_sandbox.name
        try:
            orig_setup(self)
        except BaseException:
            # 原始 setUp 抛异常时 unittest 不会调用 tearDown，
            # 这里必须自行恢复 HOME、db.DB 并清理临时目录，且不得吞掉异常。
            db.DB = self._orig_db
            if self._orig_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = self._orig_home
            self._home_sandbox.cleanup()
            raise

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


@_isolate_home
class CollectorChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "collector.db")
        self.raw_dir = os.path.join(self.tmp.name, "raw")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()
        __import__("core.log", fromlist=["init"]).init()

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
        collector.raw_dir = lambda: self.raw_dir
        try:
            with mock.patch.object(collector, "fetch_response", side_effect=[page1, page2, page3, page1, page2, page3]), \
                 mock.patch.object(collector, "start_run", return_value=1) as start_mock, \
                 mock.patch.object(collector, "finish_run") as finish_mock, \
                 mock.patch.object(collector, "error"):
                collector.run_type(3, "test")
                collector.run_type(3, "test")
        finally:
            collector.RAW_DIR, collector.ADAPTER = old_raw, old_adapter
            collector.raw_dir = lambda: old_raw
        files = sorted(os.listdir(self.raw_dir))
        self.assertEqual(3, len(files))

        # Page-level SHA256 verification: match id -> page raw_ref.
        # Read file contents to determine which page each file belongs to,
        # rather than relying on filename order (filenames are hashes).
        page_ref_by_match = {}
        for name in files:
            path = os.path.join(self.raw_dir, name)
            with open(path, "rb") as f:
                file_bytes = f.read()
            file_ref = hashlib.sha256(file_bytes).hexdigest()
            with open(path, encoding="utf-8") as f:
                content = json.load(f)
            self.assertIn("data", content)
            self.assertIn("records", content["data"])
            for rec in content["data"]["records"]:
                mid = str(rec.get("id"))
                page_ref_by_match[mid] = file_ref

        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        rows = c.execute("SELECT source_match_id,raw_ref FROM unified_snapshots ORDER BY source_match_id").fetchall()
        c.close()
        self.assertEqual(3, len(rows))
        self.assertEqual({"a", "b", "c"}, {r["source_match_id"] for r in rows})
        for row in rows:
            self.assertEqual(page_ref_by_match[row["source_match_id"]], row["raw_ref"])

        self.assertEqual(2, start_mock.call_count)
        self.assertEqual(2, finish_mock.call_count)


@_isolate_home
class CollectionTimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "time.db")
        self.raw_dir = os.path.join(self.tmp.name, "raw")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()
        __import__("core.log", fromlist=["init"]).init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def test_success_and_failure_collection_times_are_milliseconds(self):
        import core.collector as collector
        page_ok = {"success": True, "data": {"records": [], "total": 0, "size": 50}}
        old_db = db.DB
        old_raw = collector.RAW_DIR
        db.DB = self.db_path
        collector.RAW_DIR = self.raw_dir
        try:
            # 正常采集：真实执行，不 Mock start_run/finish_run
            with mock.patch.object(collector, "fetch_response", return_value=page_ok), \
                 mock.patch.object(collector, "error"):
                result = collector.run_type(3, "ok")
            self.assertTrue(result["success"])

            # 异常采集：真实执行，不 Mock start_run/finish_run
            with mock.patch.object(collector, "fetch_response", side_effect=RuntimeError("boom")), \
                 mock.patch.object(collector, "error"):
                with self.assertRaises(RuntimeError):
                    collector.run_type(3, "fail")
        finally:
            db.DB = old_db
            collector.RAW_DIR = old_raw

        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT source,started_at,finished_at,success FROM collection_runs ORDER BY id"
        ).fetchall()
        c.close()
        self.assertEqual(2, len(rows))
        for row in rows:
            self.assertGreater(row["started_at"], 10**12)
            self.assertGreater(row["finished_at"], 10**12)

        # pipeline_runs 真实插入与更新，collection_run_id 关联正确
        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        pr_rows = c.execute(
            "SELECT name,status,started_at,finished_at,collection_run_id "
            "FROM pipeline_runs ORDER BY id"
        ).fetchall()
        c.close()
        self.assertEqual(2, len(pr_rows))
        for row in pr_rows:
            self.assertGreater(row["started_at"], 10**12)
            self.assertGreater(row["finished_at"], 10**12)
            self.assertIsNotNone(row["collection_run_id"])
        self.assertEqual(pr_rows[0]["status"], "SUCCESS")
        self.assertEqual(pr_rows[1]["status"], "ERROR")

    def test_pipeline_runs_times_and_linkage_are_milliseconds(self):
        from database import pipeline_runs
        c = sqlite3.connect(self.db_path)
        c.execute("INSERT INTO collection_runs(started_at,source) VALUES (?,?)",
                  (1700000000000, "bb"))
        c.commit()
        c.close()
        run_id = pipeline_runs.start_run("COLLECT", collection_run_id=1, db=self.db_path)
        pipeline_runs.finish_run(run_id, "SUCCESS", db=self.db_path)
        row = pipeline_runs.get_run(run_id, db=self.db_path)
        self.assertEqual(1, row["collection_run_id"])
        self.assertGreater(row["started_at"], 10**12)
        self.assertGreater(row["finished_at"], 10**12)
        self.assertGreater(row["finished_at"], row["started_at"])





class ColdStartCollectorTests(unittest.TestCase):
    """真正的冷启动：独立子进程 + 独立 HOME，导入 core.collector 前后
    只允许在临时 HOME 下产生文件，核心库严格九张表，日志库独立。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        os.makedirs(self.home, exist_ok=True)
        self.project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self):
        script = (
            "import os, sys\n"
            "os.environ['HOME'] = sys.argv[1]\n"
            "sys.path.insert(0, sys.argv[2])\n"
            "exec(open(sys.argv[3]).read())\n"
        )
        return subprocess.run(
            [sys.executable, "-c", script, self.home, self.project_root,
             os.path.join(self.project_root, "tests", "_cold_start_child.py")],
            capture_output=True, text=True, timeout=120,
        )

    def test_cold_start_isolated_home_and_nine_tables(self):
        proc = self._run()
        self.assertEqual(0, proc.returncode, proc.stderr)
        out = dict(
            (k, v) for k, v in (
                line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line
            )
        )
        print(proc.stdout)
        self.assertEqual(self.home, out["HOME"])
        self.assertEqual("False", out["BB_NODE_EXISTS_BEFORE"])
        root = os.path.join(self.home, "bb_node")
        self.assertTrue(out["BB_NODE_EXISTS_AFTER_IMPORT"] == "True")
        self.assertEqual(root, os.path.dirname(os.path.dirname(out["NODE_FILE"])))
        self.assertEqual(out["CORE_DB"], os.path.join(root, "data", "bb.db"))
        self.assertEqual(out["LOG_DB"], os.path.join(root, "data", "logs", "pipeline_logs.db"))
        self.assertNotEqual(out["CORE_DB"], out["LOG_DB"])
        tables = json.loads(out["CORE_TABLES"])
        self.assertEqual(9, len(tables), tables)
        self.assertNotIn("pipeline_logs", tables)
        expected = {"id", "name", "status", "started_at", "finished_at",
                    "collection_run_id", "error"}
        self.assertTrue(expected <= set(json.loads(out["PIPELINE_RUNS_COLS"])))
        self.assertEqual(["pipeline_logs"], json.loads(out["LOG_DB_TABLES"]))
        for path in json.loads(out["FILES"]):
            self.assertTrue(path.startswith(root), path)

    def test_cold_start_collector_lifecycle_normal_and_error(self):
        proc = self._run()
        self.assertEqual(0, proc.returncode, proc.stderr)
        out = dict(
            (k, v) for k, v in (
                line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line
            )
        )
        print(proc.stdout)
        self.assertEqual("True", out["RUN_OK"])
        self.assertEqual("raised", out["RUN_FAIL"])
        cr = json.loads(out["COLLECTION_RUNS"])
        pr = json.loads(out["PIPELINE_RUNS"])
        self.assertEqual(2, len(cr))
        self.assertEqual(2, len(pr))
        for row in cr:
            self.assertGreater(row["started_at"], 10 ** 12)
            self.assertGreater(row["finished_at"], 10 ** 12)
        self.assertEqual({r["collection_run_id"] for r in pr}, {r["id"] for r in cr})
        self.assertEqual(["SUCCESS", "ERROR"], [r["status"] for r in pr])
        for row in pr:
            self.assertGreater(row["started_at"], 10 ** 12)
            self.assertGreater(row["finished_at"], 10 ** 12)


@_isolate_home
class CoreDatabaseBoundaryTests(unittest.TestCase):
    """核心库必须严格九张表；日志写入不得改变核心库表集合。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "core.db")
        self.log_dir = os.path.join(self.tmp.name, "logs")
        self.old_db = db.DB
        self.old_log_db = __import__("core.log", fromlist=["LOG_DB"]).LOG_DB
        db.DB = self.db_path

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def test_core_database_has_exactly_nine_tables_and_log_db_is_separate(self):
        import core.log as clog
        clog.init()
        db.init()
        c = sqlite3.connect(self.db_path)
        tables = sorted(r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
        c.close()
        self.assertEqual(9, len(tables), tables)
        self.assertNotIn("pipeline_logs", tables)
        clog.start("COLLECT", "bb")
        c = sqlite3.connect(self.db_path)
        after = sorted(r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
        c.close()
        self.assertEqual(tables, after)
        self.assertNotEqual(self.db_path, clog.log_db())
        self.assertTrue(os.path.exists(clog.log_db()))


def _capture_database_state(path):
    """Capture complete database schema and data for before/after comparison."""
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    state = {}
    tables = [r["name"] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]
    state["tables"] = tables
    state["columns"] = {}
    state["indexes"] = {}
    state["records"] = {}
    for t in tables:
        state["columns"][t] = [
            dict(r) for r in c.execute("PRAGMA table_info(%s)" % t)
        ]
        state["indexes"][t] = [
            dict(r) for r in c.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='%s' ORDER BY name" % t
            )
        ]
        state["records"][t] = [
            dict(r) for r in c.execute("SELECT * FROM %s ORDER BY 1" % t)
        ]
    state["user_version"] = c.execute("PRAGMA user_version").fetchone()[0]
    c.close()
    return state


class LegacyPipelineRunsMigrationTests(unittest.TestCase):
    """旧版 pipeline_runs（由 core.log 创建）与 V0.3 结构不兼容，
    init() 必须在任何 DDL 之前阻断，数据库结构与数据完全不变。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "legacy_pipeline.db")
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
            side TEXT,
            option TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(source,source_match_id,source_market_id,option)
        );
        CREATE TABLE pipeline_runs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT,
            stage TEXT,
            source TEXT,
            start_time INTEGER,
            end_time INTEGER,
            status TEXT,
            input_count INTEGER,
            output_count INTEGER,
            message TEXT
        );
        CREATE INDEX idx_pl_run ON pipeline_runs(run_id);
        INSERT INTO matches(match_id,home,away) VALUES ('old','A','B');
        INSERT INTO pipeline_runs(run_id,stage,source,start_time,end_time,status,input_count,output_count,message)
        VALUES ('r1','COLLECT','bb',1700000000000,1700000001000,'OK',10,10,'done');
        """)
        c.commit()
        c.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_side_column_blocks_before_any_column_add(self):
        path = os.path.join(self.tmp.name, "no_side.db")
        c = sqlite3.connect(path)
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
            option TEXT NOT NULL,
            odds REAL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(source,source_match_id,source_market_id,option)
        );
        CREATE INDEX idx_market_canonical ON market_mappings(canonical_match_id);
        CREATE INDEX idx_market_type ON market_mappings(market_type,period);
        INSERT INTO matches(match_id,home,away) VALUES ('old','A','B');
        INSERT INTO market_mappings(source,canonical_match_id,source_match_id,source_market_id,market_type,period,line_raw,line,option,odds,created_at,updated_at)
        VALUES
          ('bb','cm1','m1','mk1','1000','1001','-0.5',-0.5,'A',1.9,1,1),
          ('bb',NULL,'m2','mk2','1007','1001','0/0.5',0.25,'B',1.8,2,2);
        """)
        c.commit()
        c.close()

        before = _capture_database_state(path)
        old = db.DB
        db.DB = path
        try:
            with self.assertRaises(db.MigrationBlocked):
                db.init()
        finally:
            db.DB = old
        after = _capture_database_state(path)

        self.assertEqual(before["tables"], after["tables"])
        self.assertEqual(before["columns"], after["columns"])
        self.assertEqual(before["indexes"], after["indexes"])
        self.assertEqual(before["records"], after["records"])
        self.assertEqual(before["user_version"], after["user_version"])
        self.assertNotIn("side", after["columns"]["market_mappings"] and
                         [c["name"] for c in after["columns"]["market_mappings"]])
        self.assertNotIn("market_mappings_legacy", after["tables"])
        self.assertEqual(2, len(after["records"]["market_mappings"]))
        self.assertNotEqual(3, after["user_version"])

    def test_legacy_pipeline_runs_blocks_migration_and_database_unchanged(self):
        old = db.DB
        db.DB = self.path
        before = _capture_database_state(self.path)
        try:
            with self.assertRaises(db.MigrationBlocked):
                db.init()
        finally:
            db.DB = old
        after = _capture_database_state(self.path)
        self.assertEqual(before["tables"], after["tables"])
        self.assertEqual(before["columns"], after["columns"])
        self.assertEqual(before["indexes"], after["indexes"])
        self.assertEqual(before["records"], after["records"])
        self.assertEqual(before["user_version"], after["user_version"])
        self.assertNotEqual(3, after["user_version"])
        # 旧表记录必须完整保留
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT status FROM pipeline_runs WHERE run_id='r1'").fetchone()
        c.close()
        self.assertIsNotNone(row)
        self.assertEqual("OK", row["status"])


if __name__ == "__main__":
    unittest.main()
