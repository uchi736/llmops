"""Freeze an approved JSONL export locally. Only the manifest may leave the region."""

import argparse
import json
import random
from pathlib import Path
from capture_input import capture, normalize
from eval_contract import create, encode, digest, identifier, require, validate_dataset


def split_keys(row):
    messages = row.get("request", {}).get("messages") or []
    question = next(
        (
            m.get("content")
            for m in reversed(messages)
            if isinstance(m, dict) and m.get("role") == "user"
        ),
        "",
    )
    keys = {("conversation", identifier(row["conversation"])), ("group", identifier(row["group"]))}
    if isinstance(question, str) and question:
        keys.add(("question", digest(normalize(question))))
    return keys


def stratified(cases, seed, limit):
    rng = random.Random(seed)
    rng.shuffle(cases)
    if limit is None or limit >= len(cases):
        return cases
    strata = {}
    for case in cases:
        strata.setdefault(case["stratum"], []).append(case)
    require(limit >= len(strata), "sample must cover every stratum")
    quotas = {k: 1 for k in strata}
    for _ in range(limit - len(strata)):
        group = max(strata, key=lambda k: len(strata[k]) * limit / len(cases) - quotas[k])
        quotas[group] += 1
    selected = []
    for name, rows in strata.items():
        for case in rows[: quotas[name]]:
            selected.append(dict(case, weight=case["weight"] * len(rows) / quotas[name]))
    rng.shuffle(selected)
    return selected


def build(rows, domain, set_id, version, category, rule, expires, seed=0, limit=None):
    excluded = set()
    for row in rows:
        if row.get("purpose") == "optimize":
            excluded.update(split_keys(row))
    # Propagate exclusions through a chain of linked groups and conversations.
    candidates = [
        r for r in rows if r.get("purpose") == "compare" and r.get("origin") in ("public", "production")
    ]
    while True:
        before = len(excluded)
        for row in candidates:
            keys = split_keys(row)
            if keys & excluded:
                excluded.update(keys)
        if before == len(excluded):
            break
    unique, source, available = {}, 0, 0
    for row in rows:
        if (
            row.get("origin") != ("public" if category == "public" else "production")
            or row.get("purpose") != "compare"
            or row.get("category") != category
        ):
            continue
        source += 1
        if split_keys(row) & excluded:
            continue
        try:
            item = capture(row)
            if category in ("critical", "public"):
                require(isinstance(item.get("gold"), str) and item["gold"].strip())
        except (KeyError, TypeError, ValueError):
            continue
        available += 1
        k = digest([item["app"], item["node"], item["messages"], item["generation"]])
        if k in unique:
            require(unique[k].get("gold") == item.get("gold"), "conflicting gold")
        else:
            unique[k] = item
    cases = sorted(unique.values(), key=digest)
    cases = stratified(cases, seed, limit)
    if category == "critical":
        require(available == source and limit is None, "incomplete critical set")
    payload = {"seed": seed, "cases": cases}
    manifest = dict(
        domain=domain,
        set_id=set_id,
        version=version,
        category=category,
        rule=rule,
        expires=expires,
        size=len(payload["cases"]),
        source=source,
        available=available,
    )
    manifest["digest"] = digest([manifest, payload])
    validate_dataset(manifest)
    return {"manifest": manifest, **payload}


def verify(dataset):
    manifest = dict(dataset["manifest"])
    validate_dataset(manifest)
    expected = manifest.pop("digest")
    payload = {"seed": dataset["seed"], "cases": dataset["cases"]}
    require(
        len(payload["cases"]) == manifest["size"] and digest([manifest, payload]) == expected,
        "dataset mismatch",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    for field in ("domain", "set_id", "version", "category", "rule", "expires"):
        parser.add_argument("--" + field.replace("_", "-"), required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--limit", type=int)
    args = vars(parser.parse_args())
    source, out = args.pop("input"), args.pop("output")
    result = build(
        [json.loads(line) for line in source.read_text().splitlines() if line.strip()], **args
    )
    create(out, result)
    print(encode(result["manifest"]))
