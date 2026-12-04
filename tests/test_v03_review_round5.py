import hashlib
import multiprocessing
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import db
from database import pipeline_runs
from sources.bb import BBAdapter


def _isolate_home(cls):
    """类装饰器：为每个测试方法包裹 HOME 隔离，异常路径也恢复。"""
    orig_setup = cls.setUp
    orig_teardown = cls.tearDown

    def setUp(self):
        self._orig_home = os.environ.get("HOME")
        self._orig_db = db.DB
        self._home_sandbox = tempfile.TemporaryDirectory(prefix="bbnode_r5_home_")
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


@_isolate_home
class ModuleImportHomeTests(unittest.TestCase):
    """P1：导入 round2 测试模块不得改变全局 HOME。"""

    def test_import_does_not_touch_home(self):
        before = os.environ.get("HOME")
        start = os.path.getmtime(tempfile.gettempdir())
        tmp = tempfile.TemporaryDirectory()
        try:
            env = dict(os.environ)
            env["HOME"] = tmp.name
            code = (
                "import os, sys\n"
                "sys.path.insert(0, %r)\n"
                "import tests.test_v03_review_round2\n"
                "print('HOME=%%s' %% os.environ.get('HOME'))\n"
                % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            proc = subprocess.run([sys.executable, "-c", code],
                                  env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(0, proc.returncode, proc.stderr)
            self.assertIn("HOME=%s" % tmp.name, proc.stdout)
            self.assertEqual(before, os.environ.get("HOME"))
            leftovers = [n for n in os.listdir(tempfile.gettempdir())
                         if n.startswith("bbnode_home_")
                         and os.path.getmtime(os.path.join(tempfile.gettempdir(), n)) > start]
            self.assertEqual([], leftovers)
        finally:
            tmp.cleanup()


@_isolate_home
class PipelineStatusChainTests(unittest.TestCase):
    """P1：Collector -> pipeline_runs + pipeline_logs -> core.status。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "chain.db")
        self.raw_dir = os.path.join(self.tmp.name, "raw")
        self.old_db = db.DB
        self.old_log_db = __import__("core.log", fromlist=["LOG_DB"]).LOG_DB
        db.DB = self.db_path
        __import__("core.log", fromlist=["LOG_DB"]).LOG_DB = os.path.join(
            self.tmp.name, "logs", "pipeline_logs.db")
        db.init()
        __import__("core.log", fromlist=["init"]).init()

    def tearDown(self):
        db.DB = self.old_db
        __import__("core.log", fromlist=["LOG_DB"]).LOG_DB = self.old_log_db
        self.tmp.cleanup()

    def _run(self, side_effect):
        import core.collector as collector
        old_raw = collector.RAW_DIR
        collector.RAW_DIR = self.raw_dir
        collector.raw_dir = lambda: self.raw_dir
        try:
            with mock.patch.object(collector, "fetch_response", side_effect=side_effect), \
                 mock.patch.object(collector, "error"):
                return collector.run_type(3, "chain")
        finally:
            collector.RAW_DIR = old_raw
            collector.raw_dir = lambda: old_raw

    def test_success_chain(self):
        page = {"success": True, "data": {"records": [], "total": 0, "size": 50}}
        r = self._run([page])
        self.assertTrue(r["success"])
        c = sqlite3.connect(self.db_path)
        self.assertEqual(1, c.execute("SELECT success FROM collection_runs").fetchone()[0])
        self.assertEqual(pipeline_runs.SUCCESS,
                         c.execute("SELECT status FROM pipeline_runs").fetchone()[0])
        c.close()
        from core import status as core_status
        rows = {x["stage"]: x for x in core_status.get_status()}
        self.assertEqual(pipeline_runs.SUCCESS, rows["COLLECT"]["status"])

    def test_error_chain(self):
        with self.assertRaises(RuntimeError):
            self._run([RuntimeError("boom")])
        c = sqlite3.connect(self.db_path)
        self.assertEqual(0, c.execute("SELECT success FROM collection_runs").fetchone()[0])
        self.assertEqual(pipeline_runs.ERROR,
                         c.execute("SELECT status FROM pipeline_runs").fetchone()[0])
        c.close()
        from core import status as core_status
        rows = {x["stage"]: x for x in core_status.get_status()}
        self.assertEqual(pipeline_runs.ERROR, rows["COLLECT"]["status"])

    def test_page_failure_chain(self):
        page1 = {"success": True, "data": {"records": [
            {"id": "a", "lg": {"id": 11140}, "ts": [{"na": "A"}, {"na": "B"}],
             "mg": [{"mty": "1000", "pe": 1001,
                     "mks": [{"id": "mka", "li": "-0.5",
                              "op": [{"na": "A", "od": 1.9}]}]}]},
        ], "total": 2, "size": 1}}
        r = self._run([page1, None, None, None])
        self.assertFalse(r["success"])
        c = sqlite3.connect(self.db_path)
        self.assertEqual(0, c.execute("SELECT success FROM collection_runs").fetchone()[0])
        self.assertEqual(pipeline_runs.ERROR,
                         c.execute("SELECT status FROM pipeline_runs").fetchone()[0])
        err = c.execute("SELECT error FROM collection_runs").fetchone()[0]
        c.close()
        self.assertIn("page 2", err)
        self.assertTrue(os.listdir(self.raw_dir))
        from core import status as core_status
        rows = {x["stage"]: x for x in core_status.get_status()}
        self.assertEqual(pipeline_runs.ERROR, rows["COLLECT"]["status"])


def _raw_worker(raw_dir, payload, out_path):
    try:
        ref = BBAdapter().save_raw(payload, raw_dir)
        with open(out_path, "w") as f:
            f.write(ref)
    except Exception as e:  # pragma: no cover
        with open(out_path, "w") as f:
            f.write(repr(e))


@_isolate_home
class RawConcurrencyTests(unittest.TestCase):
    """P2：RAW 并发写入。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw_dir = os.path.join(self.tmp.name, "raw")

    def tearDown(self):
        self.tmp.cleanup()

    def test_threads_same_payload(self):
        payload = {"id": "t1", "v": 1}
        results = []
        lock = threading.Lock()

        def w():
            r = BBAdapter().save_raw(payload, self.raw_dir)
            with lock:
                results.append(r)

        ts = [threading.Thread(target=w) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(8, len(results))
        self.assertEqual(1, len(set(results)))
        files = [f for f in os.listdir(self.raw_dir) if not f.startswith(".")]
        self.assertEqual(1, len(files))
        with open(os.path.join(self.raw_dir, files[0]), "rb") as f:
            self.assertEqual(results[0], hashlib.sha256(f.read()).hexdigest())
        self.assertEqual([], [f for f in os.listdir(self.raw_dir) if f.endswith(".tmp")])

    def test_processes_same_payload(self):
        payload = {"id": "p1", "v": 2}
        outs = [os.path.join(self.tmp.name, "out%d.txt" % i) for i in range(4)]
        procs = [multiprocessing.Process(target=_raw_worker,
                                         args=(self.raw_dir, payload, outs[i]))
                 for i in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
        refs = []
        for o in outs:
            with open(o) as f:
                refs.append(f.read())
        self.assertEqual(1, len(set(refs)))
        files = [f for f in os.listdir(self.raw_dir) if not f.startswith(".")]
        self.assertEqual(1, len(files))
        self.assertEqual([], [f for f in os.listdir(self.raw_dir) if f.endswith(".tmp")])

    def test_corrupt_existing(self):
        payload = {"id": "c1"}
        ref = BBAdapter().save_raw(payload, self.raw_dir)
        with open(os.path.join(self.raw_dir, ref + ".json"), "w") as f:
            f.write("bad")
        with self.assertRaises(RuntimeError):
            BBAdapter().save_raw(payload, self.raw_dir)


@_isolate_home
class WalConcurrencyTests(unittest.TestCase):
    """P2：WAL 并发读写。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "wal.db")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def test_wal_concurrent_read_write(self):
        c = db.connect()
        self.assertEqual("wal", c.execute("PRAGMA journal_mode").fetchone()[0].lower())
        c.execute("CREATE TABLE IF NOT EXISTS t(id INTEGER PRIMARY KEY, v INTEGER)")
        c.commit()
        c.close()

        errors = []
        n_readers = 2
        # Barrier 只用于让两个 Reader 与 Writer 同时就绪；
        # 真正的重叠由 writer_done 控制：Reader 必须保持读取事务
        # 直到 Writer 完成全部 50 次写入并提交。
        barrier = threading.Barrier(n_readers + 1)
        readers_in_tx = [threading.Event() for _ in range(n_readers)]
        writer_done = threading.Event()
        written = []

        def reader(idx):
            try:
                r = db.connect()
                # 开启真实读取事务并执行 SELECT，再通知 Writer 可以开始。
                r.execute("BEGIN")
                r.execute("SELECT count(*) FROM t").fetchone()
                readers_in_tx[idx].set()
                barrier.wait(10)
                # 保持读取事务，直到 Writer 完成全部写入。
                self.assertTrue(writer_done.wait(60))
                # Writer 提交后仍可读（旧快照），验证连接可用。
                r.execute("SELECT count(*) FROM t").fetchone()
                r.commit()
                r.close()
            except Exception as e:
                errors.append("reader%d: %r" % (idx, e))

        def writer():
            try:
                barrier.wait(10)
                for i in range(50):
                    w = db.connect()
                    w.execute("INSERT INTO t(v) VALUES (?)", (i,))
                    w.commit()
                    w.close()
                    written.append(i)
                writer_done.set()
            except Exception as e:
                errors.append("writer: %r" % e)

        rts = [threading.Thread(target=reader, args=(i,)) for i in range(n_readers)]
        wt = threading.Thread(target=writer)
        for t in rts:
            t.start()
        wt.start()
        wt.join(90)
        for t in rts:
            t.join(30)
        self.assertTrue(writer_done.is_set(), "writer did not finish")
        for e in readers_in_tx:
            self.assertTrue(e.is_set(), "reader never entered transaction")
        self.assertEqual([], errors)
        self.assertEqual(50, len(written))
        self.assertEqual(50, len(set(written)))
        c = db.connect()
        self.assertEqual(50, c.execute("SELECT count(*) FROM t").fetchone()[0])
        self.assertEqual(50, c.execute("SELECT count(DISTINCT v) FROM t").fetchone()[0])
        c.close()
        # 临时 DB/WAL/SHM 随 TemporaryDirectory 在 tearDown 清理。
        self.assertTrue(os.path.exists(self.db_path))


@_isolate_home
class CollectSummaryTests(unittest.TestCase):
    """P2：collect() 失败汇总。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sum.db")
        self.raw_dir = os.path.join(self.tmp.name, "raw")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def _collect(self, effects):
        import core.collector as collector
        old_raw = collector.RAW_DIR
        collector.RAW_DIR = self.raw_dir
        collector.raw_dir = lambda: self.raw_dir
        try:
            with mock.patch.object(collector, "init"), \
                 mock.patch.object(collector, "init_mapping"), \
                 mock.patch.object(collector, "init_market_mapping"), \
                 mock.patch.object(collector, "init_unified"), \
                 mock.patch.object(collector, "run_type", side_effect=effects), \
                 mock.patch.object(collector, "error"):
                return collector.collect()
        finally:
            collector.RAW_DIR = old_raw
            collector.raw_dir = lambda: old_raw

    def test_all_success(self):
        ok = {"success": True, "matches": 1, "rows": 1, "unified": 1}
        r = self._collect([ok, dict(ok)])
        self.assertTrue(r["success"])
        self.assertEqual([], r["failed"])

    def test_first_fails_second_ok(self):
        ok = {"success": True, "matches": 1, "rows": 1, "unified": 1}
        bad = {"success": False, "error": "page 2 failed"}
        r = self._collect([bad, ok])
        self.assertFalse(r["success"])
        self.assertEqual(["今日"], r["failed"])
        self.assertEqual(2, len(r["stages"]))

    def test_all_fail(self):
        bad = {"success": False, "error": "boom"}
        r = self._collect([bad, dict(bad)])
        self.assertFalse(r["success"])
        self.assertEqual(["今日", "早盘"], r["failed"])


class HomeIsolationDecoratorTests(unittest.TestCase):
    """问题1：装饰器在 setUp 异常时的恢复与清理。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_setup_exception_restores_env(self):
        from tests.test_v03_review_round2 import _isolate_home

        orig_home = os.environ.get("HOME")
        orig_db = db.DB
        marker = os.path.join(self.tmp.name, "sandbox_marker")

        changed_db = os.path.join(self.tmp.name, "changed.db")

        @_isolate_home
        class Boom(unittest.TestCase):
            def setUp(self):
                # 记录沙箱路径，真实修改 db.DB 后抛异常。
                with open(marker, "w") as f:
                    f.write(os.environ["HOME"])
                db.DB = changed_db
                raise RuntimeError("setup boom")

            def test_nothing(self):
                pass

        case = Boom("test_nothing")
        with self.assertRaises(RuntimeError):
            case.setUp()
        self.assertEqual(orig_home, os.environ.get("HOME"))
        self.assertIs(orig_db, db.DB)
        with open(marker) as f:
            sandbox = f.read()
        self.assertFalse(os.path.exists(sandbox))
        self.assertIn("bbnode_home_", sandbox)

    def test_normal_teardown_restores_env(self):
        from tests.test_v03_review_round2 import _isolate_home

        orig_home = os.environ.get("HOME")
        orig_db = db.DB
        seen = {}

        @_isolate_home
        class Ok(unittest.TestCase):
            def setUp(self):
                seen["home"] = os.environ.get("HOME")
                seen["db"] = db.DB

            def test_nothing(self):
                pass

        case = Ok("test_nothing")
        case.setUp()
        self.assertIn("bbnode_home_", seen["home"])
        case.tearDown()
        self.assertEqual(orig_home, os.environ.get("HOME"))
        self.assertIs(orig_db, db.DB)
        self.assertFalse(os.path.exists(seen["home"]))


@_isolate_home
class CollectExceptionSummaryTests(unittest.TestCase):
    """问题3：collect() 五场景。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sum.db")
        self.old_db = db.DB
        db.DB = self.db_path
        db.init()

    def tearDown(self):
        db.DB = self.old_db
        self.tmp.cleanup()

    def _collect(self, effects):
        import core.collector as collector
        calls = []

        def fake(typ, label):
            calls.append(label)
            e = effects[label]
            if isinstance(e, BaseException):
                raise e
            return e

        with mock.patch.object(collector, "init"), \
             mock.patch.object(collector, "init_mapping"), \
             mock.patch.object(collector, "init_market_mapping"), \
             mock.patch.object(collector, "init_unified"), \
             mock.patch.object(collector, "run_type", side_effect=fake), \
             mock.patch.object(collector, "error"):
            r = collector.collect()
        return r, calls

    OK = {"success": True, "matches": 1, "rows": 1, "unified": 1}
    BAD = {"success": False, "error": "page 2 failed"}

    def test_A_all_success(self):
        r, calls = self._collect({"今日": dict(self.OK), "早盘": dict(self.OK)})
        self.assertEqual(["今日", "早盘"], calls)
        self.assertTrue(r["success"])
        self.assertEqual([], r["failed"])

    def test_B_partial_dict(self):
        r, calls = self._collect({"今日": dict(self.BAD), "早盘": dict(self.OK)})
        self.assertEqual(["今日", "早盘"], calls)
        self.assertFalse(r["success"])
        self.assertEqual(["今日"], r["failed"])

    def test_C_exception_then_success(self):
        r, calls = self._collect({"今日": RuntimeError("boom"),
                                  "早盘": dict(self.OK)})
        self.assertEqual(["今日", "早盘"], calls)
        self.assertFalse(r["success"])
        self.assertEqual(["今日"], r["failed"])
        self.assertIn("RuntimeError", r["stages"][0][1]["error"])

    def test_D_both_exceptions(self):
        r, calls = self._collect({"今日": RuntimeError("e1"),
                                  "早盘": ValueError("e2")})
        self.assertEqual(["今日", "早盘"], calls)
        self.assertFalse(r["success"])
        self.assertEqual(["今日", "早盘"], r["failed"])
        self.assertIn("RuntimeError", r["stages"][0][1]["error"])
        self.assertIn("ValueError", r["stages"][1][1]["error"])

    def test_E_dict_then_exception(self):
        r, calls = self._collect({"今日": dict(self.BAD),
                                  "早盘": RuntimeError("boom")})
        self.assertEqual(["今日", "早盘"], calls)
        self.assertFalse(r["success"])
        self.assertEqual(["今日", "早盘"], r["failed"])
        # 第一阶段原始错误信息完整保留。
        self.assertEqual("page 2 failed", r["stages"][0][1]["error"])
        # 第二阶段异常类型与消息完整保留。
        self.assertIn("RuntimeError", r["stages"][1][1]["error"])
        self.assertIn("boom", r["stages"][1][1]["error"])


if __name__ == "__main__":
    unittest.main()
