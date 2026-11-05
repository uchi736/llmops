#!/usr/bin/env bash
# litellm_db_export.sh の dump を、取り込み先の LiteLLM 専用 postgres(backend/gateway の litellm-db)へ pg_restore する。
#
# いつ: backend/gateway を新しく立てたとき。LiteLLM 本体を最初に起動する「前」に流すのが基本
#       (LiteLLM は起動時に表を作るため。作った後なら --clean で置き換える。取り込み先で作ったキー・チームは消える)。
# なぜ: 仮想キー・チーム・予算・利用額を引き継ぎ、利用者に配った鍵(sk-...)をそのまま使い続けるため。
# どうやって: 取り込み先の postgres コンテナの中で pg_restore を動かし、dump を標準入力から渡す。
#       既定は下見(--dry-run): dump の中身の数と取り込み先の状態を表示するだけで書き込まない。
#
# 使い方(取り込み先の指定は 2 通り):
#   A) compose のサービスで指定:
#      migrate/litellm_db_import.sh --in migrate/export/litellm \
#        --compose-file backend/gateway/compose.yaml [--env-file backend/gateway/.env] [--project-name <名前>] \
#        [--service litellm-db] [--apply] [--clean] [--force]
#   B) コンテナ名で指定:  migrate/litellm_db_import.sh --in migrate/export/litellm --container <名前> [--apply]
#   --db / --db-user: 取り込み先の DB 名・ユーザー(既定はコンテナの POSTGRES_DB / POSTGRES_USER)
#   --clean: 取り込み先に表が既にあるとき、dump に含まれる物を消してから入れ直す。
#            取り込み先で作ったキー・チーム(scripts/stack.sh keys で作った物など)は消える。
#            取り込み後に LiteLLM を起動し、scripts/stack.sh keys <フロント名> を再実行する(手元の値で登録し直される)
#   --force: 取り込み先の DB に他の接続(LiteLLM 本体など)があっても進める(既定は止まる)
#
# 注意: 取り込み先の LITELLM_SALT_KEY は読み取り元と同じ値にする。違うと DB に暗号化して保存された値
#       (画面で登録したモデルの API キー・資格情報など)が復号できない。仮想キーはハッシュ保存なので影響しない。
#       LITELLM_MASTER_KEY は新しい値でよい(仮想キーとは別物)。
set -euo pipefail
umask 077  # 書き出しは業務の文書・鍵のハッシュを含むので本人だけが読めるようにする
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

IN=""; CONTAINER=""; COMPOSE_FILE=""; ENV_FILE=""; PROJECT=""; SERVICE="litellm-db"
DB=""; DBUSER=""; APPLY=0; CLEAN=0; FORCE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --in) IN="$2"; shift 2 ;;
    --container) CONTAINER="$2"; shift 2 ;;
    --compose-file) COMPOSE_FILE="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    --project-name) PROJECT="$2"; shift 2 ;;
    --service) SERVICE="$2"; shift 2 ;;
    --db) DB="$2"; shift 2 ;;
    --db-user) DBUSER="$2"; shift 2 ;;
    --apply) APPLY=1; shift ;;
    --dry-run) APPLY=0; shift ;;
    --clean) CLEAN=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "不明な引数: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$IN" && -f "$IN/litellm.dump" ]] || { echo "--in に litellm_db_export.sh の出力(litellm.dump のある所)を指定する" >&2; exit 2; }
[[ -n "$CONTAINER" || -n "$COMPOSE_FILE" ]] || { echo "--container か --compose-file で取り込み先を指定する" >&2; exit 2; }

in_db() {  # in_db <sh の本体> [引数...]  標準入力はそのまま渡す
  local envs=(-e "MIGRATE_DBUSER=$DBUSER" -e "MIGRATE_DB=$DB")
  local body='U="${MIGRATE_DBUSER:-$POSTGRES_USER}"; D="${MIGRATE_DB:-$POSTGRES_DB}"; '"$1"
  if [[ -n "$CONTAINER" ]]; then
    docker exec -i "${envs[@]}" "$CONTAINER" sh -c "$body" sh "${@:2}"
  else
    local cargs=(-f "$COMPOSE_FILE")
    [[ -n "$ENV_FILE" ]] && cargs+=(--env-file "$ENV_FILE")
    [[ -n "$PROJECT" ]] && cargs+=(-p "$PROJECT")
    docker compose "${cargs[@]}" exec -T "${envs[@]}" "$SERVICE" sh -c "$body" sh "${@:2}"
  fi
}

echo "[litellm] 取り込み先: ${CONTAINER:-compose $COMPOSE_FILE のサービス $SERVICE}" >&2
in_db 'pg_isready -q -U "$U" -d "$D"' < /dev/null || { echo "[中止] 取り込み先の postgres が応答しない(先に起動する)" >&2; exit 2; }
DEST=$(in_db 'echo "$D|$U|$(psql -U "$U" -d "$D" -X -At -c "show server_version")"' < /dev/null)
echo "[litellm] 取り込み先 DB=${DEST%%|*} PostgreSQL=${DEST##*|}" >&2
SRC_VER=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["source"].get("server_version",""))' "$IN/manifest.json")
echo "[litellm] dump の元: PostgreSQL $SRC_VER" >&2

TOC=$(in_db 'pg_restore -l' < "$IN/litellm.dump" | grep -vc '^;' || true)
NTABLES=$(in_db 'psql -U "$U" -d "$D" -X -At -c "select count(*) from information_schema.tables where table_schema='"'"'public'"'"'"' < /dev/null)
NCONN=$(in_db 'psql -U "$U" -d "$D" -X -At -c "select count(*) from pg_stat_activity where datname=current_database() and pid<>pg_backend_pid()"' < /dev/null)
echo "[litellm] dump の項目 $TOC 件 / 取り込み先の既存の表 $NTABLES 件 / 取り込み先への他の接続 $NCONN 件" >&2

if [[ "$NTABLES" != "0" && $CLEAN == 0 ]]; then
  echo "[litellm] 取り込み先に表が既にある(LiteLLM を一度起動した等)。置き換えるなら --clean を付ける" >&2
  echo "[litellm]   --clean は取り込み先で作ったキー・チームも消す。取り込み後に scripts/stack.sh keys <フロント名> を再実行する" >&2
  [[ $APPLY == 1 ]] && { echo "[中止]" >&2; exit 3; }
fi
if [[ "$NCONN" != "0" && $FORCE == 0 ]]; then
  echo "[litellm] 取り込み先に他の接続がある。LiteLLM 本体を止めてから流す(docker compose ... stop litellm)。進めるなら --force" >&2
  [[ $APPLY == 1 ]] && { echo "[中止]" >&2; exit 3; }
fi
if [[ $APPLY == 0 ]]; then
  echo "[litellm] 下見のみ。書き込むには --apply を付ける" >&2
  exit 0
fi

OPTS="--no-owner --no-privileges --single-transaction --exit-on-error"
if [[ $CLEAN == 1 ]]; then
  OPTS="$OPTS --clean --if-exists"
  echo "[litellm] --clean: 取り込み先の表を消して元の内容に置き換える(取り込み先で作ったキー・チームは消える)" >&2
fi
echo "[litellm] pg_restore $OPTS" >&2
in_db "pg_restore $OPTS -U \"\$U\" -d \"\$D\"" < "$IN/litellm.dump"

in_db 'exec psql -U "$U" -d "$D" -X -At -F "|" -v ON_ERROR_STOP=1' < "$HERE/sql/litellm_inventory.sql" > "$IN/inventory.after.txt"
python3 - "$IN" <<'PY'
import json, os, sys
d = sys.argv[1]
src = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
excluded = src.get("exclude_logs")
after = {}
for line in open(os.path.join(d, "inventory.after.txt"), encoding="utf-8"):
    p = line.rstrip("\n").split("|")
    if len(p) == 3 and p[0] == "rows":
        after[p[1]] = int(p[2])
diff = [(t, n, after.get(t)) for t, n in src["row_counts"].items() if after.get(t) != n]
if excluded:
    diff = [x for x in diff if x[0] not in ("LiteLLM_SpendLogs", "LiteLLM_ErrorLogs", "LiteLLM_AuditLog",
                                           "LiteLLM_SpendLogToolIndex")]
if diff:
    print("[litellm] 行数が合わない表: " + ", ".join(f"{t} 元 {a} / 先 {b}" for t, a, b in diff), file=sys.stderr)
    sys.exit(4)
print(f"[litellm] 取り込み完了。表 {len(after)} 件の行数が元と一致", file=sys.stderr)
PY
echo "[litellm] 次: LITELLM_SALT_KEY が元と同じことを確かめてから LiteLLM を起動し、管理画面で鍵・チームの一覧を確認する" >&2
if [[ $CLEAN == 1 ]]; then
  echo "[litellm] --clean で取り込んだので、LiteLLM の起動後に scripts/stack.sh keys <フロント名> を再実行する" >&2
fi
