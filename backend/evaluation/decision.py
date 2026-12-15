"""Evaluate a complete frozen plan against the current ledger, never a global mean."""

from eval_contract import DATA_KEY, digest, instant, key, now


def judge_item(item, info, result, conflict, plan_comparable=True):
    if not info:
        return "hold", "unregistered"
    data, status = info
    if status != "active" or instant(data["expires"]) <= now():
        return "hold", "inactive"
    if item["digest"] != data["digest"]:
        return "hold", "version_mismatch"
    if data["category"] in ("public", "critical") and item["metric"] not in ("gold", "exact"):
        return "hold", "version_mismatch"
    if conflict:
        return "hold", "conflict"
    if result is None:
        return "hold", "missing"
    n = result["total"]
    if n != data["size"] or result["digest"] != data["digest"]:
        return "hold", "count_or_version"
    n -= result["not_applicable"] + result["no_documents"]
    if n == 0:
        return "hold", "no_cases"
    candidate = result["sides"]["candidate"]
    failures = candidate["generation_failed"] + candidate["unanswered"]
    if failures / n > item["max_failure"] or (
        plan_comparable and candidate["p95_ms"] > item["max_p95_ms"]
    ):
        return "fail", "operations"
    if result["critical"]:
        return "fail", "critical"
    if data["category"] == "critical" and result["pairs"] < n:
        return "hold", "critical_incomplete"
    if (
        result["pairs"] < item["min_pairs"]
        or result["pairs"] / n < item["min_coverage"]
        or data["available"] / data["source"] < item["min_input"]
    ):
        return "hold", "coverage"
    if result["upper"] < -item["tolerance"]:
        return "fail", "regression"
    if result["lower"] < -item["tolerance"]:
        return "hold", "uncertain"
    target = item["target"]
    if target is not None:
        if result["upper"] < target:
            return "keep", "target_missed"
        if result["lower"] < target:
            return "hold", "target_uncertain"
    return "pass", "maintained" if target is None else "improved"


def decide(plan, invalid, manifests, results):
    rows, blocks = [], []
    if invalid:
        blocks.append("invalidated")
    if instant(plan["deadline"]) <= now():
        blocks.append("expired")
    if plan["routes"]["shared_judge"] and not plan["independent"]:
        blocks.append("independent_review")
    if not plan["comparable"]:
        blocks.append("performance_unverified")
    required = [item for item in plan["items"] if item["required"]]
    if not any(i["domain"] == "public" for i in required):
        blocks.append("public_required")
    if not any(i["target"] is not None for i in required):
        blocks.append("missing_target")
    for item in plan["items"]:
        result, conflict = results.get(key(item), (None, False))
        status, reason = judge_item(
            item, manifests.get(key(item, DATA_KEY)), result, conflict, plan["comparable"]
        )
        rows.append(dict(item=item, status=status, reason=reason, result=result))
    flags = {r["status"] for r in rows if r["item"]["required"]}
    if invalid:
        status = "hold"
    elif "fail" in flags:
        status = "fail"
    elif blocks or "hold" in flags or not required:
        status = "hold"
    elif "keep" in flags:
        status = "keep"
    else:
        status = "pending"
    return dict(
        evaluation_id=plan["evaluation_id"],
        plan_hash=digest(plan),
        status=status,
        blocks=blocks,
        rows=rows,
    )
