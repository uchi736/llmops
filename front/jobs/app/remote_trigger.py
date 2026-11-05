#!/usr/bin/env python3
"""Langfuse の画面から Dify オフライン評価を起動する受け口。

Langfuse のデータセット画面で「リモート実験」を実行すると、登録した URL へ次の本文が POST される
(Langfuse 3.225.9 の triggerRemoteExperiment の実装による):
    {"projectId": ..., "datasetId": ..., "datasetName": ..., "payload": <画面で入力した JSON>}
ここではそれを受けて dify_experiment.py を別プロセスで起動し、すぐ応答する
(Langfuse の応答待ちは 20 秒。40 問の実行は 15 分ほどかかるため待たせない)。

payload で指定できる項目(すべて省略可):
    {"app": "rag-app", "limit": 3, "run_name": "...", "description": "..."}
  app は Dify アプリ名。DIFY_API_KEY で始まる環境変数のキーを Dify に問い合わせて名前で引く。
  省略時は DIFY_API_KEY のアプリ。

守ること:
  - 同時に走らせるのは 1 本だけ(gemma は並列の要求でハングすることがある)。実行中は 409 を返す。
  - 回答モデルが止まっている時は起動しない(503)。全問失敗の実験を作らないため。
  - Langfuse は通知先のポートを 80 か 443 に限るので 80 番で待つ。公開はコンテナ網の中だけ。
conductor.py が常駐スレッドとして起動する。状態は /out/remote_runs/state.json、ログは同じ場所。
"""
import datetime
import json
import os
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.getenv("REMOTE_TRIGGER_PORT", "80"))
DIFY_BASE = os.getenv("DIFY_BASE", "http://api:5001/v1")
GEN_HEALTH = os.getenv("REMOTE_TRIGGER_GEN_HEALTH", "http://gemma4:8000/v1/models")
RUN_DIR = os.path.join(os.getenv("OUT_DIR", "/out"), "remote_runs")
STATE = os.path.join(RUN_DIR, "state.json")

_lock = threading.Lock()
_current = {"proc": None, "rec": None}
_log = print


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _history():
    try:
        return json.load(open(STATE))
    except Exception:
        return []


def _save(rec):
    os.makedirs(RUN_DIR, exist_ok=True)
    hist = [h for h in _history() if h.get("run_name") != rec["run_name"]] + [rec]
    with open(STATE, "w") as f:
        json.dump(hist[-50:], f, ensure_ascii=False, indent=1)


def dify_apps():
    """{Dify アプリ名: API キー}。キーは DIFY_API_KEY で始まる環境変数から拾う(既定の DIFY_API_KEY を先頭に)。"""
    apps = {}
    names = sorted((k for k in os.environ if k.startswith("DIFY_API_KEY")), key=lambda k: (k != "DIFY_API_KEY", k))
    for env_name in names:
        key = os.environ[env_name]
        try:
            req = urllib.request.Request(f"{DIFY_BASE}/info", headers={"Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                apps.setdefault(json.load(r)["name"], key)
        except Exception as e:
            _log(f"[remote] {env_name} のアプリ名を取得できない: {type(e).__name__}")
    return apps


def _generator_up():
    try:
        with urllib.request.urlopen(GEN_HEALTH, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def _watch(proc, rec, logf):
    rc = proc.wait()
    logf.close()
    rec.update(finished=_now(), rc=rc, state="done" if rc == 0 else "failed")
    try:
        lines = open(rec["log"], encoding="utf-8", errors="replace").read().splitlines()
        rec["result_url"] = next((l.split("結果: ", 1)[1] for l in lines if "結果: " in l), None)
        rec["tail"] = lines[-1][:200] if lines else ""
    except Exception:
        pass
    _save(rec)
    _log(f"[remote] 終了 run={rec['run_name']} rc={rc} {rec.get('tail', '')}")


def start_run(body):
    """(HTTP ステータス, 応答 dict) を返す。"""
    dataset = body.get("datasetName")
    if not dataset:
        return 400, {"error": "datasetName が無い"}
    payload = body.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload) if payload.strip() else {}
        except ValueError:
            return 400, {"error": "payload が JSON として読めない"}
    if not isinstance(payload, dict):
        return 400, {"error": "payload は JSON のオブジェクトで指定する"}
    try:
        limit = int(payload.get("limit") or 0)
    except (TypeError, ValueError):
        return 400, {"error": "limit は整数で指定する"}

    with _lock:
        cur = _current["proc"]
        if cur is not None and cur.poll() is None:
            return 409, {"error": "実行中の実験がある。終わってから再実行する", "running": _current["rec"]["run_name"]}
        if not _generator_up():
            return 503, {"error": "回答モデルが応答しない(学習中などで停止中)。起動を見送った"}
        apps = dify_apps()
        if not apps:
            return 503, {"error": "Dify に到達できない、または API キーが無い"}
        app = payload.get("app") or next(iter(apps))
        if app not in apps:
            return 400, {"error": f"Dify アプリ {app!r} の API キーが無い", "available": sorted(apps)}
        run_name = str(payload.get("run_name") or f"{app}-{datetime.datetime.now():%Y%m%d-%H%M%S}")
        cmd = [sys.executable, "/app/dify_experiment.py", "--dataset", dataset, "--run-name", run_name,
               "--description", str(payload.get("description") or "Langfuse の画面から起動")]
        if limit > 0:
            cmd += ["--limit", str(limit)]
        os.makedirs(RUN_DIR, exist_ok=True)
        log_path = os.path.join(RUN_DIR, "".join(c if c.isalnum() or c in "-_." else "_" for c in run_name) + ".log")
        logf = open(log_path, "w", encoding="utf-8")
        proc = subprocess.Popen(cmd, env=dict(os.environ, DIFY_API_KEY=apps[app]), stdout=logf, stderr=subprocess.STDOUT)
        rec = {"run_name": run_name, "dataset": dataset, "app": app, "limit": limit or None,
               "started": _now(), "state": "running", "log": log_path}
        _current.update(proc=proc, rec=rec)
        _save(rec)
        threading.Thread(target=_watch, args=(proc, rec, logf), daemon=True).start()
    _log(f"[remote] 起動 run={run_name} dataset={dataset} app={app} limit={limit or '全問'}")
    return 200, {"started": True, "run_name": run_name, "dataset": dataset, "app": app}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            cur = _current["proc"]
            running = _current["rec"]["run_name"] if cur is not None and cur.poll() is None else None
            return self._send(200, {"ok": True, "running": running})
        if self.path == "/remote-experiment":
            return self._send(200, {"runs": _history()[-10:]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/remote-experiment":
            return self._send(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self._send(400, {"error": "本文が JSON として読めない"})
        try:
            code, obj = start_run(body if isinstance(body, dict) else {})
        except Exception as e:
            _log(f"[remote] 起動失敗: {type(e).__name__}: {e}")
            code, obj = 500, {"error": f"{type(e).__name__}: {e}"}
        if code != 200:
            _log(f"[remote] 見送り {code}: {obj.get('error')}")
        self._send(code, obj)

    def log_message(self, *args):   # アクセスログは出さない(起動と終了だけ記録する)
        pass


def serve(log=print):
    """conductor から呼ぶ。待ち受けスレッドを起動して返る。"""
    global _log
    _log = log
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"[remote] 待ち受け開始 :{PORT} /remote-experiment(Langfuse の画面からの起動用)")
    return srv


if __name__ == "__main__":
    serve()
    threading.Event().wait()
