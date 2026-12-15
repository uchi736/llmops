from scenario import Scenario, ROUTES, EID, ledger
from approval import authorize
from release_check import check_release
from preflight import inspect_routes

BACKUP = {"backup_id": "restore-v1", "recovery_ready": True}
PROBES = dict(response=True, failure_rate=True, latency=True, domains=True)


class Release(Scenario):
    def test_no_automatic_change_and_recovery(self):
        with ledger(self.path) as db:
            report = self.complete(db)

            def prepare():
                check_release(db, EID, "prepare", "operator", "ticket-12", ROUTES, BACKUP)

            with self.assertRaises(ValueError):
                prepare()
            with self.assertRaises(ValueError):
                authorize(db, EID, "planner", "ticket-1", True)
            authorize(db, EID, "approver", "ticket-1", True)
            self.assertEqual(db.report(EID), report)
            prepare()
            switched = {**ROUTES, "llm-std": ROUTES["llm-std-stg"]}
            self.assertEqual(
                check_release(
                    db, EID, "switched", "operator", "incident-1", switched, dict(PROBES, latency=False)
                ),
                "restore_required",
            )
            db.suspend("design", dict(domain="design", set_id="qa", version="v1", status="retired"))
            self.assertEqual(
                check_release(db, EID, "restored", "operator", "incident-1", ROUTES, PROBES), "ok"
            )
            with self.assertRaises(ValueError):
                prepare()
            self.assertEqual(
                [e["kind"] for e in db.events(EID)[-4:]],
                ["approved", "prepared", "switched", "restored"],
            )

    def test_suspend_or_model_drift_after_approval(self):
        with ledger(self.path) as db:
            self.complete(db)
            authorize(db, EID, "approver", "ticket-1", True)
            with self.assertRaises(ValueError):
                check_release(
                    db, EID, "prepare", "operator", "ref", {**ROUTES, "llm-std-stg": "d" * 64}, BACKUP
                )
            db.suspend("quality", dict(domain="quality", set_id="qa", version="v1", status="stopped"))
            with self.assertRaises(ValueError):
                check_release(db, EID, "prepare", "operator", "ref", ROUTES, BACKUP)

    def test_preflight_and_shared_judge(self):
        inventory, env = {}, {}
        for role, prefix, model in zip(
            ("llm-std", "llm-std-stg", "sys-judge"), ("CHAT", "STG", "JUDGE"), ("a", "b", "a")
        ):
            url = "http://" + model + "/v1"
            inventory[role] = dict(
                url=url,
                model=model,
                revision=model * 40,
                quantization="q",
                image="sha256:" + "a" * 64,
                template="t",
                options="none",
            )
            env["SERVE_" + prefix + "_MODEL"] = model
            env["SERVE_" + prefix + "_URL"] = url

        def probe(url):
            return {url.split("/")[2]}

        with self.assertRaises(ValueError):
            inspect_routes(inventory, {}, probe)
        before = inspect_routes(inventory, env, probe)
        self.assertTrue(before["shared_judge"])

        def unavailable_candidate(url):
            if url == env["SERVE_STG_URL"]:
                raise TimeoutError
            return probe(url)

        recovery = inspect_routes(inventory, env, unavailable_candidate, recovery=True)
        self.assertEqual(recovery, {k: before[k] for k in ("llm-std", "sys-judge")})
        clone = dict(inventory["llm-std"], url=env["SERVE_STG_URL"])
        with self.assertRaisesRegex(ValueError, "identical deployments"):
            inspect_routes(
                {**inventory, "llm-std-stg": clone}, dict(env, SERVE_STG_MODEL="a"), lambda url: {"a"}
            )
        inventory["llm-std-stg"] = inventory["llm-std"]
        env.update(SERVE_STG_MODEL="a", SERVE_STG_URL="http://a/v1")
        with self.assertRaises(ValueError):
            inspect_routes(inventory, env, probe)
