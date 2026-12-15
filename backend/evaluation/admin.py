"""Local HQ CLI. Protect its OS account and database. The API cannot run these commands."""

import argparse
import os
import pwd
from pathlib import Path

from approval import authorize
from compare_models import runner_version
from eval_contract import create, encode, identifier, read, require
from ledger import ledger
from preflight import inspect_routes
from public_benchmark import benchmark
from release_check import check_release
from report import project, render


def operator(cmd):
    # Only the local HQ account may perform its assigned actions.
    actor = identifier(pwd.getpwuid(os.getuid()).pw_name)
    roles = read(Path(__file__).parent / "secrets" / "roles.json")
    role = roles.get(actor)
    require(role in ("planner", "approver", "operator", "reader"), "unrecognized HQ account")
    if cmd in ("approve", "reject"):
        require(role == "approver", "approval role required")
    elif cmd in ("prepare", "switched", "restored"):
        require(role == "operator", "operations role required")
    elif cmd not in ("report", "html", "audit", "catalog"):
        require(role == "planner", "planner role required")
    return actor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.getenv("EVAL_DB", "/state/ledger.sqlite"))
    actions = parser.add_subparsers(dest="command", required=True)
    commands = {
        "runner": [],
        "catalog": [],
        "register-public": ["file"],
        "issue": ["file"],
        "jobs": ["eid"],
        "benchmark": ["dataset", "job", "routes", "output"],
        "receive-public": ["file"],
        "report": ["eid"],
        "html": ["eid"],
        "audit": ["eid"],
        "project": ["eid"],
        "approve": ["eid", "reason"],
        "reject": ["eid", "reason"],
        "invalidate": ["eid", "reason"],
    }
    for action in ("prepare", "switched", "restored"):
        commands[action] = ["eid", "reason", "inventory", "checks"]
    for name, options in commands.items():
        sub = actions.add_parser(name)
        for option in options:
            sub.add_argument(option)
    args = parser.parse_args()
    cmd = args.command
    if cmd == "runner":
        return print(runner_version())
    actor = operator(cmd)
    if cmd == "benchmark":
        return create(args.output, benchmark(read(args.dataset), read(args.job), args.routes))
    if cmd in ("prepare", "switched", "restored"):
        live = inspect_routes(
            read(args.inventory), os.environ, after_switch=cmd != "prepare", recovery=cmd == "restored"
        )
    with ledger(args.db) as db:
        if cmd == "catalog":
            print(encode(db.catalog()))
        elif cmd == "register-public":
            print(db.register("public", read(args.file)))
        elif cmd == "issue":
            plan = read(args.file)
            require(plan["runner"] == runner_version(), "runner mismatch")
            db.issue(actor, plan)
        elif cmd == "jobs":
            print(encode(db.jobs("public", args.eid)))
        elif cmd == "receive-public":
            print(db.receive("public", read(args.file)))
        elif cmd == "report":
            print(encode(db.report(args.eid)))
        elif cmd == "html":
            print(render(db.report(args.eid), db.events(args.eid)))
        elif cmd == "audit":
            print(encode(db.events(args.eid)))
        elif cmd == "project":
            from mlflow.tracking import MlflowClient

            client = MlflowClient(tracking_uri=os.getenv("HQ_MLFLOW_URI", "http://127.0.0.1:5000"))
            project(db.report(args.eid), client)
            db.event(actor, args.eid, "projected", {})
        elif cmd == "invalidate":
            db.invalidate(actor, args.eid, args.reason)
        elif cmd in ("approve", "reject"):
            authorize(db, args.eid, actor, args.reason, cmd == "approve")
        else:
            if cmd == "prepare" and db.plan(args.eid)[0]["routes"] != live:
                db.invalidate(actor, args.eid, "route_changed")
                state = "invalidated"
            else:
                state = check_release(db, args.eid, cmd, actor, args.reason, live, read(args.checks))
    if cmd in ("prepare", "switched", "restored"):
        print(state)
        if state != "ok":
            raise SystemExit(2)


if __name__ == "__main__":
    main()
