"""Weighted paired differences. Resample whole question groups within strata."""

import math
import random
from collections import defaultdict


def summarize(pairs, confidence, resamples, seed):
    if not pairs:
        return dict(base=None, candidate=None, lower=None, upper=None)
    strata = defaultdict(dict)
    for case, a, b in pairs:
        w = case["weight"]
        group = strata[case["stratum"]].setdefault(case["group"], [0.0, 0.0, 0.0])
        group[0] += w
        group[1] += a * w
        group[2] += b * w
    groups = [list(g.values()) for g in strata.values()]
    weights = [sum(row[0] for row in rows) for rows in groups]
    total = sum(weights)
    base, candidate = [sum(row[k] for rows in groups for row in rows) * 100 / total for k in (1, 2)]
    rng = random.Random(seed)
    values = []
    for _ in range(resamples):
        diff = 0
        for rows, weight in zip(groups, weights):
            sample = rng.choices(rows, k=len(rows))
            diff += weight * sum(b - a for w, a, b in sample) / sum(w for w, a, b in sample)
        values.append(max(-100, min(100, diff * 100 / total)))
    values.sort()
    tail = math.floor((1 - confidence) / 2 * resamples)
    return dict(
        base=min(100, base), candidate=min(100, candidate), lower=values[tail], upper=values[-1 - tail]
    )
