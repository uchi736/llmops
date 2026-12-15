"""HQ-only SQLite ledger. One write transaction per request, including revalidation."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from decision import decide
from eval_contract import (
    DATA_KEY,
    count,
    digest,
    encode,
    fields,
    identifier,
    instant,
    key,
    now,
    require,
    validate_dataset,
    validate_plan,
    validate_result,
)


@contextmanager
def ledger(path):
    db = sqlite3.connect(path, timeout=10)
    try:
        db.executescript(Path(__file__).with_name("schema.sql").read_text())
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield Ledger(db)
    finally:
        db.close()


class Ledger:
    def __init__(self, db):
        self.db = db

    def event(self, actor, eid, kind, details):
        self.db.execute(
            "INSERT INTO events(created,actor,evaluation_id,kind,details) VALUES(?,?,?,?,?)",
            (now().isoformat(), identifier(actor), eid, kind, encode(details)),
        )

    def events(self, eid):
        return [
            dict(time=t, actor=a, kind=k, details=json.loads(d))
            for t, a, k, d in self.db.execute(
                "SELECT created,actor,kind,details FROM events WHERE evaluation_id=? ORDER BY seq",
                (eid,),
            )
        ]

    def invalidate(self, actor, eid, reason):
        self.plan(eid)
        self.db.execute("UPDATE plans SET invalid=1 WHERE evaluation_id=?", (eid,))
        self.event(actor, eid, "invalidated", {"reason": identifier(reason)})

    def catalog(self):
        entries = self.db.execute("SELECT manifest,status FROM datasets ORDER BY domain,set_id,version")
        return [dict(manifest=json.loads(data), status=status) for data, status in entries]

    def manifest(self, identity):
        row = self.db.execute(
            "SELECT manifest,status FROM datasets WHERE domain=? AND set_id=? AND version=?", identity
        ).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def register(self, actor, data):
        validate_dataset(data)
        require(actor == data["domain"] and (actor == "public") == (data["category"] == "public"))
        identity = key(data, DATA_KEY)
        old = self.manifest(identity)
        if old:
            require(old[0] == data, "immutable dataset")
            return old[1]
        self.db.execute("INSERT INTO datasets VALUES(?,?,?,?,'active')", (*identity, encode(data)))
        self.event(actor, None, "register", data)
        return "active"

    def suspend(self, actor, record):
        fields(record, [*DATA_KEY, "status"])
        identity = key(record, DATA_KEY)
        require(actor == identity[0] and record["status"] in ("stopped", "retired"))
        old = self.manifest(identity)
        require(old and (old[1] != "retired" or record["status"] == "retired"))
        self.db.execute(
            "UPDATE datasets SET status=? WHERE domain=? AND set_id=? AND version=?",
            (record["status"], *identity),
        )
        self.event(actor, None, "suspend", record)
        return record["status"]

    def issue(self, actor, plan):
        validate_plan(plan)
        require(instant(plan["deadline"]) > now(), "expired plan")
        domains = {i["domain"] for i in plan["items"] if i["required"]}
        mandatory = {r[0] for r in self.db.execute("SELECT domain FROM mandatory")}
        require(mandatory <= domains, "required domain removed")
        for item in plan["items"]:
            info = self.manifest(key(item, DATA_KEY))
            if info and info[0]["category"] in ("public", "critical"):
                require(item["metric"] in ("gold", "exact"))
                if info[0]["category"] == "critical":
                    require(item["required"])
        self.db.executemany("INSERT OR IGNORE INTO mandatory VALUES(?)", [(d,) for d in domains])
        self.db.execute(
            "INSERT INTO plans(evaluation_id, plan) VALUES(?,?)", (plan["evaluation_id"], encode(plan))
        )
        self.event(actor, plan["evaluation_id"], "issued", {"plan_hash": digest(plan)})

    def plan(self, eid):
        row = self.db.execute(
            "SELECT plan,invalid FROM plans WHERE evaluation_id=?", (identifier(eid),)
        ).fetchone()
        require(row, "unknown plan")
        return json.loads(row[0]), bool(row[1])

    def jobs(self, actor, eid):
        plan, invalid = self.plan(eid)
        require(not invalid and instant(plan["deadline"]) > now())
        common = {
            k: plan[k]
            for k in (
                "evaluation_id",
                "policy",
                "routes",
                "runner",
                "deadline",
                "confidence",
                "resamples",
                "seed",
                "max_requests",
            )
        }
        jobs = []
        for item in plan["items"]:
            if item["domain"] != actor:
                continue
            info = self.manifest(key(item, DATA_KEY))
            if (
                info
                and info[1] == "active"
                and instant(info[0]["expires"]) > now()
                and info[0]["digest"] == item["digest"]
            ):
                job = dict(common, item=item, plan_hash=digest(plan))
                jobs.append(job)
        return jobs

    def progress(self, actor, record):
        fields(record, ("evaluation_id", "domain", "state", "processed", "retries", "reason"))
        require(record["domain"] == actor)
        require(record["state"] in ("accepted", "running", "completed", "failed", "cancelled"))
        require(record["reason"] in ("ok", "network", "rate_limit", "invalidated", "job_error"))
        count(record["processed"])
        count(record["retries"])
        eid = record["evaluation_id"]
        require(any(i["domain"] == actor for i in self.plan(eid)[0]["items"]))
        if record["reason"] == "invalidated":
            self.db.execute("UPDATE plans SET invalid=1 WHERE evaluation_id=?", (eid,))
        self.event(actor, eid, "progress", record)

    def receive(self, actor, result):
        validate_result(result)
        require(result["domain"] == actor)
        eid = result["evaluation_id"]
        identity = key(result)
        plan, invalid = self.plan(eid)
        require(not invalid and instant(plan["deadline"]) > now())
        item = next((i for i in plan["items"] if key(i) == identity), None)
        require(item is not None, "unassigned")
        info = self.manifest(identity[:3])
        require(info and info[1] == "active" and instant(info[0]["expires"]) > now())
        payload = encode(result)
        prev = self.db.execute(
            """SELECT payload, conflict FROM results WHERE evaluation_id=?
            AND domain=? AND set_id=? AND version=? AND metric=?""",
            (eid, *identity),
        ).fetchone()
        if prev and prev[0] == payload:
            return "conflict" if prev[1] else "duplicate"
        if (
            result["plan_hash"] != digest(plan)
            or result["routes_hash"] != digest(plan["routes"])
            or result["runner"] != plan["runner"]
            or not any(
                key(j["item"]) == identity and digest(j) == result["assignment_hash"]
                for j in self.jobs(actor, eid)
            )
        ):
            self.db.execute("UPDATE plans SET invalid=1 WHERE evaluation_id=?", (eid,))
            self.event(actor, eid, "invalidated", {"scope": identity})
            return "invalidated"
        conflict = (
            prev is not None
            or item["digest"] != result["digest"]
            or info[0]["digest"] != result["digest"]
            or info[0]["size"] != result["total"]
        )
        self.db.execute(
            """INSERT INTO results VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(evaluation_id,domain,set_id,version,metric) DO UPDATE SET conflict=1""",
            (eid, *identity, payload, int(conflict)),
        )
        status = "conflict" if conflict else "received"
        self.event(actor, eid, status, {"scope": identity, "digest": digest(result)})
        return status

    def report(self, eid):
        plan, invalid = self.plan(eid)
        info = {key(i, DATA_KEY): self.manifest(key(i, DATA_KEY)) for i in plan["items"]}
        results = {}
        for payload, conflict in self.db.execute(
            "SELECT payload,conflict FROM results WHERE evaluation_id=?", (eid,)
        ):
            result = json.loads(payload)
            results[key(result)] = (result, conflict)
        report = decide(plan, invalid, info, results)
        for row in report["rows"]:
            manifest = info[key(row["item"], DATA_KEY)]
            row["manifest"] = manifest[0] if manifest else None
        return report
