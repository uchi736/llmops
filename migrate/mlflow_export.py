#!/usr/bin/env python3
"""MLflow のモデル登録簿(Model Registry)を REST API で書き出す(読み取りのみ)。

書き出す物:
  - 登録済みモデル: 名前・説明・タグ・別名(alias。@champion / @challenger 等)
  - 各版: 版番号・説明・タグ・source・状態・stage
      このパッケージの台帳(backend/ledger)では、版 = 「モデル × プロンプト × 検索設定」の束で、束の中身は版のタグ
      (gen_model / prompt / retrieval / judge_rate / dataset / note 等)に入っている。
  - 各版の元の run: params・metrics(全履歴)・tags・実験名、成果物(artifact。束の bundle.json 等)
  - 版のタグが参照している別の run(例: prompt=runs:/<id>/compiled_program.json、source_run=<id>)も一緒に書き出す
  - MLflow 3 の LoggedModel(source が models:/m-... の版): 名前・params・tags・成果物

書き出さない物: 版から参照されていない run(実験の履歴)、トレース、評価データセット、プロンプト登録簿。

使い方:
  python3 migrate/mlflow_export.py --src-env migrate/source-mlflow.env --out migrate/export/mlflow [--models <モデル名>,<モデル名>]
env の変数: MLFLOW_TRACKING_URI(例 http://127.0.0.1:5000)
            認証つきの MLflow なら MLFLOW_TRACKING_USERNAME / MLFLOW_TRACKING_PASSWORD か MLFLOW_TRACKING_TOKEN
"""
from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import (Http, HttpError, basic_auth_header, die, load_env_file, log, now_iso,  # noqa: E402
                     write_json)

RUN_ID_RE = re.compile(r"\b([0-9a-f]{32})\b")


def make_http(env: dict[str, str], uri: str | None) -> Http:
    uri = uri or env.get("MLFLOW_TRACKING_URI") or env.get("MLFLOW_URI")
    if not uri:
        die("MLFLOW_TRACKING_URI が無い(--tracking-uri でも可)")
    headers = {"Accept": "application/json"}
    if env.get("MLFLOW_TRACKING_TOKEN"):
        headers["Authorization"] = "Bearer " + env["MLFLOW_TRACKING_TOKEN"]
    elif env.get("MLFLOW_TRACKING_USERNAME"):
        headers["Authorization"] = basic_auth_header(env["MLFLOW_TRACKING_USERNAME"],
                                                     env.get("MLFLOW_TRACKING_PASSWORD", ""))
    return Http(uri, headers=headers, timeout=120)


def list_all(http: Http, path: str, key: str, **params) -> list:
    out, token = [], None
    while True:
        r = http.get(path, page_token=token, **params) if token else http.get(path, **params)
        out += r.get(key, []) if isinstance(r, dict) else []
        token = r.get("next_page_token") if isinstance(r, dict) else None
        if not token:
            return out


def tags_dict(tags) -> dict[str, str]:
    if isinstance(tags, dict):
        return dict(tags)
    return {t["key"]: t.get("value", "") for t in tags or []}


def download_run_artifacts(http: Http, run_id: str, dest: str, max_bytes: int, path: str = "") -> tuple[int, int, list]:
    """run の成果物を再帰的に落とす。戻り値 (ファイル数, バイト数, 飛ばした物)"""
    n, size, skipped = 0, 0, []
    r = http.get("/api/2.0/mlflow/artifacts/list", run_id=run_id, path=path or None)
    for f in r.get("files", []) if isinstance(r, dict) else []:
        p = f["path"]
        if f.get("is_dir"):
            a, b, c = download_run_artifacts(http, run_id, dest, max_bytes, p)
            n, size, skipped = n + a, size + b, skipped + c
            continue
        fsize = int(f.get("file_size") or 0)
        if max_bytes and fsize > max_bytes:
            skipped.append({"path": p, "size": fsize})
            continue
        _st, _h, data = http.raw("GET", "/get-artifact", query={"run_id": run_id, "path": p})
        target = os.path.join(dest, p)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data)
        n, size = n + 1, size + len(data)
    return n, size, skipped


def download_logged_model_artifacts(http: Http, model_id: str, dest: str, max_bytes: int,
                                    path: str = "") -> tuple[int, int, list]:
    n, size, skipped = 0, 0, []
    r = http.get(f"/api/2.0/mlflow/logged-models/{model_id}/artifacts/directories",
                 artifact_directory_path=path or None)
    for f in r.get("files", []) if isinstance(r, dict) else []:
        p = f["path"] if not path or f["path"].startswith(path) else f"{path}/{f['path']}"
        if f.get("is_dir"):
            a, b, c = download_logged_model_artifacts(http, model_id, dest, max_bytes, p)
            n, size, skipped = n + a, size + b, skipped + c
            continue
        fsize = int(f.get("file_size") or 0)
        if max_bytes and fsize > max_bytes:
            skipped.append({"path": p, "size": fsize})
            continue
        _st, _h, data = http.raw("GET", f"/ajax-api/2.0/mlflow/logged-models/{model_id}/artifacts/files",
                                 query={"artifact_file_path": p})
        target = os.path.join(dest, p)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data)
        n, size = n + 1, size + len(data)
    return n, size, skipped


def export_run(http: Http, run_id: str, out: str, args, exp_cache: dict) -> dict:
    run = http.get("/api/2.0/mlflow/runs/get", run_id=run_id)["run"]
    info, data = run["info"], run.get("data", {})
    exp_id = info["experiment_id"]
    if exp_id not in exp_cache:
        e = http.get("/api/2.0/mlflow/experiments/get", experiment_id=exp_id)["experiment"]
        exp_cache[exp_id] = {"name": e["name"], "tags": tags_dict(e.get("tags"))}
    history = {}
    for m in data.get("metrics", []):
        key = m["key"]
        hs = list_all(http, "/api/2.0/mlflow/metrics/get-history", "metrics", run_id=run_id, metric_key=key,
                      max_results=25000)
        history[key] = [{k: h.get(k) for k in ("value", "timestamp", "step", "model_id", "dataset_name",
                                                "dataset_digest") if h.get(k) is not None} for h in hs]
    rec = {
        "run_id": run_id,
        "info": {k: info.get(k) for k in ("run_name", "status", "start_time", "end_time", "user_id",
                                          "lifecycle_stage", "artifact_uri")},
        "experiment": exp_cache[exp_id],
        "params": {p["key"]: p.get("value", "") for p in data.get("params", [])},
        "tags": tags_dict(data.get("tags")),
        "metrics_history": history,
        "inputs": run.get("inputs", {}),
        "outputs": run.get("outputs", {}),
    }
    rdir = os.path.join(out, "runs", run_id)
    if not args.no_artifacts:
        n, size, skipped = download_run_artifacts(http, run_id, os.path.join(rdir, "artifacts"),
                                                  args.max_artifact_mb * 1024 * 1024)
        rec["artifacts"] = {"files": n, "bytes": size, "skipped_too_large": skipped}
    write_json(os.path.join(rdir, "run.json"), rec)
    return rec


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src-env", help="読み取り元の env ファイル(MLFLOW_TRACKING_URI 等)")
    ap.add_argument("--tracking-uri", help="MLFLOW_TRACKING_URI の上書き")
    ap.add_argument("--out", required=True)
    ap.add_argument("--models", default="", help="書き出す登録モデル名(カンマ区切り。既定は全部)")
    ap.add_argument("--no-artifacts", action="store_true", help="成果物を落とさない")
    ap.add_argument("--max-artifact-mb", type=int, default=500, help="これより大きいファイルは飛ばして一覧に残す")
    ap.add_argument("--no-referenced-runs", action="store_true",
                    help="版のタグが参照している別の run を書き出さない")
    args = ap.parse_args()
    os.umask(0o077)  # 書き出し・結果のファイルは本人だけが読めるようにする(業務の文書や鍵のハッシュを含むため)
    env = load_env_file(args.src_env)
    http = make_http(env, args.tracking_uri)
    out = args.out
    os.makedirs(out, exist_ok=True)

    try:
        models = list_all(http, "/api/2.0/mlflow/registered-models/search", "registered_models", max_results=1000)
    except (HttpError, ConnectionError) as e:
        die(f"MLflow に届かない: {e}")
    want = {m.strip() for m in args.models.split(",") if m.strip()}
    if want:
        models = [m for m in models if m["name"] in want]
        missing = want - {m["name"] for m in models}
        if missing:
            log(f"  注意: 見つからない登録モデル: {sorted(missing)}")
    log(f"[mlflow] 接続先 {http.base} 登録モデル {len(models)} 件")

    exp_cache: dict = {}
    run_ids: dict[str, str] = {}      # run_id -> 理由
    logged_models: dict[str, dict] = {}
    reg = []
    n_versions = 0
    for m in models:
        name = m["name"]
        vs = list_all(http, "/api/2.0/mlflow/model-versions/search", "model_versions",
                      filter=f"name='{name}'", max_results=200)
        vs = sorted(vs, key=lambda v: int(v["version"]))
        versions = []
        for v in vs:
            src = v.get("source", "")
            tags = tags_dict(v.get("tags"))
            rec = {k: v.get(k) for k in ("version", "description", "source", "run_id", "status", "current_stage",
                                         "creation_timestamp", "last_updated_timestamp", "run_link")}
            rec["tags"] = tags
            if v.get("run_id"):
                run_ids.setdefault(v["run_id"], f"{name} v{v['version']} の元の run")
            if src.startswith("models:/"):
                mid = src[len("models:/"):].split("/", 1)[0]
                rec["model_id"] = mid
                logged_models[mid] = {"for": f"{name} v{v['version']}"}
            if not args.no_referenced_runs:
                for val in tags.values():
                    for rid in RUN_ID_RE.findall(str(val)):
                        run_ids.setdefault(rid, f"{name} v{v['version']} のタグから参照")
            versions.append(rec)
        n_versions += len(versions)
        reg.append({"name": name, "description": m.get("description", ""), "tags": tags_dict(m.get("tags")),
                    "aliases": m.get("aliases", []), "versions": versions})

    # LoggedModel(MLflow 3)
    for mid in list(logged_models):
        try:
            lm = http.get(f"/api/2.0/mlflow/logged-models/{mid}")["model"]
        except HttpError as e:
            log(f"  注意: LoggedModel {mid} を読めない: {e.status}")
            logged_models.pop(mid)
            continue
        info, data = lm["info"], lm.get("data", {})
        if info.get("source_run_id"):
            run_ids.setdefault(info["source_run_id"], f"LoggedModel {mid} の元の run")
        rec = {"model_id": mid, "info": {k: info.get(k) for k in ("name", "experiment_id", "model_type",
                                                                    "source_run_id", "status",
                                                                    "creation_timestamp_ms", "artifact_uri")},
               "tags": tags_dict(info.get("tags")), "params": {p["key"]: p.get("value", "") for p in
                                                              data.get("params", [])}}
        e = exp_cache.get(info["experiment_id"]) or http.get("/api/2.0/mlflow/experiments/get",
                                                             experiment_id=info["experiment_id"])["experiment"]
        exp_cache.setdefault(info["experiment_id"], {"name": e["name"], "tags": tags_dict(e.get("tags"))})
        rec["experiment"] = exp_cache[info["experiment_id"]]
        mdir = os.path.join(out, "logged_models", mid)
        if not args.no_artifacts:
            n, size, skipped = download_logged_model_artifacts(http, mid, os.path.join(mdir, "artifacts"),
                                                               args.max_artifact_mb * 1024 * 1024)
            rec["artifacts"] = {"files": n, "bytes": size, "skipped_too_large": skipped}
        write_json(os.path.join(mdir, "model.json"), rec)
        logged_models[mid] = rec

    # run(版の元 + 参照先)
    runs_done = {}
    total_files = total_bytes = 0
    skipped_all = []
    for rid, why in run_ids.items():
        try:
            rec = export_run(http, rid, out, args, exp_cache)
        except HttpError as e:
            if e.status == 404 or "RESOURCE_DOES_NOT_EXIST" in e.body:
                log(f"  注意: run {rid} が無い({why})。参照は取り込み先でもそのまま残る")
                continue
            raise
        runs_done[rid] = why
        a = rec.get("artifacts", {})
        total_files += a.get("files", 0)
        total_bytes += a.get("bytes", 0)
        skipped_all += [dict(s, run_id=rid) for s in a.get("skipped_too_large", [])]

    write_json(os.path.join(out, "registered_models.json"), reg)
    manifest = {
        "kind": "mlflow-export",
        "exported_at": now_iso(),
        "source": {"tracking_uri": http.base},
        "counts": {"registered_models": len(reg), "model_versions": n_versions, "runs": len(runs_done),
                   "logged_models": len(logged_models), "artifact_files": total_files,
                   "artifact_bytes": total_bytes, "artifacts_skipped_too_large": len(skipped_all)},
        "runs": runs_done,
        "experiments": sorted({v["name"] for v in exp_cache.values()}),
    }
    write_json(os.path.join(out, "manifest.json"), manifest)
    log("[mlflow] 書き出し件数: " + ", ".join(f"{k}={v}" for k, v in manifest["counts"].items()))
    if skipped_all:
        log(f"  注意: 大きすぎて飛ばした成果物 {len(skipped_all)} 件(manifest と run.json に一覧)")
    log(f"[mlflow] 出力: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
