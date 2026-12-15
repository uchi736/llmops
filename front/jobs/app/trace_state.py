"""Persistent, per-project inbox. No prompts, answers or judge comments in SQLite."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid5, NAMESPACE_URL


@contextmanager
def inbox(path):
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS cursor(project TEXT PRIMARY KEY, until_time TEXT);
            CREATE TABLE IF NOT EXISTS queue(
                project TEXT, trace TEXT, version TEXT, attempt INTEGER DEFAULT 0,
                PRIMARY KEY(project, trace, version));
            CREATE TABLE IF NOT EXISTS finished(
                project TEXT, trace TEXT, version TEXT, PRIMARY KEY(project,trace,version));
            CREATE TABLE IF NOT EXISTS scores(
                project TEXT, trace TEXT, node TEXT, version TEXT, status TEXT,
                score_id TEXT UNIQUE, value INTEGER, updated TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(project,trace,node,version));
        """)
        yield db


def collect(db, project, version, get, limit, overlap, lookback):
    now = datetime.now(timezone.utc)
    row = db.execute("SELECT until_time FROM cursor WHERE project=?", (project,)).fetchone()
    start = (
        datetime.fromisoformat(row[0]) - timedelta(seconds=overlap)
        if row
        else now - timedelta(seconds=lookback)
    )
    page = 1
    while True:
        response = get(
            "/api/public/traces",
            {
                "fromTimestamp": start.isoformat(),
                "toTimestamp": now.isoformat(),
                "page": page,
                "orderBy": "timestamp.asc",
                "limit": limit,
            },
        )
        traces = response["data"]
        pages = response.get("meta", {}).get("totalPages")
        if pages is None and len(traces) >= limit:
            raise ValueError("missing page metadata")
        with db:
            db.executemany(
                """INSERT OR IGNORE INTO queue(project,trace,version)
                SELECT ?1,?2,?3 WHERE NOT EXISTS (
                SELECT 1 FROM finished WHERE project=?1 AND trace=?2 AND version=?3)""",
                ((project, item["id"], version) for item in traces),
            )
        if page >= (pages or 0):
            break
        if not traces:
            raise ValueError("incomplete trace page")
        page += 1
    with db:
        db.execute("INSERT OR REPLACE INTO cursor VALUES (?,?)", (project, now.isoformat()))


def score_id(project, trace, node, version):
    return str(uuid5(NAMESPACE_URL, "\0".join((project, trace, node, "grounding", version))))


def record(db, key, status, value=None):
    with db:
        db.execute(
            """INSERT OR REPLACE INTO scores
            (project,trace,node,version,status,score_id,value) VALUES (?,?,?,?,?,?,?)""",
            (*key, status, score_id(*key), value),
        )


def summary(db, project, version):
    counts = dict(
        db.execute(
            """SELECT status, count(*) FROM scores
        WHERE project=? AND version=? GROUP BY status""",
            (project, version),
        )
    )
    total = sum(counts.get(k, 0) for k in ("missing", "judge_failed", "sending", "scored", "shadow"))
    return {
        "counts": counts,
        "applicable": total,
        "input_rate": (total - counts.get("missing", 0)) / total if total else None,
        "valid_rate": (counts.get("scored", 0) + counts.get("shadow", 0)) / total if total else None,
    }
