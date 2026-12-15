"""Operator checks. Never change the gateway or the deployment."""

from approval import latest
from eval_contract import digest, fields, identifier, require


def check_release(db, eid, action, actor, reason, live, checks=None):
    last = latest(db, eid)
    require(last, "no approval")
    required = {
        "prepare": ("approved",),
        "switched": ("prepared",),
        "restored": ("prepared", "switched"),
    }
    require(last["kind"] in required[action], "invalid transition")
    approval = next(e for e in db.events(eid) if e["kind"] == "approved")
    require(actor != approval["actor"], "operator must differ from approver")
    evidence = approval["details"]
    old = evidence["routes"]
    expected = old["llm-std-stg"] if action == "switched" else old["llm-std"]
    require(
        live["sys-judge"] == old["sys-judge"] and live["llm-std"] == expected,
        "unexpected production route or judge",
    )
    if action != "restored":
        report = db.report(eid)
        require(live["llm-std-stg"] == old["llm-std-stg"], "candidate changed")
        require(
            report["status"] == "pending" and digest(report) == evidence["report_hash"], "approval stale"
        )
    if action == "prepare":
        require(live == old, "route mismatch")
        previous = db.db.execute("""SELECT kind,details FROM events WHERE kind IN
            ('prepared','switched','restored') ORDER BY seq DESC LIMIT 1""").fetchone()
        require(not previous or previous[0] != "prepared", "release in progress")
        if previous and previous[0] == "switched":
            import json

            prior = json.loads(previous[1])
            require(all(prior["checks"].values()), "restore required")
            require(live["llm-std"] == prior["routes"]["llm-std"], "unexpected prior model")
        fields(checks, ("backup_id", "recovery_ready"))
        identifier(checks["backup_id"])
        require(checks["recovery_ready"] is True)
    else:
        active = db.db.execute("""SELECT evaluation_id FROM events WHERE kind IN
            ('prepared','switched','restored') ORDER BY seq DESC LIMIT 1""").fetchone()
        require(active and active[0] == eid, "different release active")
        fields(checks, ("response", "failure_rate", "latency", "domains"))
        require(all(type(value) is bool for value in checks.values()))
        require(action == "switched" or all(checks.values()), "recovery not verified")
    db.event(
        actor,
        eid,
        "prepared" if action == "prepare" else action,
        {
            "reason": identifier(reason),
            "routes": live,
            "checks": checks,
            "previous": old["llm-std"],
            "report_hash": evidence["report_hash"],
        },
    )
    return "restore_required" if action == "switched" and not all(checks.values()) else "ok"
