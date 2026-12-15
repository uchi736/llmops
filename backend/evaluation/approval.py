"""HQ decisions. Bind human authorization to the complete, unrounded report."""

from eval_contract import digest, identifier, require


def latest(db, eid):
    return next(
        (
            row
            for row in reversed(db.events(eid))
            if row["kind"] in ("approved", "rejected", "prepared", "switched", "restored")
        ),
        None,
    )


def authorize(db, eid, actor, reason, approved):
    report = db.report(eid)
    events = db.events(eid)
    require(latest(db, eid) is None, "already decided")
    require(all(e["actor"] != actor for e in events if e["kind"] == "issued"), "self approval")
    if approved:
        require(report["status"] == "pending", "not eligible")
    db.event(
        actor,
        eid,
        "approved" if approved else "rejected",
        {
            "reason": identifier(reason),
            "report_hash": digest(report),
            "plan_hash": report["plan_hash"],
            "routes": db.plan(eid)[0]["routes"],
            "decision": report["status"],
        },
    )
