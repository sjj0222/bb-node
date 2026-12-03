import time
from database.db import connect


def start_run(name, collection_run_id=None, db=None):
    c = connect(db)
    if collection_run_id is not None:
        row = c.execute(
            "SELECT id FROM collection_runs WHERE id=?", (collection_run_id,)
        ).fetchone()
        if row is None:
            c.close()
            raise ValueError("unknown collection_run_id")
    cur = c.execute(
        "INSERT INTO pipeline_runs(name,status,started_at,collection_run_id) VALUES (?,?,?,?)",
        (name, "running", int(time.time() * 1000), collection_run_id),
    )
    run_id = cur.lastrowid
    c.commit()
    c.close()
    return run_id


def finish_run(run_id, status="success", error=None, db=None):
    c = connect(db)
    row = c.execute(
        "SELECT status FROM pipeline_runs WHERE id=?", (run_id,)
    ).fetchone()
    if row is None:
        c.close()
        raise ValueError("unknown pipeline run")
    if row["status"] != "running":
        c.close()
        raise ValueError("pipeline run already finished")
    c.execute(
        "UPDATE pipeline_runs SET status=?,finished_at=?,error=? WHERE id=?",
        (status, int(time.time() * 1000), error, run_id),
    )
    c.commit()
    c.close()


def get_run(run_id, db=None):
    c = connect(db)
    row = c.execute("SELECT * FROM pipeline_runs WHERE id=?", (run_id,)).fetchone()
    c.close()
    return dict(row) if row else None
