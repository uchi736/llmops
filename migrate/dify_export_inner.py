"""dify-api コンテナの中で動かす書き出し処理(dify_export.sh が docker exec で流し込む)。

読み取り専用の処理だけを行う:
  - DB の接続はすべて default_transaction_read_only=on にする(書き込みが紛れ込んでも DB が拒否する)。
    commit は一度もしない(最後に rollback して閉じる)。
  - ファイルの保存先(storage)は読むだけ。コンテナの中には何も書かない(結果は標準出力へ tar で流す)。
  - Redis・プラグインデーモンには書かない(依存プラグインの一覧を読むだけ)。

標準出力 = tar の本体。ログはすべて標準エラーへ出す(Dify のログが tar に混ざらないよう、起動前に差し替える)。
鍵(モデル・ツール・外部ナレッジ API の資格情報、アプリの API キー)は書き出さない。
"""
from __future__ import annotations

import os
import sys

# ---- 標準出力を tar 専用にし、それ以外の出力(print やログ)は標準エラーへ回す ----
_TAR_FD = os.dup(1)
os.dup2(2, 1)
sys.stdout = sys.stderr

import argparse  # noqa: E402
import datetime  # noqa: E402
import decimal  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import tarfile  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--app-source", choices=["both", "draft", "published"], default="both",
                help="ワークフロー型アプリを下書き(draft)・公開版(published)のどちらで書き出すか")
ap.add_argument("--no-documents", action="store_true", help="ナレッジの文書の原本を書き出さない")
ap.add_argument("--no-segments", action="store_true", help="ナレッジのチャンク(segments)を書き出さない")
ap.add_argument("--tenant", default=None, help="ワークスペース(tenant)の id で絞る")
args = ap.parse_args()

os.chdir("/app/api")
sys.path.insert(0, "/app/api")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def jsonable(o):
    if isinstance(o, (datetime.datetime, datetime.date)):
        return o.isoformat()
    if isinstance(o, uuid.UUID):
        return str(o)
    if isinstance(o, decimal.Decimal):
        return float(o)
    if isinstance(o, bytes):
        return None
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [jsonable(v) for v in o]
    if hasattr(o, "value") and not isinstance(o, (str, int, float, bool)):
        return jsonable(o.value)
    return o


def maybe_json(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except (ValueError, TypeError):
            return v
    return v


def safe_name(s: str, limit: int = 80) -> str:
    s = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", str(s)).strip() or "_"
    return s[:limit]


tar = tarfile.open(fileobj=os.fdopen(_TAR_FD, "wb", buffering=0), mode="w|")


def add_bytes(path: str, data: bytes) -> None:
    ti = tarfile.TarInfo(path)
    ti.size = len(data)
    ti.mtime = int(time.time())
    ti.mode = 0o644
    tar.addfile(ti, io.BytesIO(data))


def add_json(path: str, obj) -> None:
    add_bytes(path, (json.dumps(jsonable(obj), ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


t0 = time.time()
log("[dify] Flask のアプリ文脈を作る(読み取り専用)")
from app_factory import create_app  # noqa: E402

_socketio_app, flask_app = create_app()
import logging  # noqa: E402

# Dify の INFO ログ(プラグインデーモンへの HTTP 等)は量が多いので警告以上だけにする
logging.getLogger().setLevel(logging.WARNING)
for _n in ("httpx", "httpcore", "urllib3"):
    logging.getLogger(_n).setLevel(logging.WARNING)

with flask_app.app_context():
    import yaml
    from sqlalchemy import event, select, text
    from sqlalchemy.orm import Session

    from configs import dify_config
    from constants.dsl_version import CURRENT_APP_DSL_VERSION
    from extensions.ext_database import db
    from extensions.ext_storage import storage
    from models import App

    # ---- 読み取り専用の歯止め: 以降に作る DB 接続はすべて読み取り専用トランザクションになる ----
    @event.listens_for(db.engine, "connect")
    def _read_only(dbapi_conn, _rec):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("SET default_transaction_read_only = on")
        cur.close()
        dbapi_conn.commit()  # 設定(SET)だけを確定させる。データには触れない

    db.engine.dispose()  # 既にある接続を捨て、上の設定つきで張り直させる
    session = Session(db.engine, expire_on_commit=False, autoflush=False)
    ro = session.execute(text("SHOW default_transaction_read_only")).scalar()
    if ro != "on":
        log("[中止] 読み取り専用にできなかった")
        raise SystemExit(3)
    db.session.execute(text("SELECT 1"))
    if db.session.execute(text("SHOW default_transaction_read_only")).scalar() != "on":
        log("[中止] db.session を読み取り専用にできなかった")
        raise SystemExit(3)
    log("[dify] DB 接続は読み取り専用(default_transaction_read_only=on)")

    from services.app_dsl_service import AppDslService

    def q(sql: str, **params):
        return [dict(r._mapping) for r in session.execute(text(sql), params)]

    tenants = q("select id, name from tenants order by created_at")
    if args.tenant:
        tenants = [t for t in tenants if str(t["id"]) == args.tenant]
    counts = {"tenants": len(tenants), "apps": 0, "app_dsl_files": 0, "app_export_failed": 0, "datasets": 0,
              "documents": 0, "document_files": 0, "document_file_bytes": 0, "document_files_missing": 0,
              "segments": 0, "child_chunks": 0, "rag_pipelines": 0, "api_tools": 0, "workflow_tools": 0,
              "mcp_tools": 0, "external_knowledge_apis": 0}
    manual: list[str] = []

    for t in tenants:
        tid = str(t["id"])
        tdir = f"tenants/{tid}"
        all_dataset_ids = {str(r["id"]): r["name"] for r in q("select id, name from datasets where tenant_id=:t", t=tid)}
        api_tools = q("select id, name, schema, schema_type_str, description, icon, privacy_policy, custom_disclaimer, "
                      "credentials_str from tool_api_providers where tenant_id=:t order by created_at", t=tid)
        api_tool_ids = {str(r["id"]): r["name"] for r in api_tools}

        # ------------------------------------------------------------------ apps
        apps_index = []
        secret_env_apps: dict[str, set] = {}
        apps = session.scalars(select(App).where(App.tenant_id == tid).order_by(App.created_at)).all()
        tracing = {str(r["app_id"]): r for r in q(
            "select app_id, tracing_provider, is_active, tracing_config from trace_app_config")}
        for app in apps:
            mode = app.mode.value if hasattr(app.mode, "value") else str(app.mode)
            sources = []
            if mode in ("workflow", "advanced-chat"):
                if args.app_source in ("both", "draft"):
                    sources.append(("draft", None))
                if args.app_source in ("both", "published") and app.workflow_id:
                    sources.append(("published", app.workflow_id))
            else:
                sources.append(("app", None))
            files = {}
            refs_ds, refs_tools = set(), set()
            errors = []
            for label, wf_id in sources:
                try:
                    y = AppDslService.export_dsl(app_model=app, session=session, include_secret=False,
                                                 workflow_id=wf_id)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{label}: {type(e).__name__}: {e}")
                    continue
                data = yaml.safe_load(y)
                changed = False
                # 知識検索ノードの dataset_ids は tenant 依存の暗号(AES、鍵=tenant id の SHA-256)で書き出される。
                # 取り込み先は別 tenant なので復号できず黙って外れる。ここで平文の UUID に戻しておき、
                # 取り込み時に取り込み先の dataset id へ置き換える(dify_import.py)。
                for node in ((data.get("workflow") or {}).get("graph") or {}).get("nodes") or []:
                    nd = node.get("data") or {}
                    if nd.get("type") == "knowledge-retrieval" and nd.get("dataset_ids"):
                        plain = []
                        for enc in nd["dataset_ids"]:
                            p = AppDslService.decrypt_dataset_id(encrypted_data=enc, tenant_id=tid)
                            plain.append(p or enc)
                        if plain != nd["dataset_ids"]:
                            nd["dataset_ids"] = plain
                            changed = True
                if changed:
                    y = yaml.dump(data, allow_unicode=True)
                for ev in (data.get("workflow") or {}).get("environment_variables") or []:
                    if ev.get("value_type") == "secret":
                        secret_env_apps.setdefault(app.name, set()).add(ev.get("name"))
                refs_ds |= {i for i in all_dataset_ids if i in y}
                refs_tools |= {i for i in api_tool_ids if i in y}
                fname = f"{tdir}/apps/{app.id}.{label}.yml"
                add_bytes(fname, y.encode("utf-8"))
                files[label] = fname
                counts["app_dsl_files"] += 1
            if errors:
                counts["app_export_failed"] += 1
                manual.append(f"アプリ「{app.name}」({mode})の書き出しに失敗: {'; '.join(errors)[:300]}")
            tr = tracing.get(str(app.id))
            tr_info = None
            if tr:
                cfg = maybe_json(tr.get("tracing_config")) or {}
                tr_info = {"provider": tr.get("tracing_provider"), "is_active": tr.get("is_active"),
                           "host": cfg.get("host") if isinstance(cfg, dict) else None}
            apps_index.append({
                "id": str(app.id), "name": app.name, "mode": mode, "description": app.description,
                "enable_site": app.enable_site, "enable_api": app.enable_api,
                "has_published_workflow": bool(app.workflow_id), "files": files, "errors": errors,
                "dataset_refs": {i: all_dataset_ids[i] for i in sorted(refs_ds)},
                "api_tool_refs": {i: api_tool_ids[i] for i in sorted(refs_tools)},
                "tracing": tr_info,
            })
            counts["apps"] += 1
        add_json(f"{tdir}/apps/index.json", apps_index)
        if secret_env_apps:
            manual.append("ワークフローの環境変数のうち秘密の型(secret)の値は DSL に入らない(空で取り込まれる)。"
                          "取り込み後にアプリの『環境変数』で入れ直す: "
                          + "; ".join(f"{k}({', '.join(sorted(v))})" for k, v in secret_env_apps.items()))
        n_trace = sum(1 for a in apps_index if a["tracing"])
        if n_trace:
            manual.append(f"アプリの観測(Langfuse 等のトレース連携)の設定 {n_trace} 件は鍵ごと暗号化されて DSL に入らない。"
                          "取り込み先のアプリの『監視』画面で、取り込み先の Langfuse の鍵を入れて設定し直す")

        # ------------------------------------------------------------------ tools
        tools_out = []
        for r in api_tools:
            cred = maybe_json(r.get("credentials_str")) or {}
            labels = [x["label_name"] for x in q("select label_name from tool_label_bindings where tool_id=:i",
                                                 i=str(r["id"]))]
            tools_out.append({
                "id": str(r["id"]), "name": r["name"], "schema_type": r["schema_type_str"], "schema": r["schema"],
                "description": r.get("description"), "icon": maybe_json(r.get("icon")),
                "privacy_policy": r.get("privacy_policy"), "custom_disclaimer": r.get("custom_disclaimer"),
                "labels": labels,
                # 鍵の値(api_key_value)は書き出さない。認証の型とヘッダ名だけ残す
                "credentials_template": {k: cred.get(k) for k in ("auth_type", "api_key_header",
                                                                  "api_key_header_prefix") if k in cred},
                "needs_secret": bool(cred.get("api_key_value")),
            })
        add_json(f"{tdir}/tools/api_tools.json", tools_out)
        counts["api_tools"] += len(tools_out)
        wf_tools = q("select id, name, label, app_id, description, parameter_configuration, privacy_policy, version "
                     "from tool_workflow_providers where tenant_id=:t", t=tid)
        add_json(f"{tdir}/tools/workflow_tools.json", [dict(r, parameter_configuration=maybe_json(
            r.get("parameter_configuration"))) for r in wf_tools])
        counts["workflow_tools"] += len(wf_tools)
        mcp = q("select id, name, server_identifier from tool_mcp_providers where tenant_id=:t", t=tid)
        add_json(f"{tdir}/tools/mcp_tools.json", mcp)
        counts["mcp_tools"] += len(mcp)
        if wf_tools:
            manual.append(f"ワークフローをツールとして公開した物 {len(wf_tools)} 件は、元のアプリを取り込んで公開した後に"
                          f"画面で公開し直す: {', '.join(r['name'] for r in wf_tools)}")
        if mcp:
            manual.append(f"MCP ツール {len(mcp)} 件は接続先 URL と認証が暗号化されているため画面で登録し直す")

        # ------------------------------------------------------------------ external knowledge apis
        ext_apis = q("select id, name, description, settings from external_knowledge_apis where tenant_id=:t", t=tid)
        ext_out = []
        for r in ext_apis:
            s = maybe_json(r.get("settings")) or {}
            ext_out.append({"id": str(r["id"]), "name": r["name"], "description": r.get("description"),
                            "endpoint": s.get("endpoint") if isinstance(s, dict) else None,
                            "needs_api_key": bool(isinstance(s, dict) and s.get("api_key"))})
        add_json(f"{tdir}/external_knowledge_apis.json", ext_out)
        counts["external_knowledge_apis"] += len(ext_out)

        # ------------------------------------------------------------------ datasets
        ds_rows = q("select id, name, description, provider, permission, data_source_type, indexing_technique, "
                    "embedding_model, embedding_model_provider, retrieval_model, built_in_field_enabled, "
                    "icon_info, runtime_mode, pipeline_id, chunk_structure, enable_api, is_multimodal, "
                    "summary_index_setting from datasets where tenant_id=:t order by created_at", t=tid)
        ds_index = []
        for ds in ds_rows:
            did = str(ds["id"])
            ddir = f"{tdir}/datasets/{did}"
            rules = {str(r["id"]): {"mode": r["mode"], "rules": maybe_json(r["rules"])} for r in q(
                "select id, mode, rules from dataset_process_rules where dataset_id=:d order by created_at", d=did)}
            latest_rule = list(rules.values())[-1] if rules else None
            meta_fields = q("select name, type from dataset_metadatas where dataset_id=:d", d=did)
            ext = None
            if ds["provider"] == "external":
                b = q("select external_knowledge_api_id, external_knowledge_id from external_knowledge_bindings "
                      "where dataset_id=:d", d=did)
                if b:
                    api = next((a for a in ext_out if a["id"] == str(b[0]["external_knowledge_api_id"])), None)
                    ext = {"external_knowledge_api_name": api["name"] if api else None,
                           "external_knowledge_api_id": str(b[0]["external_knowledge_api_id"]),
                           "external_knowledge_id": b[0]["external_knowledge_id"]}
            docs_out = []
            docs = q("select id, name, position, data_source_type, data_source_info, dataset_process_rule_id, "
                     "doc_form, doc_language, enabled, archived, indexing_status, word_count, tokens, doc_type, "
                     "doc_metadata, created_from from documents where dataset_id=:d order by position", d=did)
            for d in docs:
                info = maybe_json(d.get("data_source_info")) or {}
                fid = None
                if isinstance(info, dict):
                    fid = info.get("upload_file_id") or info.get("related_id")
                rec = {k: d.get(k) for k in ("id", "name", "position", "data_source_type", "doc_form", "doc_language",
                                             "enabled", "archived", "indexing_status", "word_count", "tokens",
                                             "doc_type", "created_from")}
                rec["doc_metadata"] = maybe_json(d.get("doc_metadata"))
                rec["process_rule"] = rules.get(str(d.get("dataset_process_rule_id"))) or latest_rule
                if fid and not args.no_documents:
                    uf = q("select id, key, name, size, extension, mime_type, hash from upload_files where id=:i",
                           i=str(fid))
                    if uf:
                        uf = uf[0]
                        try:
                            blob = storage.load_once(uf["key"])
                            path = f"{ddir}/files/{d['id']}/{safe_name(uf['name'], 120)}"
                            add_bytes(path, blob)
                            rec["file"] = {"path": path, "name": uf["name"], "size": len(blob),
                                           "extension": uf["extension"], "mime_type": uf["mime_type"],
                                           "hash": uf.get("hash")}
                            counts["document_files"] += 1
                            counts["document_file_bytes"] += len(blob)
                        except Exception as e:  # noqa: BLE001
                            rec["file_error"] = f"{type(e).__name__}"
                            counts["document_files_missing"] += 1
                    else:
                        rec["file_error"] = "upload_files に行が無い"
                        counts["document_files_missing"] += 1
                elif not fid:
                    rec["file_error"] = f"原本ファイルを持たない文書(data_source_type={d.get('data_source_type')})"
                docs_out.append(rec)
            counts["documents"] += len(docs_out)
            if not args.no_segments and docs:
                buf = io.StringIO()
                n = 0
                for s in q("select document_id, position, content, answer, keywords, enabled, word_count, tokens "
                           "from document_segments where dataset_id=:d order by document_id, position", d=did):
                    s["keywords"] = maybe_json(s.get("keywords"))
                    buf.write(json.dumps(jsonable(s), ensure_ascii=False) + "\n")
                    n += 1
                add_bytes(f"{ddir}/segments.jsonl", buf.getvalue().encode("utf-8"))
                counts["segments"] += n
                buf = io.StringIO()
                n = 0
                for c in q("select document_id, segment_id, position, content from child_chunks where dataset_id=:d "
                           "order by document_id, segment_id, position", d=did):
                    buf.write(json.dumps(jsonable(c), ensure_ascii=False) + "\n")
                    n += 1
                if n:
                    add_bytes(f"{ddir}/child_chunks.jsonl", buf.getvalue().encode("utf-8"))
                counts["child_chunks"] += n
            pipeline_file = None
            if ds.get("runtime_mode") == "rag_pipeline" and ds.get("pipeline_id"):
                try:
                    from models.dataset import Pipeline
                    from services.rag_pipeline.rag_pipeline_dsl_service import RagPipelineDslService
                    pipeline = session.get(Pipeline, str(ds["pipeline_id"]))
                    if pipeline:
                        y = RagPipelineDslService(session).export_rag_pipeline_dsl(pipeline, include_secret=False)
                        pipeline_file = f"{ddir}/rag_pipeline.yml"
                        add_bytes(pipeline_file, y.encode("utf-8"))
                        counts["rag_pipelines"] += 1
                except Exception as e:  # noqa: BLE001
                    manual.append(f"ナレッジ「{ds['name']}」のナレッジパイプラインの書き出しに失敗: {type(e).__name__}: {e}")
            meta = {k: ds.get(k) for k in ds}
            meta.update({"id": did, "process_rules": list(rules.values()), "metadata_fields": meta_fields,
                         "external": ext, "rag_pipeline_file": pipeline_file, "documents": docs_out,
                         "retrieval_model": maybe_json(ds.get("retrieval_model")),
                         "icon_info": maybe_json(ds.get("icon_info")),
                         "summary_index_setting": maybe_json(ds.get("summary_index_setting"))})
            add_json(f"{ddir}/dataset.json", meta)
            ds_index.append({"id": did, "name": ds["name"], "provider": ds["provider"],
                             "runtime_mode": ds.get("runtime_mode"), "indexing_technique": ds.get("indexing_technique"),
                             "documents": len(docs_out), "dir": ddir})
            counts["datasets"] += 1
        add_json(f"{tdir}/datasets/index.json", ds_index)
        add_json(f"{tdir}/tenant.json", {"id": tid, "name": t["name"]})

    manual += [
        "モデルプロバイダ(プラグイン)とその資格情報は移らない。取り込み先で同じプラグインを入れ、"
        "同じモデル名(例: ゲートウェイの論理名)で登録してからアプリを取り込む(DSL の dependencies に必要なプラグインが載る)",
        "カスタムツールの鍵(API キー)・外部ナレッジ API の鍵は書き出していない。取り込み時に env で渡すか画面で入れる",
        "アプリの API キー(app-...)とナレッジの API キー(dataset-...)は移らない。取り込み先で発行し直し、"
        "呼び出し側(ジョブ・評価の受け口)の設定を差し替える",
        "ナレッジは埋め込み直しが要る(ベクトルは移さない)。原本ファイルと処理ルールから取り込み先で作り直す",
        "ナレッジパイプライン型のナレッジは rag_pipeline.yml を取り込み先の画面(ナレッジ → パイプラインから作成 → DSL を取り込む)で読み込み、"
        "原本ファイルを流し直す",
        "メンバー・ワークスペース設定・Web アプリのアクセス制御・会話履歴・ログ・注釈(annotation)は移らない",
    ]
    session.rollback()
    session.close()
    add_json("manifest.json", {
        "kind": "dify-export", "exported_at": datetime.datetime.now().astimezone().isoformat(),
        "source": {"dify_version": dify_config.project.version, "dsl_version": CURRENT_APP_DSL_VERSION,
                   "app_source": args.app_source},
        "counts": counts, "tenants": [{"id": str(t["id"]), "name": t["name"]} for t in tenants],
    })
    add_bytes("MANUAL.md", ("# Dify: 手作業で再設定する物\n\n" + "".join(f"- {m}\n" for m in manual)).encode("utf-8"))
    tar.close()
    log("[dify] 書き出し完了")
    log(f"[dify] 所要 {time.time() - t0:.1f} 秒")
