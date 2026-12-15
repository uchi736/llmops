import json
import unittest
from copy import deepcopy
from scenario import FUTURE, ROUTES, Scenario, trace, mock_model
from build_evalset import build, verify
from compare_models import compare
from capture_input import capture
from paired_metrics import summarize


class Freeze(unittest.TestCase):
    def test_no_feedback_no_answer_and_no_training_overlap(self):
        rows = [
            trace(0, purpose="optimize"),
            trace(1, group="g0"),
            trace(2, conversation="c1"),
            trace(3),
            trace(3),
            trace(4, approved=False),
            trace(5, origin="monitoring"),
        ]
        data = build(rows, "design", "qa", "v1", "normal", "sampling", FUTURE)
        self.assertEqual(data["manifest"]["size"], 1)
        self.assertEqual(data["manifest"]["available"], 2)
        self.assertNotIn("SENSITIVE", json.dumps(data))
        verify(data)
        data["cases"][0]["messages"][0]["content"] = "changed"
        with self.assertRaises(ValueError):
            verify(data)

    def test_tools_preserve_roles(self):
        row = trace()
        row["request"]["messages"] += [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "a", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "a", "content": "fixed"},
        ]
        self.assertEqual(capture(row)["messages"], row["request"]["messages"])
        row["request"]["messages"][-1]["tool_call_id"] = "other"
        with self.assertRaises(ValueError):
            capture(row)

    def test_reject_uncertain_context_or_credentials(self):
        for raw in [
            trace(retrieval="empty"),
            trace(allow_inference=False),
            trace(documents=[{"text": "unverified", "version": "1"}]),
            trace(gold="Bearer abc"),
        ]:
            with self.assertRaises(ValueError):
                capture(raw)

    def test_sample_with_strata(self):
        rows = [trace(i, stratum="rare" if not i else "all") for i in range(8)]
        sample = build(rows, "design", "qa", "v2", "normal", "sampling", FUTURE, limit=3)
        self.assertEqual(sum(c["weight"] for c in sample["cases"]), 8)
        self.assertEqual(len(set(c["stratum"] for c in sample["cases"])), 2)


class Compare(Scenario):
    def test_two_fresh_answers_no_label(self):
        seen = []

        def capture_calls(role, messages, params):
            if role != "sys-judge":
                seen.append((messages, params))
            else:
                self.assertNotIn("llm-std", str(messages))
            self.assertNotIn("SENSITIVE", str(messages))
            return mock_model(role, messages, params)

        result = compare(self.sets[1], self.jobs["design"], lambda: ROUTES, capture_calls)
        self.assertEqual(seen[::2], seen[1::2])
        self.assertEqual(result["pairs"], 4)

    def test_changed_judge_and_budget(self):
        live = iter([ROUTES, ROUTES, dict(ROUTES, **{"sys-judge": "a" * 64})])
        with self.assertRaisesRegex(ValueError, "deployment changed"):
            compare(self.sets[1], self.jobs["design"], lambda: next(live), mock_model)
        with self.assertRaisesRegex(ValueError, "request limit"):
            compare(self.sets[1], dict(self.jobs["design"], max_requests=1), lambda: ROUTES, mock_model)

    def test_side_failure_and_zero_pairs(self):
        def fail(role, messages, params):
            if role == "llm-std-stg":
                raise TimeoutError()
            return "bad-format"

        data = compare(self.sets[1], self.jobs["design"], lambda: ROUTES, fail)
        self.assertEqual(data["pairs"], 0)
        self.assertIsNone(data["lower"])
        self.assertEqual(data["sides"]["candidate"]["generation_failed"], 4)
        self.assertEqual(data["sides"]["base"]["judge_failed"], 4)

    def test_weighted_cluster_bootstrap(self):
        rows = [(dict(group="g", stratum="s", weight=w), a, b) for w, a, b in [(3, 0, 1), (1, 1, 0)]]
        self.assertEqual(summarize(rows, 0.95, 200, 0), dict(base=25, candidate=75, lower=50, upper=50))

    def test_review_drafts_are_never_preapproved(self):
        from capture_input import review_rows

        data = {"metadata": {"evaluation_input": trace()}}
        drafts = list(review_rows(data))
        self.assertNotIn("output", drafts[0])
        self.assertFalse(drafts[0]["approved"])
        self.assertFalse(drafts[0]["allow_inference"])
        self.assertEqual(list(review_rows(dict(data, tags=["offline-eval"]))), [])

    def test_non_rag_denominator(self):
        from decision import judge_item

        data = build(
            [trace(i, retrieval=name, documents=[]) for i, name in enumerate(["none", "empty"])],
            "design",
            "qa",
            "v1",
            "normal",
            "sampling",
            FUTURE,
        )
        job = deepcopy(self.jobs["design"])
        job["item"]["digest"] = data["manifest"]["digest"]
        result = compare(data, job, lambda: ROUTES, mock_model)
        self.assertEqual((result["not_applicable"], result["no_documents"]), (1, 1))
        self.assertEqual(
            judge_item(job["item"], (data["manifest"], "active"), result, False), ("hold", "no_cases")
        )
