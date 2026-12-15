import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import helpers  # noqa: F401  (register application paths)
import langfuse_scorer as scorer
import trace_state
import regression_check
import tracking


class Scoring(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.traces = {}
        self.posts = []
        self.state = self.root / "scorer.db"
        for mock in [
            patch.dict(os.environ, {"SCORER_WRITEBACK": "1", "OUT_DIR": tmp.name}, clear=True),
            patch.multiple(
                scorer, STATE=self.state, LF_PK="test", LF_SK="test", _get=self.get, _post=self.post
            ),
        ]:
            mock.start()
            self.addCleanup(mock.stop)

    def get(self, path, params=None):
        if not params:
            return self.traces[path.rsplit("/", 1)[1]]
        n, size = params["page"], params["limit"]
        return {
            "data": [{"id": i} for i in list(self.traces)[(n - 1) * size : n * size]],
            "meta": {"totalPages": (len(self.traces) + size - 1) // size},
        }

    def post(self, path, payload):
        self.posts.append(payload)

    def add(self, key, **meta):
        self.traces[key] = {"input": "A", "output": "B", "metadata": meta}

    def run_pass(self, verdict="判定: yes"):
        def judge(*args, **kwargs):
            obj = {"choices": [{"message": {"content": verdict}}]}
            return io.BytesIO(json.dumps(obj).encode())

        with patch("urllib.request.urlopen", side_effect=judge):
            scorer.run_once(log=lambda _: None)

    def test_pagination_and_late_arrival(self):
        for n in range(21):
            self.add(str(n), presented_documents=["B"])
        self.add("late", retrieval_required=True)
        self.run_pass()
        self.assertEqual(len(self.posts), 21)
        self.add("late", presented_documents=["B"])
        self.run_pass("判定：no")
        self.run_pass()
        self.assertEqual(len(self.posts), 22)
        self.assertEqual(self.posts[-1]["value"], 0)
        self.assertEqual(len({r["id"] for r in self.posts}), 22)

    def test_reconcile_uncertain_post(self):
        self.add("a", presented_documents=["B"])

        def timeout(path, body):
            self.traces["a"]["scores"] = [body]
            raise TimeoutError

        with patch.object(scorer, "_post", timeout):
            self.run_pass()
        self.run_pass()
        self.assertEqual(self.posts, [])
        with trace_state.inbox(self.state) as db:
            self.assertEqual(db.execute("SELECT status FROM scores").fetchone()[0], "scored")

    def test_ineligible_and_malformed(self):
        self.add("missing", retrieval_required=True)
        self.add("no", retrieval_required=False)
        self.add("unknown")
        self.add("empty", presented_documents=[])
        self.add("off", origin="experiment", presented_documents=["B"])
        self.add("bad", presented_documents=["B"])
        self.run_pass("判定: yes\n不明")
        self.assertFalse(self.posts)
        with trace_state.inbox(self.state) as db:
            p, v = db.execute("SELECT project,version FROM scores LIMIT 1").fetchone()
            result = trace_state.summary(db, p, v)
        self.assertEqual(
            set(result["counts"]),
            {"missing", "unknown", "not_applicable", "no_documents", "judge_failed"},
        )
        self.assertEqual((result["input_rate"], result["valid_rate"]), (0.5, 0))
        self.run_pass()
        self.assertEqual(len(self.posts), 1)

    def test_shadow(self):
        os.environ["SCORER_WRITEBACK"] = "0"
        self.add("x", presented_documents=["B"])
        self.run_pass()
        self.assertFalse(self.posts)

    def test_tracking_scope(self):
        os.environ["MLFLOW_URI"] = "http://mlflow:5000"
        one = tracking.new_artifact("compiled.json")
        self.assertNotEqual(one, tracking.new_artifact("compiled.json"))
        os.environ["APP_ID"] = "other"
        self.assertNotIn(str(tracking.workspace()), one)
        os.environ["NODE_ID"] = "../bad"
        with self.assertRaises(ValueError):
            tracking.workspace()

    def test_missing_pairs(self):
        f = self.root / "rows"
        f.write_text('{"qid":1,"label":1}\n{"qid":2,"answer":"Error: timeout"}\n')
        result = regression_check.judge({1: 1, 2: 1}, regression_check.load(f))
        self.assertEqual(
            (result["n"], result["total"], result["cand_failures"]["generation_failed"]), (1, 2, 1)
        )
        self.assertIsNone(result["regression"])
        self.assertIsNone(regression_check.judge({}, {})["mean_base"])

    def test_old_score_and_retry_queue(self):
        os.environ["SCORER_BATCH"] = "1"
        self.add("late", retrieval_required=True)
        self.add("legacy", presented_documents=["OK"])
        self.traces["legacy"]["scores"] = [{"name": "grounding", "id": "older"}]
        self.add("new", presented_documents=["OK"])
        self.run_pass()
        self.add("late", presented_documents=["OK"])
        for _ in range(4):
            self.run_pass()
        self.assertEqual([entry["traceId"] for entry in self.posts], ["new", "late"])
