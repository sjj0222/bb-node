import os
import time
import logging
import sqlite3

def base_dir():
    """Resolve at call time so an isolated HOME is honoured."""
    return os.path.expanduser("~/bb_node")


BASE = base_dir()
# core.log 的日志持久化使用独立数据库文件，绝不写入 V0.3 核心库 data/bb.db，
# 也绝不创建旧版 pipeline_runs 表。核心库严格保持九张 V0.3 业务表。
LOG_DB = os.path.join(BASE, "data", "logs", "pipeline_logs.db")


def log_path():
    return os.path.join(base_dir(), "data", "logs", "bb-node.log")


def log_db():
    return os.path.join(base_dir(), "data", "logs", "pipeline_logs.db")
LOG = os.path.join(BASE, "data", "logs", "bb-node.log")

_LOGGING_READY = False


def _ensure_logging():
    """Bind the file log handler lazily.

    basicConfig() at import time would capture the real HOME before a test can
    isolate it, so the handler is created on first use instead.
    """
    global _LOGGING_READY
    if _LOGGING_READY:
        return
    os.makedirs(os.path.dirname(log_path()), exist_ok=True)
    logging.basicConfig(
        filename=log_path(),
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    _LOGGING_READY = True


def _connect():
    path = log_db()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    return c


def init():
    c = _connect()
    c.execute("""create table if not exists pipeline_logs(
    id integer primary key,
    run_id text,
    stage text,
    source text,
    start_time integer,
    end_time integer,
    status text,
    input_count integer,
    output_count integer,
    message text
    )""")
    c.commit()
    c.close()


def start(stage, source=""):
    run_id = str(int(time.time() * 1000))
    t = int(time.time() * 1000)
    c = _connect()
    c.execute("""insert into pipeline_logs
    (run_id,stage,source,start_time,status)
    values(?,?,?,?,?)""",
              (run_id, stage, source, t, "RUNNING"))
    c.commit()
    c.close()
    _ensure_logging()
    logging.info("%s START run=%s source=%s", stage, run_id, source)
    return run_id


def finish(run_id, status="SUCCESS", input_count=0,
           output_count=0, message=""):
    t = int(time.time() * 1000)
    c = _connect()
    c.execute("""update pipeline_logs
    set end_time=?,status=?,input_count=?,
    output_count=?,message=? where run_id=?""",
              (t, status, input_count, output_count, message, run_id))
    row = c.execute(
        "select stage,source from pipeline_logs where run_id=?",
        (run_id,)).fetchone()
    c.commit()
    c.close()
    stage, source = row if row else ("UNKNOWN", "")
    _ensure_logging()
    logging.info(
        "%s END run=%s source=%s status=%s in=%s out=%s %s",
        stage, run_id, source, status, input_count, output_count, message)


def error(stage, e):
    _ensure_logging()
    logging.exception("%s ERROR %s", stage, e)


init()
