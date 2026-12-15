import os
import subprocess
import threading
from unittest.mock import patch

from scenario import Scenario, EID, ledger
from api import Server
from eval_client import post, submit


class Exchange(Scenario):
    def setUp(self):
        super().setUp()
        key, cert, token = (self.root / s for s in ("key", "cert", "token"))
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
        )
        token.write_text("d" * 64)
        self.token = token
        server = Server(
            ("127.0.0.1", 0), self.path, {"design": "d" * 64, "quality": "q" * 64}, cert, key
        )
        thread = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = patch.dict(
            os.environ,
            {
                "EVAL_HQ": f"https://127.0.0.1:{server.server_port}",
                "EVAL_TOKEN_FILE": str(token),
                "EVAL_CA": str(cert),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def test_authenticated_pull_and_no_raw_data(self):
        self.assertEqual(post("jobs", {"evaluation_id": EID}), [self.jobs["design"]])
        marker = "CONFIDENTIAL-QUESTION"
        for action, data in [
            ("jobs", dict(evaluation_id=EID, domain="quality")),
            ("results", self.results["quality"]),
            ("results", dict(self.results["design"], reason=marker)),
            ("approve", {"evaluation_id": EID}),
            ("register", dict(self.sets[1]["manifest"], question=marker)),
        ]:
            with self.assertRaisesRegex(ValueError, "400"):
                post(action, data)
        self.token.write_text("n" * 64)
        with self.assertRaisesRegex(ValueError, "403"):
            post("jobs", {"evaluation_id": EID})
        self.assertNotIn(marker.encode(), self.path.read_bytes())
        with ledger(self.path) as db:
            self.assertEqual(db.report(EID)["status"], "hold")

    def test_recover_and_resend(self):
        def network_failure(action, data):
            post(action, data)
            raise OSError("response lost")

        folder = self.root / "queue"
        data = self.results["design"]
        with self.assertRaises(OSError):
            submit(data, folder, network_failure)
        self.assertEqual(len(list(folder.iterdir())), 1)
        self.assertEqual(submit(data, folder), "duplicate")
        self.assertFalse(list(folder.iterdir()))
        self.assertEqual(
            post(
                "progress",
                dict(
                    evaluation_id=EID,
                    domain="design",
                    state="completed",
                    processed=4,
                    retries=1,
                    reason="ok",
                ),
            ),
            "ok",
        )
        self.assertEqual(
            post("suspend", dict(domain="design", version="v1", set_id="qa", status="stopped")),
            "stopped",
        )
        with self.assertRaises(ValueError):
            post("jobs", {"evaluation_id": EID})

    def test_invalidated_progress_blocks_result(self):
        post(
            "progress",
            dict(
                evaluation_id=EID,
                domain="design",
                state="cancelled",
                processed=1,
                retries=0,
                reason="invalidated",
            ),
        )
        with self.assertRaisesRegex(ValueError, "400"):
            post("results", self.results["design"])
        with ledger(self.path) as db:
            self.assertIn("invalidated", db.report(EID)["blocks"])
