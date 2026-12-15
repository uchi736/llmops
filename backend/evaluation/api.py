"""Pull-only domain interface. Approval and release are local HQ operations."""

import hmac
import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from eval_contract import encode, fields, identifier, read, require
from ledger import ledger


def dispatch(db, actor, action, data):
    if action == "jobs":
        fields(data, ("evaluation_id",))
        jobs = db.jobs(actor, data["evaluation_id"])
        require(jobs)
        db.event(actor, data["evaluation_id"], "pulled", {"count": len(jobs)})
        return jobs
    operations = {
        "register": db.register,
        "suspend": db.suspend,
        "progress": db.progress,
        "results": db.receive,
    }
    require(action in operations)
    return operations[action](actor, data) or "ok"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Paths, invalid request lines and headers may contain sensitive data.
        pass

    def do_POST(self):
        actor = "unknown"
        status = 403
        payload = {"error": "denied"}
        try:
            require(self.path.startswith("/v1/") and "Transfer-Encoding" not in self.headers)
            require(self.headers.get_content_type() == "application/json")
            length = int(self.headers["Content-Length"])
            require(0 < length <= 65536)
            body = self.rfile.read(length)
            auth = self.headers.get("Authorization", "").encode()
            actor = next(
                d
                for d, token in self.server.tokens.items()
                if hmac.compare_digest(auth, ("Bearer " + token).encode())
            )
            status = 400
            data = json.loads(body)
            with ledger(self.server.db_file) as db:
                payload = {"result": dispatch(db, actor, self.path[4:], data)}
            status = 200
        except (
            StopIteration,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
            OverflowError,
        ):
            with ledger(self.server.db_file) as db:
                db.event(actor, None, "denied", {"status": status})
        except Exception:
            status = 503
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encode(payload).encode())


class Server(ThreadingHTTPServer):
    def __init__(self, address, db_file, tokens, cert, key):
        require(tokens and len(set(tokens.values())) == len(tokens))
        for domain, token in tokens.items():
            require(identifier(domain) not in ("unknown", "public"))
            require(isinstance(token, str) and token.isascii() and token.isalnum() and len(token) >= 32)
        self.db_file, self.tokens = db_file, tokens
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_cert_chain(cert, key)
        super().__init__(address, Handler)

    def process_request_thread(self, request, client_address):
        request.settimeout(15)
        try:
            with self.context.wrap_socket(request, server_side=True) as conn:
                self.finish_request(conn, client_address)
        except (OSError, ValueError):
            pass
        finally:
            request.close()

    def handle_error(self, request, client_address):
        pass


if __name__ == "__main__":
    secrets = Path(os.getenv("EVAL_SECRETS", "/run/auth"))
    with Server(
        ("0.0.0.0", 8443),
        os.getenv("EVAL_DB", "/state/ledger.sqlite"),
        read(secrets / "tokens.json"),
        secrets / "server.crt",
        secrets / "server.key",
    ) as server:
        server.serve_forever()
