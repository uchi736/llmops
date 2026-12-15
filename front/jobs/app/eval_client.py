"""HTTPS client. Persist validated aggregates before sending, reuse on retry."""

import argparse
import http.client
import json
import os
import ssl
from pathlib import Path
from urllib.parse import urlsplit

from eval_contract import (
    create,
    digest,
    encode,
    identifier,
    read,
    require,
    validate_dataset,
    validate_result,
)


def post(action, data):
    host = urlsplit(os.environ["EVAL_HQ"])
    require(host.scheme == "https" and host.hostname and not host.username and host.path in ("", "/"))
    context = ssl.create_default_context(cafile=os.getenv("EVAL_CA") or None)
    token = Path(os.environ["EVAL_TOKEN_FILE"]).read_text().strip()
    connection = http.client.HTTPSConnection(host.hostname, host.port, context=context, timeout=30)
    try:
        connection.request(
            "POST",
            "/v1/" + action,
            encode(data).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer " + token},
        )
        response = connection.getresponse()
        require(response.status == 200, f"HQ status {response.status}")
        return json.load(response)["result"]
    finally:
        connection.close()


def submit(data, folder, send=post):
    validate_result(data)
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = folder / (digest(data) + ".json")
    try:
        create(pending, data)
    except FileExistsError:
        require(read(pending) == data)
    status = send("results", data)
    if status in ("received", "duplicate"):
        pending.unlink(missing_ok=True)
    return status


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("jobs", "register", "suspend", "progress", "results", "retry"))
    p.add_argument("input", nargs="?", help="evaluation ID for jobs, JSON file for writes")
    p.add_argument("--out", type=Path, default=Path(os.getenv("OUT_DIR", "/out")) / "evaluation")
    args = p.parse_args()
    folder = args.out / "pending"
    if args.action == "retry":
        failed = 0
        for path in sorted(folder.glob("*.json")):
            try:
                status = submit(read(path), folder)
                print(status)
                failed += int(status not in ("received", "duplicate"))
            except (ValueError, OSError, http.client.HTTPException):
                failed += 1
        require(failed == 0, "some queued results were not accepted")
    elif args.action == "jobs":
        jobs = post("jobs", {"evaluation_id": identifier(args.input)})
        args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
        for job in jobs:
            path = args.out / (digest(job) + ".job")
            if not path.exists():
                create(path, job)
            require(read(path) == job)
            print(path)
    elif args.action == "results":
        status = submit(read(args.input), folder)
        print(status)
        require(status in ("received", "duplicate"), "result quarantined")
    else:
        data = read(args.input)
        if args.action == "register":
            validate_dataset(data)
        print(post(args.action, data))


if __name__ == "__main__":
    main()
