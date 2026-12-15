"""Emit a synthetic HQ rehearsal to a new local folder. No access to live services."""

import argparse
from pathlib import Path

from scenario import EID, ROUTES, dataset, plan_for, mock_model, trace
from approval import authorize
from compare_models import compare
from eval_contract import create, encode
from ledger import ledger
from release_check import check_release
from report import render


def demo(folder, client=None):
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    datasets = [
        dataset("public"),
        dataset("design"),
        dataset("quality"),
        dataset("admin", "risk", "critical"),
    ]
    plan = plan_for(datasets)
    create(folder / "plan.json", plan)
    create(folder / "routes.json", ROUTES)
    (folder / "reviewed.jsonl").write_text("".join(encode(trace(i)) + "\n" for i in range(4)))
    with ledger(folder / "drill.sqlite") as db:
        for data in datasets:
            manifest = data["manifest"]
            db.register(manifest["domain"], manifest)
        db.issue("planner", plan)
        for data in datasets:
            domain = data["manifest"]["domain"]
            (job,) = db.jobs(domain, EID)
            create(folder / (domain + ".job"), job)
            create(folder / (domain + ".dataset"), data)
            result = compare(data, job, lambda: ROUTES, mock_model)
            if db.receive(domain, result) != "received":
                raise RuntimeError("unexpected submission status")
        before = db.report(EID)
        if client:
            from report import project

            project(before, client)
            project(before, client)
        authorize(db, EID, "reviewer", "review-001", True)
        check_release(
            db,
            EID,
            "prepare",
            "ops",
            "ticket-001",
            ROUTES,
            {"backup_id": "backup-001", "recovery_ready": True},
        )
        probes = dict(response=True, failure_rate=True, latency=True, domains=True)
        test = {**ROUTES, "llm-std": ROUTES["llm-std-stg"]}
        status = check_release(db, EID, "switched", "ops", "latency", test, dict(probes, latency=False))
        if status != "restore_required":
            raise RuntimeError("expected recovery")
        check_release(db, EID, "restored", "ops", "latency", ROUTES, probes)
        history = db.events(EID)
        create(folder / "history.json", history)
        html = render(before, history, drill=True)
        (folder / "index.html").write_text(html, encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    demo(parser.parse_args().folder)
