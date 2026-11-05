#!/usr/bin/env python3
"""Langfuse の設定類を公開 API で書き出す(読み取りのみ)。

対象(1 回の実行で 1 プロジェクト。公開 API の鍵がプロジェクト単位のため):
  prompts            プロンプトの全版(本文・ラベル・config・タグ・コミットメッセージ)
  datasets           データセットと全項目(状態 ACTIVE/ARCHIVED を含む)
  score-configs      スコアの設定
  evaluators         評価器(LLM-as-a-judge / コード)のうちプロジェクト所有の最新版
  evaluation-rules   評価ルール(どの観測・実験に、どの評価器を、どの変数対応で当てるか)
  llm-connections    LLM 接続(鍵は API が返さないので書き出さない。取り込み時に env で渡す)
  models             利用料金計算用のモデル定義のうち自前で足したもの(Langfuse 管理の既定分は除く)
  dashboards         ダッシュボードとウィジェット
  annotation-queues  アノテーションキューの定義(キューに積んだ項目は対象外)

書き出さない物(履歴データ・鍵・画面だけの設定)は MANUAL.md に一覧を出す。

使い方:
  python3 migrate/langfuse_export.py --src-env migrate/source-langfuse.env --out migrate/export/langfuse \
      [--host http://127.0.0.1:3000] [--include prompts,datasets,...]
env ファイルの変数: LANGFUSE_HOST(または LANGFUSE_BASE_URL)、LANGFUSE_PUBLIC_KEY、LANGFUSE_SECRET_KEY
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import (Http, HttpError, basic_auth_header, die, load_env_file, log, now_iso,  # noqa: E402
                     require, safe_name, write_json)

ALL = ["prompts", "datasets", "score-configs", "evaluators", "evaluation-rules", "llm-connections",
       "models", "dashboards", "annotation-queues"]


def q(name: str) -> str:
    """パス部品の URL 符号化(フォルダ付きのプロンプト名 a/b/c も 1 部品として送る)。"""
    return urllib.parse.quote(name, safe="")


def paged(http: Http, path: str, limit: int = 50, **params):
    page = 1
    while True:
        r = http.get(path, page=page, limit=limit, **params)
        data = r.get("data", []) if isinstance(r, dict) else []
        yield from data
        meta = r.get("meta", {}) if isinstance(r, dict) else {}
        total_pages = meta.get("totalPages") or 0
        if page >= total_pages or not data:
            break
        page += 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src-env", required=True, help="読み取り元の鍵を書いた env ファイル")
    ap.add_argument("--out", required=True, help="書き出し先ディレクトリ(migrate/export/ の下かパッケージの外に置く。git に入れない)")
    ap.add_argument("--host", default=None,
                    help="LANGFUSE_HOST の上書き。env の値がコンテナ網の名前のとき、ホストからの URL を渡す")
    ap.add_argument("--include", default=",".join(ALL), help="書き出す種類(カンマ区切り)")
    args = ap.parse_args()
    os.umask(0o077)  # 書き出し・結果のファイルは本人だけが読めるようにする(業務の文書や鍵のハッシュを含むため)

    env = load_env_file(args.src_env)
    host = args.host or env.get("LANGFUSE_HOST") or env.get("LANGFUSE_BASE_URL")
    if not host:
        die("LANGFUSE_HOST が無い(--host でも可)")
    pk, sk = require(env, "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", where=args.src_env)
    include = [x.strip() for x in args.include.split(",") if x.strip()]
    bad = [x for x in include if x not in ALL]
    if bad:
        die(f"--include の不明な種類: {bad}(使えるのは {ALL})")

    http = Http(host, headers={"Authorization": basic_auth_header(pk, sk), "Accept": "application/json"})
    out = args.out
    os.makedirs(out, exist_ok=True)

    try:
        health = http.get("/api/public/health")
        projects = http.get("/api/public/projects").get("data", [])
    except (HttpError, ConnectionError) as e:
        die(f"Langfuse に届かない/認証できない: {e}")
    project = projects[0] if projects else {}
    log(f"[langfuse] 接続先 {host} 版 {health.get('version')} プロジェクト「{project.get('name')}」")

    counts: dict[str, int] = {}
    manual: list[str] = []

    # ---- prompts ----
    if "prompts" in include:
        prompts = []
        n_versions = 0
        for meta in paged(http, "/api/public/v2/prompts", limit=100):
            name = meta["name"]
            versions = []
            for v in sorted(meta.get("versions", [])):
                # resolve=false: 依存プロンプトの参照タグ(@@@langfusePrompt:...@@@)を展開せずに原文で取る
                p = http.get(f"/api/public/v2/prompts/{q(name)}", version=v, resolve="false")
                versions.append({k: p.get(k) for k in ("version", "type", "prompt", "config", "labels",
                                                       "commitMessage")})
                n_versions += 1
            prompts.append({"name": name, "type": meta.get("type"), "tags": meta.get("tags", []),
                            "versions": versions})
        write_json(os.path.join(out, "prompts.json"), prompts)
        counts["prompts"] = len(prompts)
        counts["prompt_versions"] = n_versions
        gaps = [p["name"] for p in prompts
                if [v["version"] for v in p["versions"]] != list(range(1, len(p["versions"]) + 1))]
        if gaps:
            manual.append(f"プロンプトの版番号に欠番がある({len(gaps)} 件)。取り込み先では 1 から振り直される"
                          f"(ラベルは引き継ぐ): {', '.join(gaps[:20])}")

    # ---- datasets ----
    datasets_index = []
    if "datasets" in include:
        n_items = 0
        n_media = 0
        os.makedirs(os.path.join(out, "dataset_items"), exist_ok=True)
        for d in paged(http, "/api/public/v2/datasets", limit=100):
            fname = f"{safe_name(d['name'], 60)}__{d['id'][-8:]}.jsonl"
            items = list(paged(http, "/api/public/dataset-items", limit=100, datasetName=d["name"]))
            with open(os.path.join(out, "dataset_items", fname), "w", encoding="utf-8") as f:
                for it in items:
                    if it.get("mediaReferences"):
                        n_media += 1
                    f.write(json.dumps({k: it.get(k) for k in (
                        "id", "status", "input", "expectedOutput", "metadata", "sourceTraceId",
                        "sourceObservationId", "createdAt", "mediaReferences")}, ensure_ascii=False) + "\n")
            n_items += len(items)
            datasets_index.append({"id": d["id"], "name": d["name"], "description": d.get("description"),
                                   "metadata": d.get("metadata"), "inputSchema": d.get("inputSchema"),
                                   "expectedOutputSchema": d.get("expectedOutputSchema"),
                                   "items_file": f"dataset_items/{fname}", "items": len(items)})
        write_json(os.path.join(out, "datasets.json"), datasets_index)
        counts["datasets"] = len(datasets_index)
        counts["dataset_items"] = n_items
        if n_media:
            manual.append(f"画像などのメディア参照を含むデータセット項目が {n_media} 件ある。"
                          "メディア本体(オブジェクトストレージ)は移らないので、取り込み先で添付し直す")
        manual.append("データセットの『リモート実験』(Run Experiment の通知先 URL と送信内容)は公開 API に無い。"
                      "取り込み先の画面でデータセットごとに設定し直す")
        manual.append("データセットの実行履歴(Dataset Run / 実験結果)とトレースは移さない(履歴は移行元に残る)")

    # ---- score configs ----
    score_configs = []
    if "score-configs" in include:
        score_configs = list(paged(http, "/api/public/score-configs", limit=100))
        write_json(os.path.join(out, "score_configs.json"), score_configs)
        counts["score_configs"] = len(score_configs)

    # ---- evaluators ----
    if "evaluators" in include:
        evs = list(paged(http, "/api/public/unstable/evaluators", limit=50))
        own = [e for e in evs if e.get("scope") == "project"]
        write_json(os.path.join(out, "evaluators.json"), own)
        counts["evaluators_project"] = len(own)
        counts["evaluators_managed_seen"] = len(evs) - len(own)
        if any(e.get("version", 1) > 1 for e in own):
            manual.append("プロジェクト所有の評価器は最新版だけを移す(旧版の履歴は移らない)")

    # ---- evaluation rules ----
    if "evaluation-rules" in include:
        rules = list(paged(http, "/api/public/unstable/evaluation-rules", limit=50))
        write_json(os.path.join(out, "evaluation_rules.json"), rules)
        counts["evaluation_rules"] = len(rules)
        if rules:
            manual.append("評価ルールが使う『既定の評価モデル』(プロジェクト設定 → Evaluators の Default model)は"
                          "公開 API で設定できない。取り込み先の画面で LLM 接続を選んで設定する。"
                          "未設定のまま有効化しようとすると取り込みは無効状態で作る")

    # ---- llm connections ----
    if "llm-connections" in include:
        conns = list(paged(http, "/api/public/llm-connections", limit=50))
        safe = [{k: c.get(k) for k in ("provider", "adapter", "baseURL", "customModels", "withDefaultModels",
                                       "extraHeaderKeys", "config")} for c in conns]
        write_json(os.path.join(out, "llm_connections.json"), safe)
        counts["llm_connections"] = len(safe)
        for c in safe:
            manual.append(f"LLM 接続「{c['provider']}」の鍵は書き出していない。取り込み時に dst-env の "
                          f"LANGFUSE_LLM_CONNECTION_SECRET(と接続先 LANGFUSE_LLM_CONNECTION_BASE_URL)を渡すか、画面で登録する"
                          + ("。追加ヘッダの値も同様: " + ", ".join(c["extraHeaderKeys"]) if c.get("extraHeaderKeys") else ""))

    # ---- models (custom only) ----
    if "models" in include:
        ms = [m for m in paged(http, "/api/public/models", limit=100) if not m.get("isLangfuseManaged")]
        write_json(os.path.join(out, "models.json"), ms)
        counts["models_custom"] = len(ms)

    # ---- dashboards ----
    if "dashboards" in include:
        dashboards = list(paged(http, "/api/public/unstable/dashboards", limit=50))
        widgets = list(paged(http, "/api/public/unstable/dashboard-widgets", limit=50))
        write_json(os.path.join(out, "dashboards.json"), {"dashboards": dashboards, "widgets": widgets})
        counts["dashboards"] = len(dashboards)
        counts["dashboard_widgets"] = len(widgets)
        legacy = [w["name"] for w in widgets if w.get("view") == "traces"]
        if legacy:
            manual.append(f"旧形式(view=traces)のウィジェット {len(legacy)} 件は公開 API で作れない。"
                          f"取り込み先の画面で作り直す: {', '.join(legacy[:20])}")

    # ---- annotation queues ----
    if "annotation-queues" in include:
        aq = list(paged(http, "/api/public/annotation-queues", limit=50))
        write_json(os.path.join(out, "annotation_queues.json"), aq)
        counts["annotation_queues"] = len(aq)
        if aq:
            manual.append("アノテーションキューは定義だけ移す。積んである項目と担当者の割り当ては移らない")

    manual += [
        "トレース・観測・スコア・セッション(履歴データ)は移さない",
        "プロジェクトの API キー・メンバー・組織設定は取り込み先で新しく作る(鍵は移さない)",
        "Langfuse 管理の評価器(scope=managed)は取り込み先に最初からある。移すのは評価ルールの側だけ",
        "通知(Automations / Webhook / Slack)・バッチ書き出し・保存期間などのプロジェクト設定は画面で設定し直す",
    ]

    manifest = {
        "kind": "langfuse-export",
        "exported_at": now_iso(),
        "source": {"host": host, "version": health.get("version"),
                   "project": {"id": project.get("id"), "name": project.get("name")}},
        "include": include,
        "counts": counts,
    }
    write_json(os.path.join(out, "manifest.json"), manifest)
    with open(os.path.join(out, "MANUAL.md"), "w", encoding="utf-8") as f:
        f.write(f"# Langfuse: 手作業で再設定する物(プロジェクト「{project.get('name')}」)\n\n")
        for m in manual:
            f.write(f"- {m}\n")
    log("[langfuse] 書き出し件数: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    log(f"[langfuse] 出力: {out}(manifest.json / MANUAL.md)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
