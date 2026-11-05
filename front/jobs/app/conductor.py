#!/usr/bin/env python3
"""Conductor — フライホイールを自動で回す指揮者(v1: スケジュール駆動)。

1周 = p0_flywheel.py --optimizer <task> を AUTO_REGISTER=1 で実行
      (baseline → champion再採点 → 最適化 → challenger登録 → 昇格ゲート)

トリガー設定(環境変数):
  SCHEDULE_AT    "02:00"  毎日この時刻に1周(TZはcompose指定)
  INTERVAL_HOURS >0 なら「N時間おき」(SCHEDULE_ATより優先)
  RUN_ON_START   "1" なら起動直後に1周
  TASKS          カンマ区切りoptimizer列(例 "gepa" / "bootstrap,gepa")
手動: docker compose run --rm --entrypoint python trigger /app/conductor.py once
状態: /out/conductor_state.json に履歴(最新200件)。
"""
import datetime
import json
import os
import subprocess
import sys
import time

TASKS = [t.strip() for t in os.getenv("TASKS", "gepa").split(",") if t.strip()]
SCHEDULE_AT = os.getenv("SCHEDULE_AT", "02:00")
INTERVAL_H = float(os.getenv("INTERVAL_HOURS", "0"))
RUN_ON_START = os.getenv("RUN_ON_START", "0") == "1"
STATE = os.path.join(os.getenv("OUT_DIR", "/out"), "conductor_state.json")


def log(m):
    print(f"[conductor {datetime.datetime.now():%m-%d %H:%M:%S}] {m}", flush=True)


def save_state(rec):
    hist = []
    if os.path.exists(STATE):
        try:
            hist = json.load(open(STATE))
        except Exception:
            hist = []
    hist.append(rec)
    with open(STATE, "w") as f:
        json.dump(hist[-200:], f, ensure_ascii=False, indent=1)


def run_cycle(reason):
    # 実行中flywheel(手動run等)との衝突回避
    lockf = os.path.join(os.getenv("OUT_DIR", "/out"), "flywheel.lock")
    if os.path.exists(lockf) and time.time() - os.path.getmtime(lockf) < 3 * 3600:
        log(f"skip: flywheel.lock 検知({reason})— 実行中ジョブありのため今回は見送り")
        save_state({"ts": datetime.datetime.now().isoformat(timespec="seconds"),
                    "optimizer": None, "rc": None, "sec": 0,
                    "reason": reason, "tail": "skipped: lock held"})
        return
    for t in TASKS:
        log(f"cycle start: optimizer={t} ({reason})")
        env = dict(os.environ, AUTO_REGISTER="1")
        t0 = time.time()
        p = subprocess.run([sys.executable, "/app/p0_flywheel.py", "--optimizer", t],
                           env=env, capture_output=True, text=True)
        dur = round(time.time() - t0)
        tail = "\n".join((p.stdout or "").splitlines()[-15:])
        log(f"cycle end: optimizer={t} rc={p.returncode} {dur}s\n--- tail ---\n{tail}")
        if p.returncode != 0:
            log("stderr tail:\n" + "\n".join((p.stderr or "").splitlines()[-10:]))
        save_state({"ts": datetime.datetime.now().isoformat(timespec="seconds"),
                    "optimizer": t, "rc": p.returncode, "sec": dur,
                    "reason": reason, "tail": tail[-800:]})


# 依存サービスの死活確認(status.json 用。STATUS_ENABLED=1 の時だけ使う)。
# 停止に気づかないまま評価が止まるのを防ぐ。確認先はコンテナ名の例で、使う時は実際の網の名前に合わせて書き換える。
HEALTH_TARGETS = {
    "gemma4 (LLM/judge)": "http://gemma4:8000/v1/models",
    "embed-bge": "http://vllm-embed-bge:8000/v1/models",
    "embed-ruri": "http://vllm-embed-ruri:8000/v1/models",
    "reranker": "http://vllm-reranker:8000/v1/models",
    "MLflow": "http://mlflow-server:5000/health",
    "Langfuse": "http://langfuse-web:3000/api/public/health",
    "LiteLLM": "http://llmops-litellm:4000/health/readiness",   # liveliness は鍵のDBを見ない固定応答。readiness は db:connected まで確かめる
    "Dify": "http://api:5001/health",   # 利用者の入口。dify_default 網に参加して見る
}

# 死活の「期待状態」。GPU系は GPU の台帳(GPU_LEDGER、services.yaml)の resident から決める。
# resident=常駐(down は異常) / on-demand=随時起動(down は想定内)。台帳に無い非GPU部品は常駐扱い。
SERVICE_LEDGER_KEY = {
    "gemma4 (LLM/judge)": "gemma4", "embed-bge": "vllm-embed-bge", "embed-ruri": "vllm-embed-ruri",
    "reranker": "vllm-reranker",
}
LEDGER_PATH = os.getenv("GPU_LEDGER", "/gpu/services.yaml")


def service_modes():
    try:
        import yaml
        svc = yaml.safe_load(open(LEDGER_PATH)).get("services", {})
    except Exception:
        svc = {}
    modes = {}
    for name in HEALTH_TARGETS:
        key = SERVICE_LEDGER_KEY.get(name)
        if key is None:
            modes[name] = "resident"
        else:
            modes[name] = "resident" if svc.get(key, {}).get("resident") else "on-demand"
    return modes


def _gemma_generates():
    """gemma のハング(SM95%で空回り、/v1/models は応答する)を拾うため、1トークン生成が20秒以内に返るかを見る。"""
    import urllib.request
    body = json.dumps({"model": os.getenv("JUDGE_MODEL", "google/gemma-4-26B-A4B-it"),
                       "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1}).encode()
    req = urllib.request.Request("http://gemma4:8000/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except Exception:
        return False


def check_services():
    import urllib.request
    out = {}
    for name, url in HEALTH_TARGETS.items():
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                ok = r.status < 500
                if ok and url.endswith("/health/readiness"):
                    ok = json.load(r).get("db") == "connected"   # 鍵のDBが落ちると認証が全部失敗するので異常扱い
                out[name] = "up" if ok else "down"
        except Exception:
            out[name] = "down"
    if out.get("gemma4 (LLM/judge)") == "up" and not _gemma_generates():
        out["gemma4 (LLM/judge)"] = "hung"   # 応答はするが生成しない = docker restart gemma4 が必要
    return out


# ツールの台帳(TOOLS_LEDGER、tools.json)にあるツールの稼働確認。結果は status.json の tools_detail に書く。
# services(上の HEALTH_TARGETS)は毎日の死活確認の対象で、こちらはツールの入口の状態ラベル用。名前が services にあるものは確かめない。
# check の "host:ポート/パス" はホストの公開ポート(コンテナからは host.docker.internal、compose の extra_hosts で解決)。
TOOLS_PATH = os.getenv("TOOLS_LEDGER", "/app/tools.json")
TOOLS_HOST = os.getenv("TOOLS_HOST", "host.docker.internal")
# status.json(ダッシュボード用: 死活・ツールの稼働・champion の系譜)は、上の 2 つの台帳を前提にする機能。
# 台帳(tools.json / services.yaml)がどちらも無い環境では既定で止め、受け口と grounding 採点だけを動かす。
# STATUS_ENABLED=1 / 0 で明示的に切り替えられる。
STATUS_ENABLED = os.getenv(
    "STATUS_ENABLED", "1" if (os.path.exists(TOOLS_PATH) or os.path.exists(LEDGER_PATH)) else "0") == "1"


def check_tools():
    import urllib.request
    try:
        tools = json.load(open(TOOLS_PATH, encoding="utf-8")).get("tools", [])
    except Exception:
        return {}
    try:
        import yaml
        ledger = yaml.safe_load(open(LEDGER_PATH)).get("services", {})
    except Exception:
        ledger = {}
    out = {}
    for t in tools:
        name, url = t.get("service"), t.get("check")
        if not name or not url or name in HEALTH_TARGETS or name in out:
            continue
        if url.startswith("host:"):
            url = f"http://{TOOLS_HOST}:{url[5:]}"
        try:
            with urllib.request.urlopen(url, timeout=4) as r:
                state = "up" if r.status < 500 else "down"
        except Exception:
            state = "down"
        g = t.get("gpu_service")
        mode = "resident" if not g or ledger.get(g, {}).get("resident") else "on-demand"
        out[name] = {"state": state, "mode": mode, "anomaly": state != "up" and mode == "resident"}
    return out


SCORER = {"last_run": None, "last_scored": None, "last_error": None}


def run_scorer():
    if os.getenv("SCORER_ENABLED") != "1":
        return
    try:
        import langfuse_scorer
        n = langfuse_scorer.run_once(log=log)
        SCORER.update(last_run=datetime.datetime.now().isoformat(timespec="seconds"), last_scored=n, last_error=None)
    except Exception as e:
        SCORER.update(last_run=datetime.datetime.now().isoformat(timespec="seconds"), last_error=str(e)[:200])
        log(f"scorer失敗(続行): {e}")


def write_status(next_fire_ts=None):
    """ダッシュボード用のlive状態(champion系譜+直近サイクル)を /out/status.json に書く。"""
    if not STATUS_ENABLED:
        return
    try:
        import registry as reg
        c = reg.get_client()
        versions, champ = [], None
        try:
            rm = c.get_registered_model(reg.MODEL_NAME)
            aliases = {v: k for k, v in (rm.aliases or {}).items()}
            for mv in sorted(c.search_model_versions(f"name='{reg.MODEL_NAME}'"), key=lambda m: int(m.version)):
                rec = {"version": int(mv.version), "alias": aliases.get(mv.version),
                       "judge_rate": mv.tags.get("judge_rate"), "gen_model": mv.tags.get("gen_model"),
                       "prompt": mv.tags.get("prompt"), "judge_model": mv.tags.get("judge_model"),
                       "dataset": mv.tags.get("dataset"), "golden_rate": mv.tags.get("golden_rate"),
                       "note": mv.description or ""}
                versions.append(rec)
                if rec["alias"] == "champion":
                    champ = rec
        except Exception:
            pass
        hist = []
        if os.path.exists(STATE):
            try:
                hist = json.load(open(STATE))[-5:]
            except Exception:
                pass
        services, modes = check_services(), service_modes()
        with open(os.path.join(os.getenv("OUT_DIR", "/out"), "status.json"), "w") as f:
            json.dump({"updated": datetime.datetime.now().isoformat(timespec="seconds"),
                       "next_fire": next_fire_ts, "champion": champ,
                       "versions": versions, "recent_cycles": hist,
                       "scorer": dict(SCORER, enabled=os.getenv("SCORER_ENABLED") == "1"),
                       "services": services,
                       "services_detail": {k: {"state": v, "mode": modes[k],
                                               "anomaly": v != "up" and (modes[k] == "resident" or v == "hung")}
                                           for k, v in services.items()},
                       "tools_detail": check_tools()},
                      f, ensure_ascii=False, indent=1)
    except Exception as e:
        log(f"status書き込み失敗(続行): {e}")


def next_fire():
    now = datetime.datetime.now()
    if INTERVAL_H > 0:
        return now + datetime.timedelta(hours=INTERVAL_H)
    hh, mm = map(int, SCHEDULE_AT.split(":"))
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= now:
        nxt += datetime.timedelta(days=1)
    return nxt


def main():
    log(f"起動 TASKS={TASKS} SCHEDULE_AT={SCHEDULE_AT} "
        f"INTERVAL_HOURS={INTERVAL_H} RUN_ON_START={RUN_ON_START} STATUS={'on' if STATUS_ENABLED else 'off'}")
    if len(sys.argv) > 1 and sys.argv[1] == "once":
        run_cycle("manual-once")
        return
    if os.getenv("REMOTE_TRIGGER_ENABLED") == "1":   # Langfuse の画面から Dify オフライン評価を起動する受け口
        try:
            import remote_trigger
            remote_trigger.serve(log=log)
        except Exception as e:
            log(f"remote_trigger 起動失敗(続行): {e}")
    if RUN_ON_START:
        run_cycle("on-start")
    if SCHEDULE_AT.lower() in ("off", "none", ""):
        log("スケジュール発火なし(手動運転モード)。status更新のみ続行")
        while True:
            run_scorer()
            write_status("off(手動運転)")
            time.sleep(300)
    while True:
        nf = next_fire()
        log(f"next fire: {nf:%Y-%m-%d %H:%M}")
        while True:
            run_scorer()                             # 定時運転中も根拠チェックを止めない
            write_status(f"{nf:%Y-%m-%d %H:%M}")   # 5分毎にlive状態を更新
            dt = (nf - datetime.datetime.now()).total_seconds()
            if dt <= 0:
                break
            time.sleep(min(dt, 300))
        run_cycle("schedule")
        write_status(f"{next_fire():%Y-%m-%d %H:%M}")


if __name__ == "__main__":
    main()
