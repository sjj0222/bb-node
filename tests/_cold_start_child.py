
import json, os, sqlite3, sys
from unittest import mock

home = os.environ["HOME"]
root = os.path.join(home, "bb_node")
print("HOME=%s" % home)
print("BB_NODE_EXISTS_BEFORE=%s" % os.path.exists(root))

sys.path.insert(0, sys.argv[2])
from database import db
import core.log as clog

print("NODE_FILE=%s" % os.path.join(root, "config", "node.json"))
print("LOG_DB=%s" % clog.LOG_DB)
print("CORE_DB=%s" % db.DB)
print("BB_NODE_EXISTS_AFTER_IMPORT=%s" % os.path.exists(root))

import core.collector as collector
print("COLLECTOR_RAW_DIR=%s" % collector.RAW_DIR)

db.init()
c = sqlite3.connect(db.DB)
tables = [r[0] for r in c.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
pr_cols = [r[1] for r in c.execute("PRAGMA table_info(pipeline_runs)")]
c.close()
print("CORE_TABLES=%s" % json.dumps(tables))
print("PIPELINE_RUNS_COLS=%s" % json.dumps(pr_cols))
print("LOG_DB_TABLES=%s" % json.dumps(
    [r[0] for r in sqlite3.connect(clog.LOG_DB).execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]))

page_ok = {"success": True, "data": {"records": [], "total": 0, "size": 50}}
with mock.patch.object(collector, "fetch_response", return_value=page_ok), \
     mock.patch.object(collector, "error"):
    print("RUN_OK=%s" % collector.run_type(3, "ok")["success"])
with mock.patch.object(collector, "fetch_response", side_effect=RuntimeError("boom")), \
     mock.patch.object(collector, "error"):
    try:
        collector.run_type(3, "fail")
        print("RUN_FAIL=no_error")
    except RuntimeError:
        print("RUN_FAIL=raised")

c = sqlite3.connect(db.DB)
c.row_factory = sqlite3.Row
cr = c.execute("SELECT id,started_at,finished_at,success FROM collection_runs ORDER BY id").fetchall()
pr = c.execute("SELECT name,status,started_at,finished_at,collection_run_id FROM pipeline_runs ORDER BY id").fetchall()
c.close()
print("COLLECTION_RUNS=%s" % json.dumps([dict(r) for r in cr]))
print("PIPELINE_RUNS=%s" % json.dumps([dict(r) for r in pr]))
print("FILES=%s" % json.dumps(sorted(
    os.path.join(dp, f) for dp, _, fs in os.walk(root) for f in fs)))
