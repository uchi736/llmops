#!/usr/bin/env bash
# ============================================================================
# フロント 1 つ分のチームと仮想キーを LiteLLM に作る(冪等: 既にあれば作らない)
#
# いつ   : ゲートウェイを初めて起動した直後 / フロントを 1 つ増やす時
# なぜ   : フロントにマスターキーを渡さず、フロント(部署)単位のチームと用途別のキーで
#          「使える論理名」「上限(rpm/tpm)」「利用記録の属性(caller / dept)」を分けるため
# どうやって(パッケージのルートで):
#   backend/gateway/scripts/bootstrap-keys.sh [フロント名] [出力ファイル]
#     例) backend/gateway/scripts/bootstrap-keys.sh front-a
#         → backend/gateway/secrets/front-a.keys.env(権限 600)にキーを書く。キーの値は画面に出さない
#
# 仕組み : 稼働中の litellm コンテナの中で python を動かし、コンテナが持つ LITELLM_MASTER_KEY で
#          管理 API(/team/new, /key/generate)を呼ぶ。ホストに python・jq は要らない。
#          キーの値はこのスクリプトが乱数で作って登録し、出力ファイルにだけ書く。
#          既存のキーは「手元のファイルの値の SHA-256」と LiteLLM 側の登録(ハッシュ)を照合して確かめる。
#
# 作るもの(既定):
#   チーム <front>            models = 下のキーの論理名の和集合、metadata に front / dept
#   キー   <front>-jobs       最適化ジョブ・オフライン評価・grounding 採点用   tags caller:bench, dept:<dept>
#          <front>-dify       Dify の本番アプリ用(rpm 120 / tpm 200000)      tags caller:dify,  dept:<dept>
#          <front>-dify-eval  Dify の評価用アプリ用(llm-std-stg)             tags caller:bench, dept:<dept>
#   出力ファイルの変数: GATEWAY_API_KEY_JOBS / GATEWAY_API_KEY_DIFY / GATEWAY_API_KEY_DIFY_EVAL
#
# 環境変数(すべて任意):
#   ENV_FILE        この層の .env(既定 <層>/.env)。起動時と同じものを使う
#   DEPT            部署の属性(既定 = フロント名)
#   KEYS            作るキーの種類(既定 "jobs dify dify-eval"。死活監視用は KEYS=probe で、フロント名は monitoring にする)
#   KEY_DURATION    有効期間(既定 90d。"none" で無期限)
#   JOBS_MODELS / DIFY_MODELS / DIFY_EVAL_MODELS          各キーが使える論理名(カンマ区切り)
#   JOBS_RPM_LIMIT / JOBS_TPM_LIMIT / DIFY_RPM_LIMIT / DIFY_TPM_LIMIT /
#   DIFY_EVAL_RPM_LIMIT / DIFY_EVAL_TPM_LIMIT              キーごとの上限("none" で上限なし)
#   TEAM_RPM_LIMIT / TEAM_TPM_LIMIT                        チーム全体の上限(既定なし。新規作成時だけ効く)
#   ALLOWED_ROUTES  キーが通れる経路(既定 openai_routes = 会話・埋め込み・リランク・/models。
#                   /vllm/ などの素通し経路を閉じる。"none" で制限なし)
#   RECREATE=1      LiteLLM 側にキーがあるのに、出力ファイルに一致する値が無い時、そのキーを消して作り直す。
#                   利用側(フロントの .env・Dify の資格情報)の差し替えが要る
#
# 終了コード: 0 = 全部そろった / 1 = 一部失敗(出力ファイルには成功した分だけ書く) / 2 = 引数の誤り /
#             3 = litellm が動いていない・DB 未接続 / 4 = マスターキーで管理 API に入れない
# ============================================================================
set -euo pipefail

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  sed -n '2,/^# =====/p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

LAYER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FRONT="${1:-${FRONT:-front-a}}"
OUT="${2:-$LAYER_DIR/secrets/$FRONT.keys.env}"
ENV_FILE="${ENV_FILE:-$LAYER_DIR/.env}"

if ! [[ "$FRONT" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]]; then
  echo "フロント名は英小文字・数字・ハイフンで指定する(指定値: $FRONT)" >&2
  exit 2
fi
if [ ! -f "$ENV_FILE" ]; then
  echo "この層の .env が見つからない: $ENV_FILE(ENV_FILE で指定できる)" >&2
  exit 2
fi

compose() { docker compose --env-file "$ENV_FILE" -f "$LAYER_DIR/compose.yaml" "$@"; }

if ! compose ps --status running --services 2>/dev/null | grep -qx litellm; then
  echo "litellm が起動していない。先に README「起動」の手順で立ち上げる" >&2
  exit 3
fi

# 出力ファイルは最初から 600 で作る(中身は最後にまとめて置き換える)
umask 077
mkdir -p "$(dirname "$OUT")"
[ -e "$OUT" ] || : > "$OUT"
chmod 600 "$OUT"
TMP="$(mktemp "$OUT.tmp.XXXXXX")"
trap 'rm -f "$TMP"' EXIT

# コンテナへ渡す設定(値に秘密は含まない)
EXEC_ENV=(-e "BK_FRONT=$FRONT")
for v in DEPT KEYS KEY_DURATION JOBS_MODELS DIFY_MODELS DIFY_EVAL_MODELS \
         JOBS_RPM_LIMIT JOBS_TPM_LIMIT DIFY_RPM_LIMIT DIFY_TPM_LIMIT DIFY_EVAL_RPM_LIMIT DIFY_EVAL_TPM_LIMIT \
         TEAM_RPM_LIMIT TEAM_TPM_LIMIT ALLOWED_ROUTES RECREATE; do
  if [ -n "${!v+x}" ]; then EXEC_ENV+=(-e "BK_$v=${!v}"); fi
done

# ---------------------------------------------------------------------------
# コンテナ内で動かす処理。標準入力 = 出力ファイルの現在の中身、標準出力 = 新しい中身、
# 標準エラー = 経過(キーの値は出さない。応答に sk- で始まる文字列があれば伏せる)
# ---------------------------------------------------------------------------
read -r -d '' PY <<'PYEOF' || true
import hashlib, json, os, re, secrets, sys, time, urllib.error, urllib.parse, urllib.request

BASE = "http://127.0.0.1:4000"
HEADER = "# LiteLLM 仮想キー"

def env(name, default=None):
    v = os.environ.get("BK_" + name)
    return default if v is None or v == "" else v

def log(msg):
    print(msg, file=sys.stderr, flush=True)

def redact(s):
    return re.sub(r"sk-[A-Za-z0-9_\-]{4,}", "sk-***", str(s))

FRONT = os.environ["BK_FRONT"]
DEPT = env("DEPT", FRONT)
MASTER = os.environ.get("LITELLM_MASTER_KEY", "")

def limit(name, default):
    v = env(name, default)
    if v is None or v == "none":
        return None
    return int(v)

def model_list(name, default):
    return [m.strip() for m in env(name, default).split(",") if m.strip()]

SPECS = {
    "jobs": dict(var="GATEWAY_API_KEY_JOBS",
                 models=model_list("JOBS_MODELS", "llm-std,llm-std-stg,sys-judge,sys-embed-ruri,sys-rerank"),
                 tags=["caller:bench"], rpm=limit("JOBS_RPM_LIMIT", None), tpm=limit("JOBS_TPM_LIMIT", None),
                 note="最適化ジョブ・オフライン評価・grounding 採点(front/jobs の .env へ)"),
    "dify": dict(var="GATEWAY_API_KEY_DIFY",
                 models=model_list("DIFY_MODELS", "llm-std,sys-embed-ruri,sys-rerank"),
                 tags=["caller:dify"], rpm=limit("DIFY_RPM_LIMIT", "120"), tpm=limit("DIFY_TPM_LIMIT", "200000"),
                 note="Dify の本番アプリ(モデルプロバイダの資格情報へ)"),
    "dify-eval": dict(var="GATEWAY_API_KEY_DIFY_EVAL",
                 models=model_list("DIFY_EVAL_MODELS", "llm-std-stg,sys-embed-ruri,sys-rerank"),
                 tags=["caller:bench"], rpm=limit("DIFY_EVAL_RPM_LIMIT", None), tpm=limit("DIFY_EVAL_TPM_LIMIT", None),
                 note="Dify の評価用アプリ(llm-std-stg 経由。本番の集計から外す)"),
    "probe": dict(var="GATEWAY_API_KEY_PROBE",
                 models=model_list("PROBE_MODELS", "llm-std"),
                 tags=["caller:probe"], rpm=limit("PROBE_RPM_LIMIT", "10"), tpm=limit("PROBE_TPM_LIMIT", "5000"),
                 note="死活監視(backend/monitoring の blackbox exporter。1 分に 1 トークン。caller:probe で集計から外す)"),
}

current = {}
for line in sys.stdin.read().splitlines():
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    current[k.strip()] = v.strip()
result = dict(current)
created, kept, failed = [], [], []

def write_out():
    lines = [f"{HEADER}(フロント {FRONT} 用)。scripts/bootstrap-keys.sh が作成・更新する。権限 600。",
             "# 値を画面・チャット・資料に貼らない。キーの作り直しは README「キーの作り直し」。"]
    for kind, s in SPECS.items():
        lines.append(f"#   {s['var']}: {FRONT}-{kind} … {s['note']}")
    lines.append(f"# 更新: {time.strftime('%Y-%m-%dT%H:%M:%S%z')}")
    for k, v in result.items():
        lines.append(f"{k}={v}")
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()

def call(method, path, body=None, query=None, auth=True):
    url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer " + MASTER
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        return e.code, redact(e.read().decode("utf-8", "replace"))[:500]
    except urllib.error.URLError as e:
        return 0, redact(e.reason)

def main():
    kinds = env("KEYS", "jobs dify dify-eval").replace(",", " ").split()
    unknown = [k for k in kinds if k not in SPECS]
    if unknown:
        log(f"KEYS に知らない種類がある: {unknown}(使えるのは {list(SPECS)})")
        return 2
    duration = env("KEY_DURATION", "90d")
    duration = None if duration == "none" else duration
    routes = env("ALLOWED_ROUTES", "openai_routes")
    routes = None if routes == "none" else [r.strip() for r in routes.split(",") if r.strip()]
    recreate = env("RECREATE", "0") == "1"

    if not MASTER:
        log("コンテナに LITELLM_MASTER_KEY が無い(.env を確かめる)")
        return 4
    if not MASTER.startswith("sk-"):
        log("警告: マスターキーが sk- で始まっていない。LiteLLM の制約に反する(README 注意)")

    # 1) DB につながっているか(起動直後は移行中のことがあるので最大 120 秒待つ)
    for i in range(60):
        code, data = call("GET", "/health/readiness", auth=False)
        if code == 200 and isinstance(data, dict) and data.get("db") == "connected":
            break
        time.sleep(2)
    else:
        log(f"LiteLLM が DB につながっていない(/health/readiness: {code} {data})")
        return 3

    # 2) マスターキーで管理 API に入れるか
    code, data = call("GET", "/key/list", query={"size": 1})
    if code != 200:
        log(f"マスターキーで管理 API に入れない({code})。.env の LITELLM_MASTER_KEY と起動中のコンテナが同じか確かめる")
        return 4

    # 3) チーム
    want_models = sorted({m for k in kinds for m in SPECS[k]["models"]})
    code, teams = call("GET", "/team/list")
    if code != 200:
        log(f"チーム一覧を取れない({code} {teams})")
        return 1
    if isinstance(teams, dict):
        teams = teams.get("teams") or teams.get("data") or []
    team = next((t for t in teams if isinstance(t, dict) and t.get("team_id") == FRONT), None)
    if team is None:
        body = {"team_id": FRONT, "team_alias": FRONT, "models": want_models,
                "metadata": {"front": FRONT, "dept": DEPT, "created_by": "bootstrap-keys.sh"}}
        trpm, ttpm = limit("TEAM_RPM_LIMIT", None), limit("TEAM_TPM_LIMIT", None)
        if trpm:
            body["rpm_limit"] = trpm
        if ttpm:
            body["tpm_limit"] = ttpm
        code, data = call("POST", "/team/new", body)
        if code != 200:
            log(f"チーム {FRONT} を作れない({code} {data})")
            return 1
        log(f"チーム {FRONT}: 作成(models={want_models})")
    else:
        have = team.get("models") or []
        missing = [m for m in want_models if m not in have]
        if have and missing:
            # キーの models はチームの models の範囲でしか持てないため、足りない論理名だけ足す
            code, data = call("POST", "/team/update", {"team_id": FRONT, "models": sorted(set(have) | set(missing))})
            if code != 200:
                log(f"チーム {FRONT} の models に {missing} を足せない({code} {data})")
                return 1
            log(f"チーム {FRONT}: 既存。models に {missing} を追加")
        else:
            log(f"チーム {FRONT}: 既存のため作らない")

    # 4) キー
    for kind in kinds:
        s = SPECS[kind]
        alias, var = f"{FRONT}-{kind}", s["var"]
        code, data = call("GET", "/key/list", query={"key_alias": alias, "return_full_object": "true", "size": 100})
        if code != 200 or not isinstance(data, dict):
            log(f"{alias}: キー一覧を取れない({code} {data})")
            failed.append(alias)
            continue
        keys = [k for k in data.get("keys", []) if isinstance(k, dict) and k.get("key_alias") == alias]
        value = current.get(var)
        if keys:
            digest = hashlib.sha256(value.encode()).hexdigest() if value else None
            match = next((k for k in keys if digest and k.get("token") == digest), None)
            if match is not None:
                extra = []
                if match.get("blocked"):
                    extra.append("遮断中(/key/unblock で戻せる)")
                if match.get("expires"):
                    extra.append(f"期限 {match.get('expires')}")
                log(f"{alias}: 既存のため作らない(手元の値と一致){' / ' + ' / '.join(extra) if extra else ''}")
                kept.append(alias)
                continue
            if not recreate:
                why = "一致しない" if value else "無い"
                log(f"{alias}: LiteLLM に既にあるが、出力ファイルの値が{why}。"
                    f"作り直す時は RECREATE=1 を付けて再実行する(利用側の差し替えが要る)")
                failed.append(alias)
                continue
            code, d = call("POST", "/key/delete", {"key_aliases": [alias]})
            if code != 200:
                log(f"{alias}: 既存キーを消せない({code} {d})")
                failed.append(alias)
                continue
            log(f"{alias}: 既存キーを削除した(RECREATE=1)")
            value = None
        # 手元に値があり LiteLLM 側に無い(DB を作り直した等)時は同じ値で登録し直す=利用側の差し替え不要
        new_value = value if (value and value.startswith("sk-") and not keys) else "sk-" + secrets.token_urlsafe(32)
        body = {"key": new_value, "key_alias": alias, "team_id": FRONT, "models": s["models"],
                "metadata": {"tags": s["tags"] + [f"dept:{DEPT}"], "front": FRONT, "purpose": kind,
                             "created_by": "bootstrap-keys.sh"}}
        if duration:
            body["duration"] = duration
        if routes:
            body["allowed_routes"] = routes
        if s["rpm"]:
            body["rpm_limit"] = s["rpm"]
        if s["tpm"]:
            body["tpm_limit"] = s["tpm"]
        code, d = call("POST", "/key/generate", body)
        if code != 200:
            log(f"{alias}: キーを作れない({code} {d})")
            failed.append(alias)
            continue
        result[var] = new_value
        created.append(alias)
        log(f"{alias}: 作成(models={s['models']}, tags={body['metadata']['tags']}"
            f"{', rpm=' + str(s['rpm']) if s['rpm'] else ''}{', tpm=' + str(s['tpm']) if s['tpm'] else ''}"
            f"{', 期間=' + duration if duration else ', 無期限'})")

    log(f"結果: 作成 {created or 'なし'} / 既存 {kept or 'なし'} / 失敗 {failed or 'なし'}")
    return 1 if failed else 0

rc = 1
try:
    rc = main()
except Exception as e:
    log(f"想定外の失敗: {redact(type(e).__name__)}: {redact(e)}")
    rc = 1
finally:
    write_out()
sys.exit(rc)
PYEOF

set +e
compose exec -T "${EXEC_ENV[@]}" litellm python -c "$PY" < "$OUT" > "$TMP"
rc=$?
set -e

# 成功した分は必ず残す(途中で失敗しても、作成済みのキーの値を失わない)
if [ -s "$TMP" ] && head -n 1 "$TMP" | grep -qF '# LiteLLM 仮想キー'; then
  mv -f "$TMP" "$OUT"
  chmod 600 "$OUT"
  echo "出力ファイル: $OUT(権限 600。変数名だけ表示)" >&2
  grep -oE '^[A-Z0-9_]+=' "$OUT" | sed 's/=$//; s/^/  /' >&2 || true
else
  echo "出力ファイルは更新していない: $OUT" >&2
fi
exit "$rc"
