"""Exercise the documented public-benchmark CLI without reading host accounts' settings."""

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from scenario import EID, FUTURE, ROUTES, plan_for, trace
from helpers import ROOT
from eval_contract import create, encode, read


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        answer = "correct" if payload["model"] == "llm-std-stg" else "old"
        self.send_response(200)
        self.end_headers()
        self.wfile.write(
            encode({"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}).encode()
        )


class Commands(unittest.TestCase):
    def test_public_benchmark_and_reader_permissions(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for file in (ROOT / "backend/evaluation").glob("*.py"):
            shutil.copy(file, root)
        shutil.copy(ROOT / "backend/evaluation/schema.sql", root)
        (root / "secrets").mkdir()
        actor = pwd.getpwuid(os.getuid()).pw_name
        roles = root / "secrets/roles.json"
        create(roles, {actor: "planner"})

        service = HTTPServer(("127.0.0.1", 0), Model)
        worker = threading.Thread(target=service.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        app = ROOT / "front/jobs/app"

        def invoke(*args, check=True):
            result = subprocess.run(
                [sys.executable, *args],
                check=check,
                capture_output=True,
                text=True,
                cwd=root,
                env={
                    "PYTHONPATH": str(app),
                    "EVAL_DB": str(root / "control.sqlite"),
                    "GEN_BASE": f"http://127.0.0.1:{service.server_port}/v1",
                    "GATEWAY_API_KEY": "test",
                },
            )
            return result.stdout if check else result.returncode

        raw = "".join(
            encode(trace(i, origin="public", category="public", gold="correct")) + "\n" for i in range(4)
        )
        (root / "input").write_text(raw)
        manifest = invoke(
            str(app / "build_evalset.py"),
            "input",
            "public.dataset",
            "--domain",
            "public",
            "--set-id",
            "qa",
            "--version",
            "v1",
            "--rule",
            "sample",
            "--category",
            "public",
            "--expires",
            FUTURE,
        )
        create(root / "public.json", json.loads(manifest))
        dataset = read(root / "public.dataset")
        create(root / "plan.json", plan_for([dataset]))
        create(root / "routes.json", ROUTES)
        self.assertEqual(invoke("admin.py", "register-public", "public.json").strip(), "active")
        invoke("admin.py", "issue", "plan.json")
        (job,) = json.loads(invoke("admin.py", "jobs", EID))
        create(root / "public.job", job)
        invoke("admin.py", "benchmark", "public.dataset", "public.job", "routes.json", "scores.json")
        self.assertEqual(invoke("admin.py", "receive-public", "scores.json").strip(), "received")
        roles.write_text(encode({actor: "reader"}))
        report = json.loads(invoke("admin.py", "report", EID))
        self.assertEqual(report["status"], "pending")
        self.assertIn("業務領域は未評価", invoke("admin.py", "html", EID))
        self.assertNotEqual(invoke("admin.py", "invalidate", EID, "test", check=False), 0)
