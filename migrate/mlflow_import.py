#!/usr/bin/env python3
"""mlflow_export.py の書き出しを、別の MLflow のモデル登録簿へ取り込む。

既定は下見(--dry-run)。--apply を付けたときだけ書き込む。

取り込みの手順(登録モデルごと):
  1. 元の run を取り込み先の実験に作り直す(実験名は元と同じ。--experiment-name で 1 つにまとめることも可)。
     params・metrics(全履歴)・tags・成果物を載せ、tag migrate.source_run_id に元の run id を残す。
  2. LoggedModel(source が models:/ の版)を作り直し、成果物を載せる。
  3. 版を元の番号どおりに作る。元に欠番(削除済みの版)があれば、仮の版を作ってすぐ消して番号を合わせる
     (MLflow は削除した版の番号を再利用しないため。--no-preserve-version-numbers で無効)。
     版のタグや source に書かれた元の run id は、新しい run id に書き換える。
  4. 別名(@champion 等)と stage を付け直す。
同じ名前の登録モデルが取り込み先に既にあり版を持っていれば、その登録モデルは飛ばす(二重登録を防ぐ)。
同じ元 run から作った run(tag migrate.source_run_id が一致)が既にあれば作り直さずに使う。

使い方:
  python3 migrate/mlflow_import.py --dst-env migrate/backend-mlflow.env --in migrate/export/mlflow            # 下見
  python3 migrate/mlflow_import.py --dst-env migrate/backend-mlflow.env --in migrate/export/mlflow --apply    # 実行
dst-env の変数: MLFLOW_TRACKING_URI(例 http://127.0.0.1:5000)、認証つきなら
               MLFLOW_TRACKING_USERNAME / MLFLOW_TRACKING_PASSWORD か MLFLOW_TRACKING_TOKEN
注意: 取り込み先の MLflow は成果物の中継(--serve-artifacts、既定で有効)を使う構成であること。
      run の artifact_uri が mlflow-artifacts:/ で始まらない構成には REST で成果物を載せられない。
"""
from __future__ import annotations

import argparse
import mimetypes
import os
import re
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import HttpError, Plan, die, load_env_file, log, read_json, write_json  # noqa: E402
from mlflow_export import make_http  # noqa: E402

RUN_ID_RE = re.compile(r"\b([0-9a-f]{32})\b")
SKIP_RUN_TAGS = {"mlflow.log-model.history"}            # 移行元の成果物の場所を指すので持ち越さない
SKIP_MODEL_TAGS = {"mlflow.modelVersions"}              # 版を作ると取り込み先が自分で付ける


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def artifact_path_of(uri: str) -> str:
    """mlflow-artifacts:/1/abc/artifacts → 1/abc/artifacts(中継 API のパス)"""
    p = urllib.parse.urlparse(uri)
    if p.scheme != "mlflow-artifacts":
        die(f"取り込み先の成果物の置き場が mlflow-artifacts:/ でない({p.scheme}:)。"
            "MLflow を成果物の中継つき(--serve-artifacts、--artifacts-destination)で起動すること")
    return p.path.lstrip("/")


class Importer:
    def __init__(self, http, src: str, plan: Plan, args):
        self.http = http
        self.src = src
        self.plan = plan
        self.args = args
        self.apply = plan.apply
        self.run_map: dict[str, str] = {}
        self.model_map: dict[str, str] = {}
        self.exp_ids: dict[str, str] = {}

    # ------------------------------------------------------------ 共通
    def rewrite(self, s: str) -> str:
        def rep(m):
            return self.run_map.get(m.group(1), m.group(1))
        s = RUN_ID_RE.sub(rep, s)
        for old, new in self.model_map.items():
            s = s.replace(old, new)
        return s

    def experiment_id(self, name: str, tags: dict) -> str | None:
        if name in self.exp_ids:
            return self.exp_ids[name]
        try:
            e = self.http.get("/api/2.0/mlflow/experiments/get-by-name", experiment_name=name)["experiment"]
            if e.get("lifecycle_stage") == "deleted":
                die(f"取り込み先の実験「{name}」が削除済み(ゴミ箱)にある。復元するか --experiment-name で別名にする")
            self.exp_ids[name] = e["experiment_id"]
            return e["experiment_id"]
        except HttpError as err:
            if err.status != 404:
                raise
        if not self.apply:
            return None
        body = {"name": name, "tags": [{"key": k, "value": v} for k, v in tags.items()
                                       if not k.startswith("mlflow.") or k == "mlflow.note.content"]}
        r = self.http.post("/api/2.0/mlflow/experiments/create", body)
        self.exp_ids[name] = r["experiment_id"]
        self.plan.add("experiment", name, "作成")
        return r["experiment_id"]

    def upload_dir(self, local_root: str, artifact_uri: str) -> int:
        base = artifact_path_of(artifact_uri)
        n = 0
        for dirpath, _dirs, files in os.walk(local_root):
            for fn in files:
                lp = os.path.join(dirpath, fn)
                rel = os.path.relpath(lp, local_root).replace(os.sep, "/")
                with open(lp, "rb") as f:
                    data = f.read()
                mime = mimetypes.guess_type(fn)[0] or "application/octet-stream"
                self.http.raw("PUT", "/api/2.0/mlflow-artifacts/artifacts/" + urllib.parse.quote(f"{base}/{rel}"),
                              body=data, headers={"Content-Type": mime})
                n += 1
        return n

    # ------------------------------------------------------------ run
    def find_migrated_run(self, exp_id: str, old: str) -> str | None:
        r = self.http.post("/api/2.0/mlflow/runs/search",
                           {"experiment_ids": [exp_id], "filter": f"tags.`migrate.source_run_id` = '{old}'",
                            "max_results": 1, "run_view_type": "ACTIVE_ONLY"})
        runs = (r or {}).get("runs") or []
        return runs[0]["info"]["run_id"] if runs else None

    def import_run(self, old: str) -> str | None:
        if old in self.run_map:
            return self.run_map[old]
        path = os.path.join(self.src, "runs", old, "run.json")
        if not os.path.exists(path):
            return None
        rec = read_json(path)
        exp_name = self.args.experiment_name or rec["experiment"]["name"]
        exp_id = self.experiment_id(exp_name, rec["experiment"].get("tags", {}))
        if exp_id:
            found = self.find_migrated_run(exp_id, old)
            if found:
                self.run_map[old] = found
                self.plan.add("run", f"{exp_name}/{rec['info'].get('run_name')}", "飛ばす(取り込み済み)")
                return found
        nparams = len(rec["params"])
        nmetric = sum(len(v) for v in rec["metrics_history"].values())
        nfiles = (rec.get("artifacts") or {}).get("files", 0)
        if not self.apply:
            self.run_map[old] = f"<新しい run id: 元 {old[:8]}>"
            self.plan.add("run", f"{exp_name}/{rec['info'].get('run_name')}",
                          f"作る予定(params {nparams}, metrics {nmetric}, 成果物 {nfiles} 件)")
            return self.run_map[old]
        tags = {k: v for k, v in rec["tags"].items() if k not in SKIP_RUN_TAGS}
        tags["migrate.source_run_id"] = old
        tags["migrate.source_experiment"] = rec["experiment"]["name"]
        body = {"experiment_id": exp_id, "run_name": rec["info"].get("run_name") or "",
                "start_time": rec["info"].get("start_time") or int(time.time() * 1000),
                "tags": [{"key": k, "value": v} for k, v in tags.items()]}
        r = self.http.post("/api/2.0/mlflow/runs/create", body)["run"]
        new = r["info"]["run_id"]
        self.run_map[old] = new
        params = [{"key": k, "value": v} for k, v in rec["params"].items()]
        for ch in chunks(params, 100):
            self.http.post("/api/2.0/mlflow/runs/log-batch", {"run_id": new, "params": ch})
        # この run を元にした LoggedModel を先に作る(metrics の model_id を書き換えるため)
        for mid in self.logged_models_of_run(old):
            self.import_logged_model(mid, new, exp_id)
        metrics = []
        for key, hist in rec["metrics_history"].items():
            for h in hist:
                m = {"key": key, "value": h["value"], "timestamp": h.get("timestamp") or 0, "step": h.get("step", 0)}
                if h.get("model_id"):
                    m["model_id"] = self.model_map.get(h["model_id"], h["model_id"])
                for k in ("dataset_name", "dataset_digest"):
                    if h.get(k):
                        m[k] = h[k]
                metrics.append(m)
        for ch in chunks(metrics, 1000):
            self.http.post("/api/2.0/mlflow/runs/log-batch", {"run_id": new, "metrics": ch})
        adir = os.path.join(self.src, "runs", old, "artifacts")
        nup = self.upload_dir(adir, r["info"]["artifact_uri"]) if os.path.isdir(adir) else 0
        status = rec["info"].get("status") or "FINISHED"
        if status not in ("FINISHED", "FAILED", "KILLED"):
            status = "FINISHED"
        self.http.post("/api/2.0/mlflow/runs/update",
                       {"run_id": new, "status": status, "end_time": rec["info"].get("end_time")
                        or int(time.time() * 1000)})
        self.plan.add("run", f"{exp_name}/{rec['info'].get('run_name')}",
                      f"作成(params {nparams}, metrics {len(metrics)}, 成果物 {nup} 件)")
        return new

    # ------------------------------------------------------------ logged model
    def logged_models_of_run(self, old_run: str) -> list[str]:
        root = os.path.join(self.src, "logged_models")
        out = []
        if os.path.isdir(root):
            for mid in sorted(os.listdir(root)):
                p = os.path.join(root, mid, "model.json")
                if os.path.exists(p) and read_json(p)["info"].get("source_run_id") == old_run:
                    out.append(mid)
        return out

    def import_logged_model(self, mid: str, new_run: str | None, exp_id: str | None) -> str:
        if mid in self.model_map:
            return self.model_map[mid]
        rec = read_json(os.path.join(self.src, "logged_models", mid, "model.json"))
        if not self.apply:
            self.model_map[mid] = f"<新しい model id: 元 {mid[:10]}>"
            self.plan.add("logged-model", rec["info"].get("name") or mid, "作る予定")
            return self.model_map[mid]
        if exp_id is None:
            exp_id = self.experiment_id(self.args.experiment_name or rec["experiment"]["name"],
                                        rec["experiment"].get("tags", {}))
        tags = {k: v for k, v in rec["tags"].items() if k not in SKIP_MODEL_TAGS}
        tags["migrate.source_model_id"] = mid
        body = {"experiment_id": exp_id, "name": rec["info"].get("name") or "model",
                "model_type": rec["info"].get("model_type") or "",
                "params": [{"key": k, "value": v} for k, v in rec["params"].items()],
                "tags": [{"key": k, "value": v} for k, v in tags.items()]}
        if new_run:
            body["source_run_id"] = new_run
        r = self.http.post("/api/2.0/mlflow/logged-models", body)["model"]
        new = r["info"]["model_id"]
        self.model_map[mid] = new
        adir = os.path.join(self.src, "logged_models", mid, "artifacts")
        nup = self.upload_dir(adir, r["info"]["artifact_uri"]) if os.path.isdir(adir) else 0
        self.http.patch(f"/api/2.0/mlflow/logged-models/{new}", {"model_id": new, "status": "LOGGED_MODEL_READY"})
        self.plan.add("logged-model", rec["info"].get("name") or mid, f"作成(成果物 {nup} 件)")
        return new

    # ------------------------------------------------------------ registered model
    def registered_model(self, m: dict):
        name = m["name"]
        exists = None
        try:
            exists = self.http.get("/api/2.0/mlflow/registered-models/get", name=name)["registered_model"]
        except HttpError as err:
            if err.status != 404:
                raise
        if exists:
            have = self.http.get("/api/2.0/mlflow/model-versions/search", filter=f"name='{name}'",
                                 max_results=1).get("model_versions") or []
            if have:
                self.plan.add("registered-model", name, "飛ばす(同名で版のある登録モデルが既にある)")
                return
        # 先に run と LoggedModel を作る
        for v in m["versions"]:
            if v.get("run_id"):
                self.import_run(v["run_id"])
            for val in (v.get("tags") or {}).values():
                for rid in RUN_ID_RE.findall(str(val)):
                    self.import_run(rid)
            if v.get("model_id"):
                lm_path = os.path.join(self.src, "logged_models", v["model_id"], "model.json")
                if os.path.exists(lm_path):
                    src_run = read_json(lm_path)["info"].get("source_run_id")
                    self.import_logged_model(v["model_id"], self.run_map.get(src_run), None)
        if not self.apply:
            vers = [int(v["version"]) for v in m["versions"]]
            gaps = sorted(set(range(1, max(vers) + 1)) - set(vers)) if vers else []
            self.plan.add("registered-model", name,
                          f"作る予定(版 {len(vers)} 件"
                          + (f"、欠番 {gaps} は仮の版で番号合わせ" if gaps and not self.args.no_preserve_version_numbers
                             else "")
                          + f"、別名 {[a['alias'] + '=v' + str(a['version']) for a in m.get('aliases') or []]})")
            return
        if not exists:
            self.http.post("/api/2.0/mlflow/registered-models/create",
                           {"name": name, "description": m.get("description") or "",
                            "tags": [{"key": k, "value": v} for k, v in (m.get("tags") or {}).items()]})
        version_map = {}
        expected = 1
        for v in m["versions"]:
            want = int(v["version"])
            src = self.rewrite(v["source"])
            run_id = self.run_map.get(v.get("run_id") or "", "")
            while not self.args.no_preserve_version_numbers and expected < want:
                ph = self.http.post("/api/2.0/mlflow/model-versions/create",
                                    {"name": name, "source": src, "run_id": run_id,
                                     "description": "migrate: 版番号合わせの仮の版(すぐ削除)",
                                     **({"model_id": self.model_map[v["model_id"]]} if v.get("model_id") else {})}
                                    )["model_version"]
                self.http.delete("/api/2.0/mlflow/model-versions/delete", {"name": name, "version": ph["version"]})
                expected = int(ph["version"]) + 1
            body = {"name": name, "source": src, "run_id": run_id, "description": v.get("description") or "",
                    "tags": [{"key": k, "value": self.rewrite(str(val))} for k, val in (v.get("tags") or {}).items()]}
            if v.get("run_link"):
                body["run_link"] = v["run_link"]
            if v.get("model_id"):
                body["model_id"] = self.model_map.get(v["model_id"], v["model_id"])
            mv = self.http.post("/api/2.0/mlflow/model-versions/create", body)["model_version"]
            got = int(mv["version"])
            version_map[want] = got
            expected = got + 1
            if got != want:
                self.plan.add("model-version", f"{name} v{want}", f"作成(注意: 取り込み先では v{got})")
            else:
                self.plan.add("model-version", f"{name} v{want}", "作成")
            stage = v.get("current_stage")
            if stage and stage not in ("None", ""):
                self.http.post("/api/2.0/mlflow/model-versions/transition-stage",
                               {"name": name, "version": str(got), "stage": stage,
                                "archive_existing_versions": False})
        for a in m.get("aliases") or []:
            ver = version_map.get(int(a["version"]))
            if ver is None:
                self.plan.add("alias", f"{name}@{a['alias']}", "失敗(対応する版が無い)")
                continue
            self.http.post("/api/2.0/mlflow/registered-models/alias",
                           {"name": name, "alias": a["alias"], "version": str(ver)})
            self.plan.add("alias", f"{name}@{a['alias']}", f"作成(v{ver})")
        self.plan.add("registered-model", name, f"作成(版 {len(version_map)} 件)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dst-env", help="取り込み先の env ファイル(MLFLOW_TRACKING_URI 等)")
    ap.add_argument("--tracking-uri", help="MLFLOW_TRACKING_URI の上書き")
    ap.add_argument("--in", dest="src", required=True, help="mlflow_export.py の出力ディレクトリ")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True, help="下見(既定)")
    g.add_argument("--apply", action="store_true", help="実際に書き込む")
    ap.add_argument("--models", default="", help="取り込む登録モデル名(カンマ区切り。既定は全部)")
    ap.add_argument("--experiment-name", default=None,
                    help="作り直す run を入れる実験名(既定: 元の実験と同じ名前の実験を取り込み先に作る)")
    ap.add_argument("--no-preserve-version-numbers", action="store_true",
                    help="欠番を詰めて版を作る(既定は仮の版を作って消し、元の番号に合わせる)")
    args = ap.parse_args()
    os.umask(0o077)  # 書き出し・結果のファイルは本人だけが読めるようにする(業務の文書や鍵のハッシュを含むため)
    if not os.path.isfile(os.path.join(args.src, "manifest.json")):
        die(f"{args.src} に manifest.json が無い(mlflow_export.py の出力を指定する)")
    env = load_env_file(args.dst_env)
    if not (args.dst_env or args.tracking_uri):
        die("--dst-env か --tracking-uri で取り込み先を指定する(下見でも取り込み先の既存と突き合わせる)")
    http = make_http(env, args.tracking_uri)
    try:
        http.get("/api/2.0/mlflow/experiments/search", max_results=1)
    except Exception as e:  # noqa: BLE001
        die(f"取り込み先の MLflow に届かない: {e}")
    manifest = read_json(os.path.join(args.src, "manifest.json"))
    log(f"[mlflow] 取り込み先 {http.base} / 元の件数 {manifest['counts']}")
    plan = Plan(apply=args.apply)
    imp = Importer(http, args.src, plan, args)
    reg = read_json(os.path.join(args.src, "registered_models.json"))
    want = {m.strip() for m in args.models.split(",") if m.strip()}
    for m in reg:
        if want and m["name"] not in want:
            continue
        log(f"-- {m['name']}")
        try:
            imp.registered_model(m)
        except HttpError as e:
            plan.add("registered-model", m["name"], f"失敗 {e.status}: {e.body[:200]}")
    plan.print_summary()
    if args.apply:
        write_json(os.path.join(args.src, "import_result_mlflow.json"),
                   {"run_id_map": imp.run_map, "logged_model_id_map": imp.model_map, "rows": plan.rows})
        log(f"run id の対応表: {os.path.join(args.src, 'import_result_mlflow.json')}")
    else:
        log("下見のみ。書き込むには --apply を付けて再実行する")
    return 1 if any(r[2].startswith("失敗") for r in plan.rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
