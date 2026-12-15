"""Shared, closed vocabulary for the region/HQ boundary. No free text in reports."""

import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

METRICS = {"grounding", "relevance", "instruction", "exact", "json", "gold"}
ROLES = ("llm-std", "llm-std-stg", "sys-judge")
DATA_KEY = ("domain", "set_id", "version")
KEY = (*DATA_KEY, "metric")


def require(ok, message="invalid field"):
    if not ok:
        raise ValueError(message)


def fields(data, names):
    require(isinstance(data, dict) and set(data) == set(names), "unexpected or missing fields")


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value))
    return value


def checksum(value):
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value))
    return value


def number(value, low=0, high=1):
    require(type(value) in (float, int) and low <= value <= high and math.isfinite(value))
    return value


def count(n):
    require(type(n) is int and 0 <= n <= 10**9)
    return n


def instant(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9T:+.Z-]{16,40}", value))
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(dt.tzinfo is not None)
    return dt


def now():
    return datetime.now(timezone.utc)


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def create(path, data):
    """Publish only complete files and never overwrite a version or queued report."""
    import tempfile

    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write((encode(data) + "\n").encode())
            output.flush()
            os.fsync(output.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def key(row, cols=KEY):
    return tuple(identifier(row[k]) for k in cols)


def validate_dataset(data):
    fields(data, (*DATA_KEY, "category", "digest", "size", "source", "available", "expires", "rule"))
    key(data, DATA_KEY)
    identifier(data["rule"])
    checksum(data["digest"])
    instant(data["expires"])
    require(data["category"] in ("normal", "hard", "critical", "public"))
    require(0 < count(data["size"]) <= count(data["available"]) <= count(data["source"]))


def validate_routes(routes):
    fields(routes, (*ROLES, "shared_judge"))
    for role in ROLES:
        checksum(routes[role])
    require(type(routes["shared_judge"]) is bool)
    require(routes["llm-std"] != routes["llm-std-stg"], "identical deployments")


def validate_item(item):
    fields(
        item,
        (
            *KEY,
            "digest",
            "min_pairs",
            "min_input",
            "min_coverage",
            "tolerance",
            "target",
            "max_failure",
            "max_p95_ms",
            "required",
        ),
    )
    key(item)
    require(item["metric"] in METRICS)
    checksum(item["digest"])
    require(type(item["required"]) is bool and count(item["min_pairs"]) > 0)
    for f in ("min_input", "min_coverage", "max_failure"):
        number(item[f])
    number(item["max_p95_ms"], 0.001, 10**9)
    number(item["tolerance"], 0, 100)
    if item["target"] is not None:
        require(item["required"])
        number(item["target"], 0, 100)


def validate_plan(plan):
    fields(
        plan,
        [
            "evaluation_id",
            "policy",
            "routes",
            "runner",
            "deadline",
            "items",
            "confidence",
            "resamples",
            "seed",
            "max_requests",
            "independent",
            "comparable",
        ],
    )
    identifier(plan["evaluation_id"])
    identifier(plan["policy"])
    checksum(plan["runner"])
    instant(plan["deadline"])
    validate_routes(plan["routes"])
    require(type(plan["independent"]) is bool and type(plan["comparable"]) is bool)
    number(plan["confidence"], 0.01, 0.99999)
    require(100 <= count(plan["resamples"]) <= 100000)
    count(plan["seed"])
    require(count(plan["max_requests"]) > 0)
    require(isinstance(plan["items"], list) and plan["items"])
    for item in plan["items"]:
        validate_item(item)
    require(len({key(i) for i in plan["items"]}) == len(plan["items"]), "duplicate requirement")


def validate_result(result):
    fields(
        result,
        (
            *KEY,
            "evaluation_id",
            "plan_hash",
            "digest",
            "routes_hash",
            "runner",
            "assignment_hash",
            "total",
            "not_applicable",
            "no_documents",
            "pairs",
            "sides",
            "base",
            "candidate",
            "lower",
            "upper",
            "critical",
        ),
    )
    key(result)
    identifier(result["evaluation_id"])
    require(result["metric"] in METRICS)
    for k in ("digest", "assignment_hash", "plan_hash", "routes_hash", "runner"):
        checksum(result[k])
    total, pairs = count(result["total"]), count(result["pairs"])
    skipped = count(result["not_applicable"]) + count(result["no_documents"])
    require(total > 0 and count(result["critical"]) <= pairs <= total - skipped)
    require(result["metric"] == "grounding" or skipped == 0)
    fields(result["sides"], ("base", "candidate"))
    lost = []
    for side in result["sides"].values():
        fields(side, ("missing", "unanswered", "generation_failed", "judge_failed", "p95_ms"))
        number(side["p95_ms"], 0, 10**9)
        lost.append(sum(count(side[k]) for k in side if k != "p95_ms"))
    require(max(lost) <= total - skipped - pairs <= sum(lost), "inconsistent counts")
    if pairs:
        for k in ("base", "candidate"):
            number(result[k], 0, 100)
        require(number(result["lower"], -100, 100) <= number(result["upper"], -100, 100))
    else:
        require(all(result[k] is None for k in ("base", "candidate", "lower", "upper")))
