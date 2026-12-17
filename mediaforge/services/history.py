from __future__ import annotations

import json
import os
import psutil
import sqlite3
from contextlib import closing
from pathlib import Path

from mediaforge.services.settings import data_dir
from mediaforge.core.models import Job


class HistoryStore:
    def __init__(self, settings=None, path: Path | None = None):
        self.path = path or data_dir() / "history.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.owner = f"{os.getpid()}:{psutil.Process().create_time()}"
        with closing(self._connect()) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, created_at TEXT, data TEXT NOT NULL)")
            connection.execute("CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created_at)")
            connection.execute("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, owner TEXT, data TEXT NOT NULL)")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def record(self, job):
        with closing(self._connect()) as connection, connection:
            connection.execute("INSERT OR REPLACE INTO jobs VALUES (?, ?, ?)",
                               (job.id, job.created_at, json.dumps(job.to_dict(), ensure_ascii=False)))
            connection.execute("DELETE FROM pending WHERE id=?", (job.id,))

    def enqueue(self, jobs):
        with closing(self._connect()) as db, db:
            db.executemany("INSERT INTO pending VALUES (?,?,?)",
                           ((j.id, self.owner, json.dumps(j.to_dict(), ensure_ascii=False)) for j in jobs))

    def discard(self, ids):
        with closing(self._connect()) as db, db:
            db.executemany("DELETE FROM pending WHERE id=?", ((key,) for key in ids))

    def release(self, ids):
        with closing(self._connect()) as db, db:
            db.executemany("UPDATE pending SET owner='' WHERE id=? AND owner=?",
                           ((key, self.owner) for key in ids))

    def recover(self):
        # Claim orphaned jobs atomically. Never steal another running instance's work.
        jobs = []
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            live = set()
            for key, owner, data in db.execute("SELECT id,owner,data FROM pending ORDER BY rowid").fetchall():
                if owner in live:
                    continue
                if owner:
                    try:
                        pid, started = owner.split(":")
                        if psutil.Process(int(pid)).create_time() == float(started):
                            live.add(owner)
                            continue
                    except psutil.NoSuchProcess:
                        pass
                    except (psutil.AccessDenied, ValueError):
                        continue
                item = json.loads(data)
                params = item["params"]
                # A restart invalidates the original overwrite consent.
                params.pop("overwrite_confirmed", None)
                params["overwrite"] = "rename"
                jobs.append(Job(item["category"], item["inputs"], item["target_format"],
                                item["output_dir"], params, id=key, created_at=item["created_at"],
                                message="上次未完成 · 等待重新开始（重名自动改名）"))
                db.execute("UPDATE pending SET owner=? WHERE id=?", (self.owner, key))
        return jobs

    def clear(self):
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM jobs")

    def stats(self):
        with closing(self._connect()) as db:
            return dict(db.execute("SELECT json_extract(data,'$.status'),count(*) FROM jobs GROUP BY 1"))

    def page(self, query="", status="", category="", page=0, size=50):
        filters, args = [], []
        for key, value in (("status", status), ("category", category)):
            if value:
                filters.append(f"json_extract(data,'$.{key}')=?")
                args.append(value)
        if query.strip():
            filters.append("""(instr(lower(json_extract(data,'$.target_format')),lower(?))>0
                            OR EXISTS (SELECT 1 FROM json_each(jobs.data,'$.inputs')
                                       WHERE instr(lower(value),lower(?))>0))""")
            args.extend([query.strip()] * 2)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            total = db.execute("SELECT count(*) FROM jobs" + where, args).fetchone()[0]
            page = min(max(0, page), max(0, (total - 1) // size))
            rows = db.execute("SELECT data FROM jobs" + where +
                              " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                              (*args, size, page * size)).fetchall()
        return [json.loads(row[0]) for row in rows], total, page

    def load(self, limit: int = 500) -> list[dict]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute("SELECT data FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [json.loads(row[0]) for row in rows]
