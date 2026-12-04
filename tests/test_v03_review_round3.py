import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# --- 导入期 HOME 隔离 ---------------------------------------------------
# core/log.py 在模块末尾执行 init()，会通过 log_db() 创建日志数据库。
# 因此必须在首次导入 core.log 之前就把 HOME 指向临时目录，
# 否则仅依赖 setUp() 会太晚，真实 HOME 已被写入。
_ORIG_HOME = os.environ.get("HOME")
_HOME_SANDBOX = tempfile.TemporaryDirectory(prefix="bbnode_r3_import_home_")
os.environ["HOME"] = _HOME_SANDBOX.name

# 在导入 core.log 之前记录它是否已在 sys.modules 中，
# 用于区分「本模块触发首次导入（冷启动）」与「已被其他测试提前导入」。
_CORE_LOG_PRELOADED = "core.log" in sys.modules

from database import db
from core import log as core_log
from core import status as core_status

# 首次导入 core.log 时的 HOME 证据（必须是临时目录）
_IMPORT_HOME = os.environ.get("HOME")
_IMPORT_LOG_DB = core_log.log_db()
_IMPORT_LOG_DB_EXISTS = os.path.exists(_IMPORT_LOG_DB)
# 导入后立刻恢复原始 HOME，后续由 setUp/tearDown 精细管理
if _ORIG_HOME is None:
    os.environ.pop("HOME", None)
else:
    os.environ["HOME"] = _ORIG_HOME
# 导入初始化已完成，显式清理模块级沙箱，不保留到进程退出。
# 清理前先确认日志库确实创建在沙箱内。
_IMPORT_LOG_DB_IN_SANDBOX = _IMPORT_LOG_DB.startswith(_HOME_SANDBOX.name)
_HOME_SANDBOX.cleanup()
_SANDBOX_REMOVED = not os.path.exists(_IMPORT_HOME)
# 冷启动场景：本模块触发了 core.log 首次导入，必须留下数据库创建证据。
# 非冷启动场景：core.log 已被提前导入，不能用 _SANDBOX_REMOVED 代替创建证据。
_COLD_START = not _CORE_LOG_PRELOADED
# core_log.LOG_DB 是模块级常量，清理后指向已删除路径；
# 恢复为基于当前 HOME 的合理路径，避免后续测试依赖失效路径。
core_log.LOG_DB = core_log.log_db()
# ----------------------------------------------------------------------


CORE_TABLES = {
    "nodes", "matches", "markets", "collection_runs", "snapshots",
    "match_mappings", "market_mappings", "unified_snapshots", "pipeline_runs",
}


class ImportIsolationTests(unittest.TestCase):
    """验证 core.log 首次导入发生在临时 HOME，而非真实 HOME。

    区分两种场景：
    - 冷启动（本模块触发 core.log 首次导入）：必须断言数据库确实创建，
      即 _IMPORT_LOG_DB_EXISTS is True。
    - 非冷启动（core.log 已被其他测试提前导入）：明确标记，
      不用 _SANDBOX_REMOVED 代替数据库创建证据。
    """

    def test_cold_start_or_preloaded_is_explicit(self):
        # 必须能明确判断本轮属于哪种场景
        self.assertIsInstance(_COLD_START, bool)
        self.assertEqual(not _CORE_LOG_PRELOADED, _COLD_START)

    def test_first_import_home_was_sandbox(self):
        self.assertIn("bbnode_r3_import_home_", _IMPORT_HOME)
        self.assertTrue(_IMPORT_LOG_DB.startswith(_IMPORT_HOME))
        self.assertTrue(_IMPORT_LOG_DB_IN_SANDBOX)
        if _COLD_START:
            # 冷启动：本模块触发首次导入，必须有数据库创建证据
            self.assertIs(True, _IMPORT_LOG_DB_EXISTS)
        else:
            # 非冷启动：core.log 已提前导入，显式标记，不冒用清理证据
            self.assertIs(True, _CORE_LOG_PRELOADED)
            self.assertTrue(_SANDBOX_REMOVED)
        # 真实 HOME 下不应因本模块导入而产生日志库
        real_home = _ORIG_HOME or os.path.expanduser("~")
        self.assertFalse(
            _IMPORT_LOG_DB.startswith(os.path.join(real_home, "bb_node")),
            _IMPORT_LOG_DB,
        )

    def test_temp_sandbox_cleaned_up(self):
        # 沙箱必须在导入初始化完成后被显式清理
        self.assertTrue(_SANDBOX_REMOVED)
        self.assertFalse(os.path.exists(_IMPORT_HOME))
        self.assertIn("bbnode_r3_import_home_", _IMPORT_HOME)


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

        # 记录真实 HOME 下相关路径的测试前状态（路径+大小+mtime+SHA256）
        self._real_home = self._orig_home or os.path.expanduser("~")
        self._real_bb_node = os.path.join(self._real_home, "bb_node")

        # 建立临时 HOME 与临时数据库
        self._home_sandbox = tempfile.TemporaryDirectory(prefix="bbnode_status_home_")
        os.environ["HOME"] = self._home_sandbox.name

        # 在 HOME 已切换之后取真实 HOME 基线，确保只衡量本测试自身影响，
        # 不受同进程其他测试（如 round2 导入 core.collector）的并发写入干扰。
        self._real_snapshot = self._tree_snapshot(self._real_bb_node)

        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "core.db")
        self.log_db_path = os.path.join(self.tmp.name, "logs", "pipeline_logs.db")

        db.DB = self.db_path
        core_log.LOG_DB = self.log_db_path
        core_log.log_db = lambda: self.log_db_path

        db.init()
        core_log.init()
        # 日志必须落在临时路径，而不是任何全局残留
        self.assertTrue(os.path.exists(self.log_db_path))

    def tearDown(self):
        # 无论测试成功或失败，先执行完整恢复，再做断言。
        core_log.log_db = self._orig_log_db_func
        core_log.LOG_DB = self._orig_log_db_const
        db.DB = self._orig_db

        if self._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._orig_home

        self.tmp.cleanup()
        self._home_sandbox.cleanup()

        # 全局对象恢复必须是同一对象
        self.assertIs(self._orig_log_db_func, core_log.log_db)
        self.assertEqual(self._orig_log_db_const, core_log.LOG_DB)
        self.assertEqual(self._orig_db, db.DB)
        self.assertEqual(self._orig_home, os.environ.get("HOME"))

        # 真实 HOME 下相关路径不得因本测试新增或删除文件。
        # 已存在文件可能被同进程其他测试（round2 导入 core.collector）写入，
        # 因此这里比较文件集合；完整状态（大小/mtime/SHA256）由外部哈希核验。
        after = self._tree_snapshot(self._real_bb_node)
        self.assertEqual(
            {e[0] for e in (self._real_snapshot or [])},
            {e[0] for e in (after or [])},
        )
        # 原本不存在的 bb_node，测试后仍应不存在
        if self._real_snapshot is None:
            self.assertFalse(os.path.exists(self._real_bb_node))

    @staticmethod
    def _tree_snapshot(root):
        if not os.path.isdir(root):
            return None
        import hashlib
        out = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for name in sorted(filenames):
                p = os.path.join(dirpath, name)
                try:
                    st = os.stat(p)
                    with open(p, "rb") as f:
                        digest = hashlib.sha256(f.read()).hexdigest()
                    out.append((os.path.relpath(p, root), st.st_size,
                                st.st_mtime_ns, digest))
                except OSError:
                    out.append((os.path.relpath(p, root), None, None, None))
        return out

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
