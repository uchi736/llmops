#!/usr/bin/env python3
"""dify_export.sh の書き出しを、別の Dify(1.17 系)へ取り込む。

既定は下見(--dry-run)。--apply を付けたときだけ書き込む。同じ名前の物が取り込み先にあれば作らない。

取り込む物(--what で選ぶ。既定 tools,external,apps):
  tools     カスタムツール(OpenAPI 定義)。鍵が要るツールは dst-env に鍵があるときだけ作る
  external  外部ナレッジ API と外部ナレッジ(鍵は dst-env から)
  datasets  ナレッジ(general 型)を作り、文書の原本を元の処理ルールで流し直す(埋め込み直し)。
            ナレッジの API キー(DIFY_DATASET_API_KEY)が要る。ナレッジパイプライン型は対象外(画面で)
  apps      アプリ DSL。取り込み前に DSL の中の
              - ナレッジ id(元)→ 取り込み先で同じ名前のナレッジの id
              - カスタムツールの提供元 id(元)→ 取り込み先で同じ名前のツールの id
              - --replace 旧=新 で指定した文字列(移行先で変わるホスト名・URL の差し替え等)
            を置き換えてから、コンソール API の DSL 取り込み(/console/api/apps/imports)に渡す。
順番は tools → external → datasets → apps(アプリが参照する先を先に作る)。

使い方:
  python3 migrate/dify_import.py --dst-env migrate/front-a-dify.env --in migrate/export/dify                     # 下見
  python3 migrate/dify_import.py --dst-env migrate/front-a-dify.env --in migrate/export/dify --apply --publish   # 実行
dst-env の変数:
  DIFY_CONSOLE_URL       取り込み先のコンソールの URL(例 http://127.0.0.1:80)。/console/api はこちらで付ける
  DIFY_ADMIN_EMAIL       初期設定済みの管理者(ワークスペースの所有者か管理者)
  DIFY_ADMIN_PASSWORD
  DIFY_API_URL           ナレッジ API の URL(例 http://127.0.0.1:80/v1)。datasets のときだけ
  DIFY_DATASET_API_KEY   ナレッジの API キー(画面: ナレッジ → API → API キー)。datasets のときだけ
  DIFY_EMBEDDING_MODEL / DIFY_EMBEDDING_PROVIDER     ナレッジの埋め込みモデルを置き換える(任意)
  DIFY_RERANK_MODEL / DIFY_RERANK_PROVIDER           リランクモデルを置き換える(任意)
  DIFY_TOOL_API_KEY__<名前>      鍵が要るカスタムツールの鍵(<名前> は下見で表示される)
  DIFY_EXTERNAL_API_KEY__<名前>  外部ナレッジ API の鍵(<名前> は下見で表示される)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import Http, HttpError, Plan, die, load_env_file, log, multipart, read_json, write_json  # noqa: E402

def env_key(prefix: str, name: str, src_id: str) -> str:
    """名前から env の変数名を作る。英数字が少ない名前(日本語名など)は元 id の頭 8 桁を使う。"""
    ascii_part = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").upper()
    if len(ascii_part.replace("_", "")) < 3:
        ascii_part = "ID_" + src_id.replace("-", "")[:8].upper()
    return f"{prefix}__{ascii_part}"


class Console:
    """Dify コンソール API(画面と同じ API)。ログインして cookie と CSRF トークンで呼ぶ。"""

    def __init__(self, base: str, email: str, password: str):
        self.http = Http(base.rstrip("/") + "/console/api", timeout=300)
        self.email = email
        self.password = password

    def login(self) -> None:
        # 1.17 系はパスワードを base64 にして送る(decrypt_password_field)
        r = self.http.post("/login", {"email": self.email, "remember_me": False,
                                      "password": base64.b64encode(self.password.encode()).decode()})
        if not isinstance(r, dict) or r.get("result") != "success":
            die(f"Dify にログインできない(応答: {str(r)[:200]})")
        csrf = self.http.cookies.get("csrf_token") or self.http.cookies.get("__Host-csrf_token")
        if not csrf:
            die("ログイン応答に csrf_token の cookie が無い(CONSOLE_API_URL/COOKIE_DOMAIN の設定を確認)")
        self.http.headers["X-CSRF-Token"] = csrf

    def pages(self, path: str, **params) -> list:
        out, page = [], 1
        while True:
            r = self.http.get(path, page=page, limit=100, **params)
            data = r.get("data", []) if isinstance(r, dict) else (r or [])
            out += data
            if not isinstance(r, dict) or not r.get("has_more") or not data:
                return out
            page += 1


class Importer:
    def __init__(self, args, env: dict[str, str], plan: Plan, console: Console | None):
        self.args = args
        self.env = env
        self.plan = plan
        self.apply = plan.apply
        self.c = console
        self.src = args.src
        m = read_json(os.path.join(self.src, "manifest.json"))
        tenants = m.get("tenants") or []
        if args.tenant:
            tenants = [t for t in tenants if t["id"] == args.tenant]
        if len(tenants) != 1:
            die(f"書き出しに含まれるワークスペースが {len(tenants)} 件。--tenant <id> で 1 つ選ぶ: "
                + ", ".join(f"{t['id']}({t['name']})" for t in m.get("tenants") or []))
        self.tdir = os.path.join(self.src, "tenants", tenants[0]["id"])
        self.replacements: list[tuple[str, str]] = []
        for r in args.replace or []:
            if "=" not in r:
                die(f"--replace は 旧=新 の形で渡す: {r}")
            old, new = r.split("=", 1)
            self.replacements.append((old, new))
        self.tool_id_map: dict[str, str] = {}
        self.dataset_id_map: dict[str, str] = {}
        self.ext_api_id_map: dict[str, str] = {}
        self.app_id_map: dict[str, str] = {}
        self.planned: set[str] = set()  # 下見で『作る予定』にした元 id(ツール・ナレッジ)

    def load(self, rel: str, default=None):
        p = os.path.join(self.tdir, rel)
        return read_json(p) if os.path.exists(p) else default

    def sub(self, s: str) -> str:
        for old, new in self.replacements:
            s = s.replace(old, new)
        return s

    # ------------------------------------------------------------------ tools
    def dst_tools(self) -> dict[str, str]:
        if not self.c:
            return {}
        r = self.c.http.get("/workspaces/current/tools/api")
        items = r if isinstance(r, list) else (r or {}).get("data", [])
        return {t["name"]: t["id"] for t in items}

    def tools(self):
        src = self.load("tools/api_tools.json", [])
        existing = self.dst_tools()
        for t in src:
            name = t["name"]
            if name in existing:
                self.tool_id_map[t["id"]] = existing[name]
                self.plan.add("tool", name, "飛ばす(同名あり)")
                continue
            cred = dict(t.get("credentials_template") or {"auth_type": "none"})
            key_name = env_key("DIFY_TOOL_API_KEY", name, t["id"])
            if t.get("needs_secret"):
                secret = self.env.get(key_name)
                if not secret:
                    self.plan.add("tool", name, f"飛ばす(鍵が要る。dst-env の {key_name} に書くか画面で登録)")
                    continue
                cred["api_key_value"] = secret
            if not self.apply:
                self.plan.add("tool", name, "作る予定")
                self.planned.add(t["id"])
                continue
            icon = t.get("icon") if isinstance(t.get("icon"), dict) else {"content": "🔧", "background": "#FEF7C3"}
            body = {"provider": name, "icon": icon, "credentials": cred, "schema_type": t["schema_type"],
                    "schema": self.sub(t["schema"]), "privacy_policy": t.get("privacy_policy") or "",
                    "custom_disclaimer": t.get("custom_disclaimer") or "", "labels": t.get("labels") or []}
            try:
                self.c.http.post("/workspaces/current/tool-provider/api/add", body)
                self.plan.add("tool", name, "作成")
            except HttpError as e:
                self.plan.add("tool", name, f"失敗 {e.status}: {e.body[:200]}")
        if self.apply:
            existing = self.dst_tools()
            for t in src:
                if t["name"] in existing:
                    self.tool_id_map[t["id"]] = existing[t["name"]]

    # ------------------------------------------------------------------ datasets (共通: 名前で対応)
    def dst_datasets(self) -> dict[str, dict]:
        if not self.c:
            return {}
        return {d["name"]: d for d in self.c.pages("/datasets", include_all="true")}

    def map_datasets_by_name(self):
        src = self.load("datasets/index.json", [])
        dst = self.dst_datasets()
        for d in src:
            if d["name"] in dst:
                self.dataset_id_map[d["id"]] = dst[d["name"]]["id"]

    # ------------------------------------------------------------------ external knowledge
    def external(self):
        apis = self.load("external_knowledge_apis.json", [])
        existing = {}
        if self.c:
            existing = {a["name"]: a["id"] for a in self.c.pages("/datasets/external-knowledge-api")}
        for a in apis:
            if a["name"] in existing:
                self.ext_api_id_map[a["id"]] = existing[a["name"]]
                self.plan.add("external-api", a["name"], "飛ばす(同名あり)")
                continue
            key_name = env_key("DIFY_EXTERNAL_API_KEY", a["name"], a["id"])
            secret = self.env.get(key_name)
            if not secret:  # Dify は外部ナレッジ API の鍵を必須にしている
                self.plan.add("external-api", a["name"], f"飛ばす(鍵が要る。dst-env の {key_name} に書くか画面で登録)")
                continue
            endpoint = self.sub(a.get("endpoint") or "")
            if not self.apply:
                self.plan.add("external-api", a["name"], f"作る予定(接続先 {endpoint})")
                self.planned.add(a["id"])
                continue
            try:
                r = self.c.http.post("/datasets/external-knowledge-api",
                                     {"name": a["name"], "settings": {"endpoint": endpoint, "api_key": secret}})
                self.ext_api_id_map[a["id"]] = r["id"]
                self.plan.add("external-api", a["name"], f"作成(接続先 {endpoint})")
            except HttpError as e:
                self.plan.add("external-api", a["name"], f"失敗 {e.status}: {e.body[:200]}")
        dst = self.dst_datasets()
        for d in self.load("datasets/index.json", []):
            if d["provider"] != "external":
                continue
            meta = read_json(os.path.join(self.src, d["dir"], "dataset.json"))
            ext = meta.get("external") or {}
            if d["name"] in dst:
                self.dataset_id_map[d["id"]] = dst[d["name"]]["id"]
                self.plan.add("external-dataset", d["name"], "飛ばす(同名あり)")
                continue
            api_id = self.ext_api_id_map.get(ext.get("external_knowledge_api_id"))
            if not api_id and not (not self.apply and ext.get("external_knowledge_api_id") in self.planned):
                self.plan.add("external-dataset", d["name"],
                              f"飛ばす(外部ナレッジ API「{ext.get('external_knowledge_api_name')}」が取り込み先に無い)")
                continue
            if not self.apply:
                self.plan.add("external-dataset", d["name"],
                              f"作る予定(API「{ext.get('external_knowledge_api_name')}」 id={ext.get('external_knowledge_id')})")
                self.planned.add(d["id"])
                continue
            body = {"external_knowledge_api_id": api_id, "external_knowledge_id": ext.get("external_knowledge_id"),
                    "name": d["name"], "description": meta.get("description") or "",
                    "external_retrieval_model": meta.get("retrieval_model")}
            try:
                r = self.c.http.post("/datasets/external", {k: v for k, v in body.items() if v is not None})
                self.dataset_id_map[d["id"]] = r["id"]
                self.plan.add("external-dataset", d["name"], "作成")
            except HttpError as e:
                self.plan.add("external-dataset", d["name"], f"失敗 {e.status}: {e.body[:200]}")

    # ------------------------------------------------------------------ datasets (general)
    def datasets(self):
        src = self.load("datasets/index.json", [])
        api = None
        if self.apply or self.env.get("DIFY_DATASET_API_KEY"):
            url = self.env.get("DIFY_API_URL")
            key = self.env.get("DIFY_DATASET_API_KEY")
            if not (url and key):
                die("datasets の取り込みには dst-env に DIFY_API_URL と DIFY_DATASET_API_KEY が要る")
            api = Http(url, headers={"Authorization": f"Bearer {key}"}, timeout=300)
        dst = {}
        if api:
            page = 1
            while True:
                r = api.get("/datasets", page=page, limit=100)
                for x in r.get("data", []):
                    dst[x["name"]] = x
                if not r.get("has_more"):
                    break
                page += 1
        emb_model, emb_prov = self.env.get("DIFY_EMBEDDING_MODEL"), self.env.get("DIFY_EMBEDDING_PROVIDER")
        rr_model, rr_prov = self.env.get("DIFY_RERANK_MODEL"), self.env.get("DIFY_RERANK_PROVIDER")
        for d in src:
            if d["provider"] == "external":
                continue
            name = d["name"]
            if d.get("runtime_mode") == "rag_pipeline":
                self.plan.add("dataset", name, "飛ばす(ナレッジパイプライン型。rag_pipeline.yml を画面で取り込む)")
                continue
            meta = read_json(os.path.join(self.src, d["dir"], "dataset.json"))
            docs = [x for x in meta["documents"] if x.get("file")]
            nofile = len(meta["documents"]) - len(docs)
            retrieval = meta.get("retrieval_model")
            if isinstance(retrieval, dict) and rr_model and rr_prov:
                retrieval = dict(retrieval)
                retrieval["reranking_model"] = {"reranking_provider_name": rr_prov, "reranking_model_name": rr_model}
            have_docs: set[str] = set()
            ds_id = None
            if name in dst:
                ds_id = dst[name]["id"]
                self.dataset_id_map[d["id"]] = ds_id
                page = 1
                while True:
                    r = api.get(f"/datasets/{ds_id}/documents", page=page, limit=100)
                    have_docs |= {x["name"] for x in r.get("data", [])}
                    if not r.get("has_more"):
                        break
                    page += 1
            todo = [x for x in docs if x["file"]["name"] not in have_docs and x["name"] not in have_docs]
            if not self.apply:
                self.plan.add("dataset", name, ("既存に追加予定" if ds_id else "作る予定")
                              + f"(文書 {len(todo)}/{len(docs)} 件を埋め込み直し"
                              + (f"、原本の無い文書 {nofile} 件は対象外" if nofile else "")
                              + f"、埋め込み {emb_model or meta.get('embedding_model')})")
                self.planned.add(d["id"])
                continue
            if not ds_id:
                perm = meta.get("permission") or "only_me"
                if perm == "partial_members":
                    perm = "only_me"
                body = {"name": name[:40], "description": (meta.get("description") or "")[:400],
                        "indexing_technique": meta.get("indexing_technique") or "high_quality",
                        "permission": perm,
                        "embedding_model": emb_model or meta.get("embedding_model"),
                        "embedding_model_provider": emb_prov or meta.get("embedding_model_provider"),
                        "retrieval_model": retrieval}
                try:
                    r = api.post("/datasets", {k: v for k, v in body.items() if v is not None})
                except HttpError as e:
                    self.plan.add("dataset", name, f"失敗 {e.status}: {e.body[:200]}")
                    continue
                ds_id = r["id"]
                self.dataset_id_map[d["id"]] = ds_id
            ok = fail = 0
            disabled = []
            for doc in todo:
                path = os.path.join(self.src, doc["file"]["path"])
                with open(path, "rb") as f:
                    blob = f.read()
                data = {"indexing_technique": meta.get("indexing_technique") or "high_quality",
                        "doc_form": doc.get("doc_form") or meta.get("chunk_structure") or "text_model",
                        "doc_language": doc.get("doc_language") or "Japanese"}
                if doc.get("process_rule"):
                    data["process_rule"] = doc["process_rule"]
                if emb_model and emb_prov:
                    data["embedding_model"], data["embedding_model_provider"] = emb_model, emb_prov
                body, ctype = multipart({"data": json.dumps(data, ensure_ascii=False)},
                                        {"file": (doc["file"]["name"], blob, doc["file"].get("mime_type")
                                                  or "application/octet-stream")})
                try:
                    _s, _h, resp = api.raw("POST", f"/datasets/{ds_id}/document/create-by-file", body=body,
                                           headers={"Content-Type": ctype})
                    ok += 1
                    if doc.get("enabled") is False:
                        disabled.append(json.loads(resp)["document"]["id"])
                except HttpError as e:
                    fail += 1
                    log(f"    文書「{doc['name']}」失敗 {e.status}: {e.body[:200]}")
                time.sleep(self.args.sleep)
            if disabled:
                api.patch(f"/datasets/{ds_id}/documents/status/disable", {"document_ids": disabled})
            self.plan.add("dataset", name, ("追加" if name in dst else "作成")
                          + f"(文書 {ok} 件を投入" + (f"、失敗 {fail} 件" if fail else "")
                          + "。埋め込みは非同期で進む)")

    # ------------------------------------------------------------------ apps
    def apps(self):
        idx = self.load("apps/index.json", [])
        want = {x.strip() for x in (self.args.apps or "").split(",") if x.strip()}
        existing = {}
        if self.c:
            existing = {a["name"]: a for a in self.c.pages("/apps")}
            if not self.dataset_id_map:
                self.map_datasets_by_name()
            if not self.tool_id_map:
                dst = self.dst_tools()
                for t in self.load("tools/api_tools.json", []):
                    if t["name"] in dst:
                        self.tool_id_map[t["id"]] = dst[t["name"]]
        for a in idx:
            name = a["name"]
            if want and name not in want and a["id"] not in want:
                continue
            files = a.get("files") or {}
            pref = ["published", "draft", "app"] if self.args.app_source == "published" else ["draft", "published", "app"]
            label = next((k for k in pref if k in files), None)
            if not label:
                self.plan.add("app", name, "飛ばす(書き出しに DSL が無い: " + "; ".join(a.get("errors") or []) + ")")
                continue
            if name in existing and not self.args.allow_duplicate:
                self.app_id_map[a["id"]] = existing[name]["id"]
                self.plan.add("app", name, "飛ばす(同名あり)")
                continue
            with open(os.path.join(self.src, files[label]), encoding="utf-8") as f:
                y = f.read()
            notes = []
            for sid, sname in (a.get("dataset_refs") or {}).items():
                nid = self.dataset_id_map.get(sid)
                if nid:
                    y = y.replace(sid, nid)
                elif sid not in self.planned:
                    notes.append(f"ナレッジ「{sname}」が取り込み先に無い")
            for sid, sname in (a.get("api_tool_refs") or {}).items():
                nid = self.tool_id_map.get(sid)
                if nid:
                    y = y.replace(sid, nid)
                elif sid not in self.planned:
                    notes.append(f"ツール「{sname}」が取り込み先に無い")
            y = self.sub(y)
            note = ("(注意: " + "、".join(notes) + "。取り込み後に画面で付け直す)") if notes else ""
            if not self.apply:
                self.plan.add("app", name, f"作る予定({a['mode']}、{label} 版){note}")
                continue
            try:
                r = self.c.http.post("/apps/imports", {"mode": "yaml-content", "yaml_content": y})
                if r.get("status") == "pending":
                    r = self.c.http.post(f"/apps/imports/{r['id']}/confirm", {})
            except HttpError as e:
                j = e.json() or {}
                self.plan.add("app", name, f"失敗 {e.status}: {(j.get('error') or e.body)[:200]}")
                continue
            app_id = r.get("app_id")
            self.app_id_map[a["id"]] = app_id
            extra = []
            if r.get("status") == "completed-with-warnings":
                extra.append(f"警告 {len(r.get('warnings') or [])} 件")
            try:
                dep = self.c.http.get(f"/apps/imports/{app_id}/check-dependencies")
                leaked = (dep or {}).get("leaked_dependencies") or []
                if leaked:
                    extra.append(f"未導入のプラグイン {len(leaked)} 件")
            except HttpError:
                pass
            if self.args.publish and a["mode"] in ("workflow", "advanced-chat") and a.get("has_published_workflow"):
                try:
                    self.c.http.post(f"/apps/{app_id}/workflows/publish", {})
                    extra.append("公開済み")
                except HttpError as e:
                    extra.append(f"公開に失敗 {e.status}(画面で確認)")
            self.plan.add("app", name, "作成" + (f"({'、'.join(extra)})" if extra else "") + note)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dst-env", help="取り込み先の env ファイル(下見でも渡すと取り込み先と突き合わせる)")
    ap.add_argument("--in", dest="src", required=True, help="dify_export.sh の出力ディレクトリ")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True, help="下見(既定)")
    g.add_argument("--apply", action="store_true", help="実際に書き込む")
    ap.add_argument("--what", default="tools,external,apps",
                    help="取り込む物(tools,external,datasets,apps のカンマ区切り。既定 tools,external,apps)")
    ap.add_argument("--apps", default="", help="取り込むアプリの名前か元 id(カンマ区切り。既定は全部)")
    ap.add_argument("--app-source", choices=["published", "draft"], default="published",
                    help="ワークフロー型アプリで使う版(既定 published。無ければ draft)")
    ap.add_argument("--publish", action="store_true", help="元で公開済みだったワークフロー型アプリを取り込み後に公開する")
    ap.add_argument("--replace", action="append", metavar="旧=新",
                    help="DSL・ツール定義・外部ナレッジの接続先の文字列を置き換える(何度でも指定可)")
    ap.add_argument("--allow-duplicate", action="store_true", help="同名のアプリがあっても取り込む")
    ap.add_argument("--tenant", default=None, help="書き出しに複数のワークスペースがあるとき、元の tenant id で選ぶ")
    ap.add_argument("--sleep", type=float, default=0.3, help="文書の投入の間隔(秒)。埋め込みの詰まり防止")
    args = ap.parse_args()
    os.umask(0o077)  # 書き出し・結果のファイルは本人だけが読めるようにする(業務の文書や鍵のハッシュを含むため)
    if not os.path.isfile(os.path.join(args.src, "manifest.json")):
        die(f"{args.src} に manifest.json が無い(dify_export.sh の出力を指定する)")
    if args.apply and not args.dst_env:
        die("--apply には --dst-env が要る")
    env = load_env_file(args.dst_env)
    console = None
    if args.dst_env:
        base = env.get("DIFY_CONSOLE_URL")
        email = env.get("DIFY_ADMIN_EMAIL")
        pw = env.get("DIFY_ADMIN_PASSWORD")
        if not (base and email and pw):
            die("dst-env に DIFY_CONSOLE_URL / DIFY_ADMIN_EMAIL / DIFY_ADMIN_PASSWORD が要る")
        console = Console(base, email, pw)
        try:
            console.login()
            # 注意: /console/api/version は取り込み先から更新確認のため社外へ通信するので呼ばない
            console.pages("/apps")
        except (HttpError, ConnectionError) as e:
            die(f"取り込み先の Dify に届かない/ログインできない: {e}")
        log(f"[dify] 取り込み先 {base} にログインした")
    else:
        log("[dify] --dst-env なし: 書き出しの中身だけで下見する(取り込み先の既存との突き合わせはしない)")
    m = read_json(os.path.join(args.src, "manifest.json"))
    log(f"[dify] 元: Dify {m['source'].get('dify_version')} DSL {m['source'].get('dsl_version')} 件数 {m['counts']}")
    plan = Plan(apply=args.apply)
    imp = Importer(args, env, plan, console)
    what = [x.strip() for x in args.what.split(",") if x.strip()]
    for step in ("tools", "external", "datasets", "apps"):
        if step in what:
            log(f"-- {step}")
            try:
                getattr(imp, step)()
            except HttpError as e:
                plan.add(step, "(全体)", f"失敗 {e.status}: {e.body[:200]}")
    plan.print_summary()
    if args.apply:
        write_json(os.path.join(args.src, "import_result_dify.json"),
                   {"app_id_map": imp.app_id_map, "dataset_id_map": imp.dataset_id_map,
                    "tool_id_map": imp.tool_id_map, "external_api_id_map": imp.ext_api_id_map, "rows": plan.rows})
    else:
        log("下見のみ。書き込むには --apply を付けて再実行する")
    log(f"手作業で再設定する物: {os.path.join(args.src, 'MANUAL.md')}")
    return 1 if any(r[2].startswith("失敗") for r in plan.rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
