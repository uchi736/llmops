"""Small, entirely synthetic fixture. Thresholds are for tests only."""

import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401  (register application paths)
from build_evalset import build
from compare_models import compare, runner_version
from eval_contract import digest
from ledger import ledger

FUTURE = "2099-01-01T00:00:00Z"
ROUTES = {
    "llm-std": digest("old"),
    "llm-std-stg": digest("new"),
    "sys-judge": digest("judge"),
    "shared_judge": False,
}
EID = "drill-001"


def trace(i=0, **changes):
    row = dict(
        app="app",
        node="llm",
        app_version="a1",
        node_version="n1",
        approved=True,
        origin="production",
        allow_inference=True,
        conversation=f"c{i}",
        group=f"g{i}",
        purpose="compare",
        category="normal",
        retrieval="presented",
        documents=[{"text": "架空の手引き", "version": "v1"}],
        request={
            "messages": [
                {"role": "system", "content": "参照　架空の手引き"},
                {"role": "user", "content": f"架空の質問 {i}"},
            ],
            "generation": {"temperature": 0, "max_tokens": 128},
        },
        output="SENSITIVE-ORIGINAL-ANSWER",
    )
    return {**row, **changes}


def dataset(domain, set_id="qa", category="normal"):
    options = {"category": category}
    if domain == "public":
        options.update(origin="public", category="public", gold="correct")
    if category == "critical":
        options.update(gold="correct")
    return build(
        [trace(i, **options) for i in range(4)],
        domain,
        set_id,
        "v1",
        options["category"],
        "review-v1",
        FUTURE,
    )


def plan_for(sets):
    items = []
    for dataset in sets:
        data = dataset["manifest"]
        item = {k: data[k] for k in ("domain", "version", "set_id", "digest")}
        item.update(
            metric="exact" if data["category"] in ("public", "critical") else "grounding",
            min_pairs=2,
            min_input=0.9,
            min_coverage=0.75,
            tolerance=1,
            target=2 if data["domain"] == "public" else None,
            max_failure=0.1,
            max_p95_ms=5000,
            required=True,
        )
        items.append(item)
    return dict(
        evaluation_id=EID,
        policy="demo-v1",
        routes=dict(ROUTES),
        runner=runner_version(),
        deadline=FUTURE,
        items=items,
        confidence=0.95,
        resamples=200,
        seed=42,
        max_requests=20,
        independent=False,
        comparable=True,
    )


def mock_model(role, messages, params):
    return {"llm-std": "old", "llm-std-stg": "correct", "sys-judge": "判定: yes"}[role]


class Scenario(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "ledger.sqlite"
        self.sets = [
            dataset("public"),
            dataset("design"),
            dataset("quality"),
            dataset("admin", "risk", "critical"),
        ]
        self.plan = plan_for(self.sets)
        self.jobs, self.results = {}, {}
        with ledger(self.path) as db:
            for data in self.sets:
                manifest = data["manifest"]
                db.register(manifest["domain"], manifest)
            db.issue("planner", self.plan)
            for data in self.sets:
                domain = data["manifest"]["domain"]
                (job,) = db.jobs(domain, EID)
                self.jobs[domain] = job
                self.results[domain] = compare(data, job, lambda: ROUTES, mock_model)

    def complete(self, db):
        for domain, result in self.results.items():
            db.receive(domain, result)
        return db.report(EID)
