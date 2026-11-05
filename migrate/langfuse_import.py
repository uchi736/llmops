#!/usr/bin/env python3
"""langfuse_export.py の書き出しを、別の Langfuse のプロジェクトへ取り込む。

既定は下見(--dry-run): 取り込み先を読むだけで、何を作り何を飛ばすかを表示する。
--apply を付けたときだけ書き込む。同じ名前の物が取り込み先にあれば作らずに飛ばす(何度流してもよい)。

取り込み順: score-configs → prompts → datasets(+項目) → llm-connections → models → evaluators
            → evaluation-rules → annotation-queues → dashboards

使い方:
  python3 migrate/langfuse_import.py --dst-env migrate/front-a-langfuse.env --in migrate/export/langfuse            # 下見
  python3 migrate/langfuse_import.py --dst-env migrate/front-a-langfuse.env --in migrate/export/langfuse --apply    # 実行
dst-env の変数:
  LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY        取り込み先プロジェクトの鍵(必須)
  LANGFUSE_LLM_CONNECTION_SECRET                                  LLM 接続の鍵(任意。無ければ LLM 接続は作らない)
  LANGFUSE_LLM_CONNECTION_SECRET__<接続名>                        接続ごとに変える場合(接続名は英数字以外を _ に)
  LANGFUSE_LLM_CONNECTION_BASE_URL[__<接続名>]                    接続先 URL の置き換え(例: ゲートウェイの /v1)
  LANGFUSE_LLM_CONNECTION_MODELS[__<接続名>]                      使うモデル名の置き換え(カンマ区切り。例: ゲートウェイの論理名)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import (Http, HttpError, Plan, basic_auth_header, die, load_env_file, log, read_json,  # noqa: E402
                     require, write_json)

ALL = ["score-configs", "prompts", "datasets", "llm-connections", "models", "evaluators",
       "evaluation-rules", "annotation-queues", "dashboards"]


def q(name: str) -> str:
    return urllib.parse.quote(name, safe="")


def paged(http: Http, path: str, limit: int = 50, **params):
    page = 1
    while True:
        r = http.get(path, page=page, limit=limit, **params)
        data = r.get("data", []) if isinstance(r, dict) else []
        yield from data
        total_pages = (r.get("meta", {}) if isinstance(r, dict) else {}).get("totalPages") or 0
        if page >= total_pages or not data:
            break
        page += 1


def env_for(env: dict[str, str], base: str, provider: str) -> str | None:
    key = re.sub(r"[^A-Za-z0-9]", "_", provider).upper()
    return env.get(f"{base}__{key}") or env.get(base)


class Importer:
    def __init__(self, http: Http | None, src: str, plan: Plan, env: dict[str, str], args):
        self.http = http
        self.src = src
        self.plan = plan
        self.env = env
        self.args = args
        self.apply = plan.apply
        self.dataset_id_map: dict[str, str] = {}      # 元の dataset id -> 取り込み先の id
        self.score_config_id_map: dict[str, str] = {}  # 元の score config id -> 取り込み先の id
        self.widget_id_map: dict[str, str] = {}

    def load(self, name: str, default=None):
        p = os.path.join(self.src, name)
        return read_json(p) if os.path.exists(p) else default

    def dst_list(self, path: str, limit: int = 50, **params) -> list:
        if not self.http:
            return []
        return list(paged(self.http, path, limit=limit, **params))

    # ---------------------------------------------------------------- score configs
    def score_configs(self):
        src = self.load("score_configs.json", [])
        existing = {c["name"]: c for c in self.dst_list("/api/public/score-configs", limit=100)}
        for c in src:
            if c["name"] in existing:
                self.score_config_id_map[c["id"]] = existing[c["name"]]["id"]
                self.plan.add("score-config", c["name"], "飛ばす(同名あり)")
                continue
            body = {k: c.get(k) for k in ("name", "dataType", "description", "minValue", "maxValue")}
            if c.get("dataType") == "CATEGORICAL":
                body["categories"] = c.get("categories")
            body = {k: v for k, v in body.items() if v is not None}
            if not self.apply:
                self.plan.add("score-config", c["name"], "作る予定")
                continue
            r = self.http.post("/api/public/score-configs", body)
            self.score_config_id_map[c["id"]] = r["id"]
            if c.get("isArchived"):
                self.http.patch(f"/api/public/score-configs/{r['id']}", {"isArchived": True})
            self.plan.add("score-config", c["name"], "作成")

    # ---------------------------------------------------------------- prompts
    def prompts(self):
        src = self.load("prompts.json", [])
        existing = {p["name"] for p in self.dst_list("/api/public/v2/prompts", limit=100)}
        pending = [p for p in src]
        # 依存プロンプト(本文中の @@@langfusePrompt:name=...@@@)が先に要るので、失敗したら後回しにして数周する
        for _round in range(3):
            retry = []
            for p in pending:
                name = p["name"]
                if name in existing:
                    self.plan.add("prompt", name, "飛ばす(同名あり)")
                    continue
                if not self.apply:
                    self.plan.add("prompt", name, f"作る予定({len(p['versions'])} 版)")
                    continue
                done = 0
                try:
                    for v in p["versions"]:
                        labels = [lb for lb in (v.get("labels") or []) if lb != "latest"]  # latest は予約語
                        body = {"name": name, "type": v.get("type") or p.get("type"), "prompt": v["prompt"],
                                "config": v.get("config"), "labels": labels, "tags": p.get("tags") or [],
                                "commitMessage": v.get("commitMessage")}
                        self.http.post("/api/public/v2/prompts", {k: x for k, x in body.items() if x is not None})
                        done += 1
                    existing.add(name)
                    self.plan.add("prompt", name, f"作成({len(p['versions'])} 版)")
                except HttpError as e:
                    if done == 0 and e.status in (400, 404) and "depend" in e.body.lower():
                        retry.append(p)
                    else:
                        self.plan.add("prompt", name, f"失敗 {e.status}(版 {done}/{len(p['versions'])} まで作成。"
                                                      "取り込み先でこのプロンプトを消してからやり直す): {e.body[:150]}")
            if not retry:
                break
            pending = retry
        else:
            for p in pending:
                self.plan.add("prompt", p["name"], "失敗(依存プロンプトが解決できない)")

    # ---------------------------------------------------------------- datasets
    def datasets(self):
        src = self.load("datasets.json", [])
        existing = {d["name"]: d for d in self.dst_list("/api/public/v2/datasets", limit=100)}
        for d in src:
            name = d["name"]
            items_path = os.path.join(self.src, d["items_file"])
            items = []
            with open(items_path, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        items.append(json.loads(line))
            if name in existing:
                self.dataset_id_map[d["id"]] = existing[name]["id"]
                have = {it["id"] for it in self.dst_list("/api/public/dataset-items", limit=100, datasetName=name)}
            else:
                have = set()
            todo = [it for it in items if it["id"] not in have]
            if name in existing and not todo:
                self.plan.add("dataset", name, f"飛ばす(同名あり。項目 {len(items)} 件はすべてある)")
                continue
            if not self.apply:
                self.plan.add("dataset", name, ("既存に追加予定" if name in existing else "作る予定")
                              + f"(項目 {len(todo)}/{len(items)} 件)")
                continue
            if name not in existing:
                body = {k: d.get(k) for k in ("name", "description", "metadata", "inputSchema",
                                              "expectedOutputSchema")}
                r = self.http.post("/api/public/v2/datasets", {k: v for k, v in body.items() if v is not None})
                self.dataset_id_map[d["id"]] = r["id"]
            for it in todo:
                body = {"datasetName": name, "id": it["id"], "input": it.get("input"),
                        "expectedOutput": it.get("expectedOutput"), "metadata": it.get("metadata"),
                        "status": it.get("status") or "ACTIVE"}
                if self.args.keep_source_refs:
                    body["sourceTraceId"] = it.get("sourceTraceId")
                    body["sourceObservationId"] = it.get("sourceObservationId")
                self.http.post("/api/public/dataset-items", {k: v for k, v in body.items() if v is not None})
            self.plan.add("dataset", name, ("追加" if name in existing else "作成") + f"(項目 {len(todo)} 件)")

    # ---------------------------------------------------------------- llm connections
    def llm_connections(self):
        src = self.load("llm_connections.json", [])
        existing = {c["provider"] for c in self.dst_list("/api/public/llm-connections", limit=50)}
        for c in src:
            prov = c["provider"]
            if prov in existing:
                self.plan.add("llm-connection", prov, "飛ばす(同名あり。鍵と URL は画面で確認)")
                continue
            secret = env_for(self.env, "LANGFUSE_LLM_CONNECTION_SECRET", prov)
            base_url = env_for(self.env, "LANGFUSE_LLM_CONNECTION_BASE_URL", prov) or c.get("baseURL")
            if not secret:
                self.plan.add("llm-connection", prov, "飛ばす(dst-env に LANGFUSE_LLM_CONNECTION_SECRET が無い。画面で登録)")
                continue
            if not self.apply:
                self.plan.add("llm-connection", prov, f"作る予定(接続先 {base_url})")
                continue
            models = env_for(self.env, "LANGFUSE_LLM_CONNECTION_MODELS", prov)
            custom = [x.strip() for x in models.split(",") if x.strip()] if models else (c.get("customModels") or [])
            body = {"provider": prov, "adapter": c["adapter"], "secretKey": secret, "baseURL": base_url,
                    "customModels": custom, "withDefaultModels": c.get("withDefaultModels"),
                    "config": c.get("config")}
            self.http.put("/api/public/llm-connections", {k: v for k, v in body.items() if v is not None})
            self.plan.add("llm-connection", prov, f"作成(接続先 {base_url})")

    # ---------------------------------------------------------------- models
    def models(self):
        src = self.load("models.json", [])
        existing = {m["modelName"] for m in self.dst_list("/api/public/models", limit=100)
                    if not m.get("isLangfuseManaged")}
        for m in src:
            if m["modelName"] in existing:
                self.plan.add("model", m["modelName"], "飛ばす(同名あり)")
                continue
            if not self.apply:
                self.plan.add("model", m["modelName"], "作る予定")
                continue
            body = {k: m.get(k) for k in ("modelName", "matchPattern", "startDate", "unit", "tokenizerId",
                                          "tokenizerConfig")}
            tiers = m.get("pricingTiers")
            if tiers:
                body["pricingTiers"] = [{k: v for k, v in t.items() if k not in ("id", "modelId")} for t in tiers]
            else:
                for k in ("inputPrice", "outputPrice", "totalPrice"):
                    body[k] = m.get(k)
            self.http.post("/api/public/models", {k: v for k, v in body.items() if v is not None})
            self.plan.add("model", m["modelName"], "作成")

    # ---------------------------------------------------------------- evaluators
    def evaluators(self):
        src = self.load("evaluators.json", [])
        existing = {e["name"] for e in self.dst_list("/api/public/unstable/evaluators", limit=50)
                    if e.get("scope") == "project"}
        for e in src:
            if e["name"] in existing:
                self.plan.add("evaluator", e["name"], "飛ばす(同名あり)")
                continue
            if not self.apply:
                self.plan.add("evaluator", e["name"], f"作る予定({e.get('type')})")
                continue
            if e.get("type") == "code":
                body = {"type": "code", "name": e["name"], "sourceCode": e["sourceCode"],
                        "sourceCodeLanguage": e["sourceCodeLanguage"]}
            else:
                od = {k: v for k, v in (e.get("outputDefinition") or {}).items() if k != "version"}
                body = {"type": "llm_as_judge", "name": e["name"], "prompt": e["prompt"], "outputDefinition": od,
                        "modelConfig": e.get("modelConfig")}
            try:
                self.http.post("/api/public/unstable/evaluators", body)
                self.plan.add("evaluator", e["name"], "作成")
            except HttpError as err:
                if err.status == 422 and body.get("modelConfig"):
                    # 指定モデルが取り込み先に無い → 既定の評価モデルを使う形で作る
                    body["modelConfig"] = None
                    self.http.post("/api/public/unstable/evaluators", body)
                    self.plan.add("evaluator", e["name"], "作成(モデル指定を外した。画面で確認)")
                else:
                    self.plan.add("evaluator", e["name"], f"失敗 {err.status}")

    # ---------------------------------------------------------------- evaluation rules
    def evaluation_rules(self):
        src = self.load("evaluation_rules.json", [])
        existing = {r["name"] for r in self.dst_list("/api/public/unstable/evaluation-rules", limit=50)}
        if not self.dataset_id_map and self.http:
            # datasets を今回取り込まない場合でも、名前で対応を取る
            src_ds = {d["id"]: d["name"] for d in self.load("datasets.json", [])}
            dst_ds = {d["name"]: d["id"] for d in self.dst_list("/api/public/v2/datasets", limit=100)}
            self.dataset_id_map = {sid: dst_ds[n] for sid, n in src_ds.items() if n in dst_ds}
        for r in src:
            name = r["name"]
            if name in existing:
                self.plan.add("evaluation-rule", name, "飛ばす(同名あり)")
                continue
            filters = []
            unmapped = False
            for f in r.get("filter") or []:
                f = dict(f)
                if f.get("column") == "datasetId":
                    vals = f.get("value") if isinstance(f.get("value"), list) else [f.get("value")]
                    new = [self.dataset_id_map.get(v) for v in vals]
                    if any(x is None for x in new):
                        unmapped = True
                    f["value"] = [x for x in new if x] if isinstance(f.get("value"), list) else (new[0] or "")
                filters.append(f)
            ev = r["evaluator"]
            body = {"name": name, "evaluator": {"name": ev["name"], "scope": ev["scope"], "type": ev.get("type")},
                    "target": r["target"], "enabled": bool(r.get("enabled")) and not unmapped,
                    "filter": filters, "sampling": r.get("sampling")}
            if ev.get("type") != "code":
                body["mapping"] = [{k: v for k, v in m.items() if v is not None} for m in r.get("mapping") or []]
            note = "(データセットの対応が取れない条件があるので無効で作る)" if unmapped else ""
            if not self.apply:
                self.plan.add("evaluation-rule", name,
                              f"作る予定(target={r['target']} 評価器={ev['name']}/{ev['scope']}){note}")
                continue
            try:
                self.http.post("/api/public/unstable/evaluation-rules", body)
                self.plan.add("evaluation-rule", name, "作成" + ("(無効)" if not body["enabled"] else "") + note)
            except HttpError as err:
                if err.status == 422 and body["enabled"]:
                    # 既定の評価モデルが未設定だと preflight で落ちる → 無効で作り、設定後に画面で有効化してもらう
                    body["enabled"] = False
                    self.http.post("/api/public/unstable/evaluation-rules", body)
                    self.plan.add("evaluation-rule", name, "作成(無効。既定の評価モデルを設定してから画面で有効化)")
                else:
                    self.plan.add("evaluation-rule", name, f"失敗 {err.status}: {err.body[:200]}")

    # ---------------------------------------------------------------- annotation queues
    def annotation_queues(self):
        src = self.load("annotation_queues.json", [])
        existing = {a["name"] for a in self.dst_list("/api/public/annotation-queues", limit=50)}
        if not self.score_config_id_map and self.http:
            src_sc = {c["id"]: c["name"] for c in self.load("score_configs.json", [])}
            dst_sc = {c["name"]: c["id"] for c in self.dst_list("/api/public/score-configs", limit=100)}
            self.score_config_id_map = {sid: dst_sc[n] for sid, n in src_sc.items() if n in dst_sc}
        for a in src:
            if a["name"] in existing:
                self.plan.add("annotation-queue", a["name"], "飛ばす(同名あり)")
                continue
            ids = [self.score_config_id_map.get(i) for i in a.get("scoreConfigIds") or []]
            if not self.apply:
                self.plan.add("annotation-queue", a["name"], "作る予定")
                continue
            if any(i is None for i in ids):
                self.plan.add("annotation-queue", a["name"], "失敗(スコア設定の対応が取れない)")
                continue
            self.http.post("/api/public/annotation-queues",
                           {"name": a["name"], "description": a.get("description"), "scoreConfigIds": ids})
            self.plan.add("annotation-queue", a["name"], "作成")

    # ---------------------------------------------------------------- dashboards
    def dashboards(self):
        src = self.load("dashboards.json", {"dashboards": [], "widgets": []})
        existing = {d["name"] for d in self.dst_list("/api/public/unstable/dashboards", limit=50)}
        widgets = {w["id"]: w for w in src.get("widgets", [])}
        for d in src.get("dashboards", []):
            name = d["name"]
            if name in existing:
                self.plan.add("dashboard", name, "飛ばす(同名あり)")
                continue
            places = (d.get("definition") or {}).get("widgets") or []
            legacy = [p for p in places if p.get("type") == "widget" and
                      widgets.get(p.get("widgetId"), {}).get("view") == "traces"]
            if not self.apply:
                self.plan.add("dashboard", name, f"作る予定(タイル {len(places) - len(legacy)} 枚"
                              + (f"、旧形式で作れないタイル {len(legacy)} 枚は画面で作り直す" if legacy else "") + ")")
                continue
            r = self.http.post("/api/public/unstable/dashboards",
                               {"name": name, "description": d.get("description") or "",
                                "filters": d.get("filters") or []})
            dash_id = r["id"]
            made = 0
            for p in places:
                body = {"type": p.get("type", "widget"), "x": p.get("x"), "y": p.get("y"),
                        "width": p.get("width"), "height": p.get("height")}
                if body["type"] == "preset":
                    body["presetId"] = p.get("presetId")
                else:
                    wid = p.get("widgetId")
                    w = widgets.get(wid)
                    if w is None:
                        body["widgetId"] = wid  # Langfuse 管理のウィジェット(どの環境でも同じ id)
                    elif w.get("view") == "traces":
                        continue
                    else:
                        if wid not in self.widget_id_map:
                            wb = {k: w.get(k) for k in ("name", "description", "view", "dimensions", "metrics",
                                                        "filters", "chartType", "chartConfig")}
                            nw = self.http.post("/api/public/unstable/dashboard-widgets",
                                                {k: v for k, v in wb.items() if v is not None})
                            self.widget_id_map[wid] = nw["id"]
                        body["widgetId"] = self.widget_id_map[wid]
                self.http.post(f"/api/public/unstable/dashboards/{dash_id}/placements",
                               {k: v for k, v in body.items() if v is not None})
                made += 1
            self.plan.add("dashboard", name, f"作成(タイル {made} 枚"
                          + (f"、旧形式 {len(legacy)} 枚は画面で作り直す" if legacy else "") + ")")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dst-env", help="取り込み先の鍵を書いた env ファイル(下見でも渡すと取り込み先と突き合わせる)")
    ap.add_argument("--in", dest="src", required=True, help="langfuse_export.py の出力ディレクトリ")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True, help="下見(既定)")
    g.add_argument("--apply", action="store_true", help="実際に書き込む")
    ap.add_argument("--host", default=None, help="dst-env の LANGFUSE_HOST の上書き(コンテナ網の名前が書いてあるとき)")
    ap.add_argument("--include", default=",".join(ALL), help="取り込む種類(カンマ区切り)")
    ap.add_argument("--keep-source-refs", action="store_true",
                    help="データセット項目の sourceTraceId/sourceObservationId を残す(既定は外す。トレースは移らないため)")
    args = ap.parse_args()
    os.umask(0o077)  # 書き出し・結果のファイルは本人だけが読めるようにする(業務の文書や鍵のハッシュを含むため)

    if not os.path.isfile(os.path.join(args.src, "manifest.json")):
        die(f"{args.src} に manifest.json が無い(langfuse_export.py の出力を指定する)")
    manifest = read_json(os.path.join(args.src, "manifest.json"))
    env = load_env_file(args.dst_env)
    if args.apply and not args.dst_env:
        die("--apply には --dst-env が要る")
    http = None
    if args.dst_env:
        host = args.host or env.get("LANGFUSE_HOST") or env.get("LANGFUSE_BASE_URL")
        if not host:
            die("dst-env に LANGFUSE_HOST が無い")
        pk, sk = require(env, "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", where=args.dst_env)
        http = Http(host, headers={"Authorization": basic_auth_header(pk, sk), "Accept": "application/json"})
        try:
            ver = http.get("/api/public/health").get("version")
            proj = (http.get("/api/public/projects").get("data") or [{}])[0]
        except (HttpError, ConnectionError) as e:
            die(f"取り込み先の Langfuse に届かない/認証できない: {e}")
        log(f"[langfuse] 取り込み先 {host} 版 {ver} プロジェクト「{proj.get('name')}」")
        if ver != manifest["source"].get("version"):
            log(f"  注意: 版が違う(元 {manifest['source'].get('version')} / 先 {ver})。公開 API の形が違えば失敗する")
    else:
        log("[langfuse] --dst-env なし: 書き出しの中身だけで下見する(取り込み先の既存との突き合わせはしない)")

    include = [x.strip() for x in args.include.split(",") if x.strip()]
    plan = Plan(apply=args.apply)
    imp = Importer(http, args.src, plan, env, args)
    log(f"[langfuse] 元: プロジェクト「{manifest['source']['project'].get('name')}」 件数 {manifest['counts']}")
    steps = {"score-configs": imp.score_configs, "prompts": imp.prompts, "datasets": imp.datasets,
             "llm-connections": imp.llm_connections, "models": imp.models, "evaluators": imp.evaluators,
             "evaluation-rules": imp.evaluation_rules, "annotation-queues": imp.annotation_queues,
             "dashboards": imp.dashboards}
    for name in ALL:
        if name in include:
            log(f"-- {name}")
            try:
                steps[name]()
            except HttpError as e:
                plan.add(name, "(全体)", f"失敗 {e.status}: {e.body[:200]}")
    plan.print_summary()
    if args.apply:
        write_json(os.path.join(args.src, "import_result_langfuse.json"),
                   {"dataset_id_map": imp.dataset_id_map, "score_config_id_map": imp.score_config_id_map,
                    "widget_id_map": imp.widget_id_map, "rows": plan.rows})
    else:
        log("下見のみ。書き込むには --apply を付けて再実行する")
    log(f"手作業で再設定する物: {os.path.join(args.src, 'MANUAL.md')}")
    return 1 if any(r[2].startswith("失敗") for r in plan.rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
