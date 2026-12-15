"""Run a registered public set at HQ, including a fresh baseline for every plan."""

from compare_models import compare
from eval_contract import read, require


def benchmark(dataset, job, routes):
    require(job["item"]["domain"] == "public" and dataset["manifest"]["category"] == "public")
    require(job["item"]["metric"] in ("gold", "exact"))
    return compare(dataset, job, lambda: read(routes))
