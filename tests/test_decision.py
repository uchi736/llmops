from scenario import EID, Scenario, ledger, dataset
from decision import judge_item
from eval_contract import digest
from approval import authorize
from report import render


class Decisions(Scenario):
    def test_section_seven(self):
        self.results["public"].update(base=80, candidate=84, lower=2.5, upper=5.5)
        self.results["design"].update(base=90, candidate=91, lower=-0.4, upper=2.4)
        self.results["quality"].update(base=88, candidate=88, lower=-1.8, upper=1.8)
        del self.results["admin"]
        with ledger(self.path) as db:
            report = self.complete(db)
            self.assertEqual([i["status"] for i in report["rows"]], ["pass", "pass", "hold", "hold"])
            self.assertEqual(report["status"], "hold")
            with self.assertRaises(ValueError):
                authorize(db, EID, "reviewer", "ref-1", True)
            page = render(report, db.events(EID))
            self.assertIn("未提出", page)
            self.assertNotIn("架空", page)

    def test_regression_outweighs_public(self):
        self.results["design"].update(base=100, candidate=95, lower=-7, upper=-3)
        with ledger(self.path) as db:
            self.assertEqual(self.complete(db)["status"], "fail")

    def test_critical_and_operational_veto(self):
        self.results["admin"].update(critical=1)
        with ledger(self.path) as db:
            self.assertEqual(self.complete(db)["status"], "fail")
        result = self.results["design"]
        result["sides"]["candidate"]["unanswered"] = 1
        result.update(pairs=3)
        self.assertEqual(
            judge_item(self.plan["items"][1], (self.sets[1]["manifest"], "active"), result, False),
            ("fail", "operations"),
        )

    def test_exact_boundary_and_keep(self):
        self.results["public"].update(base=80, candidate=81, lower=0, upper=1.999999)
        self.results["design"].update(lower=-1)
        with ledger(self.path) as db:
            report = self.complete(db)
            self.assertEqual(report["rows"][1]["status"], "pass")
            self.assertEqual(report["status"], "keep")

    def test_duplicate_then_conflict_is_sticky(self):
        with ledger(self.path) as db:
            self.assertEqual(self.complete(db)["status"], "pending")
            result = self.results["design"]
            self.assertEqual(db.receive("design", result), "duplicate")
            self.assertEqual(db.receive("design", dict(result, base=80)), "conflict")
            self.assertEqual(db.receive("design", result), "conflict")
            self.assertEqual(db.report(EID)["status"], "hold")

    def test_version_and_plan_drift(self):
        self.results["design"].update(digest=digest("other"))
        with ledger(self.path) as db:
            self.assertEqual(self.complete(db)["status"], "hold")
            self.assertEqual(
                db.receive("quality", dict(self.results["quality"], runner="a" * 64)), "invalidated"
            )
            self.assertIn("invalidated", db.report(EID)["blocks"])

    def test_no_removing_required_domain(self):
        with ledger(self.path) as db:
            with self.assertRaises(ValueError):
                db.issue("planner", dict(self.plan, evaluation_id="new", items=self.plan["items"][:-1]))
            another = dataset("design", "other")["manifest"]
            db.register("design", another)
            self.assertEqual(db.manifest(("design", "other", "v1"))[0], another)
            with self.assertRaises(ValueError):
                db.register("design", dict(another, rule="new"))

    def test_public_only_during_initial_setup(self):
        with ledger(self.root / "initial.db") as db:
            db.register("public", self.sets[0]["manifest"])
            plan = dict(self.plan, items=self.plan["items"][:1])
            db.issue("planner", plan)
            (job,) = db.jobs("public", EID)
            db.receive(
                "public",
                dict(self.results["public"], plan_hash=digest(plan), assignment_hash=digest(job)),
            )
            report = db.report(EID)
            self.assertEqual(report["status"], "pending")
            self.assertIn("業務領域は未評価", render(report, db.events(EID)))
