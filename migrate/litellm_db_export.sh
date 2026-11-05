#!/usr/bin/env bash
# LiteLLM の DB(仮想キー・チーム・ユーザー・予算・利用量)を pg_dump で書き出す(読み取りのみ)。
#
# いつ: ゲートウェイを移行元から移行先へ移すとき。移行元の LiteLLM の DB は、専用の postgres でも他の postgres の
#       中の 1 つの DB でもよい。移行先では backend/gateway の専用 postgres(litellm-db)に入れる。
# なぜ: 仮想キー(sk-...)は DB にハッシュで保存されている。DB ごと移せば、利用者に配った鍵をそのまま使い続けられる。
#       画面で作り直すと鍵の値が変わり、全利用者の設定を差し替えることになる。
# どうやって: 読み取り元の postgres コンテナの中で pg_dump(カスタム形式)を動かし、標準出力をホストのファイルに受ける。
#       pg_dump は読み取りだけ(スナップショットを取って SELECT する)で、元の DB は変更しない。
#
# 使い方:
#   migrate/litellm_db_export.sh --container <postgres のコンテナ名> [--db litellm] --out migrate/export/litellm [--exclude-logs]
#   例(移行元の DB が Langfuse の postgres の中にある場合): migrate/litellm_db_export.sh --container langfuse-postgres --db litellm --out migrate/export/litellm
#   --exclude-logs: 利用ログ(LiteLLM_SpendLogs 等)の中身を除く(表の定義は残す)。鍵・チーム・予算・累計の利用額は残る
#   --db-user: 接続する DB ユーザー(既定はコンテナの POSTGRES_USER)
set -euo pipefail
umask 077  # 書き出しは業務の文書・鍵のハッシュを含むので本人だけが読めるようにする
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

CONTAINER=""
DB="litellm"
OUT=""
DBUSER=""
EXCLUDE_LOGS=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --container) CONTAINER="$2"; shift 2 ;;
    --db) DB="$2"; shift 2 ;;
    --db-user) DBUSER="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --exclude-logs) EXCLUDE_LOGS=1; shift ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "不明な引数: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$CONTAINER" && -n "$OUT" ]] || { echo "--container と --out は必須" >&2; exit 2; }
docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -q true \
  || { echo "コンテナ $CONTAINER が動いていない" >&2; exit 2; }
mkdir -p "$OUT"

EXTRA=()
if [[ $EXCLUDE_LOGS == 1 ]]; then
  for t in LiteLLM_SpendLogs LiteLLM_ErrorLogs LiteLLM_AuditLog LiteLLM_SpendLogToolIndex; do
    EXTRA+=("--exclude-table-data=\"$t\"")
  done
fi

# コンテナの中で動かす。DB ユーザーは既定でコンテナの POSTGRES_USER(ソケット接続なのでパスワードは使わない)
in_db() {  # in_db <sh の本体> [引数...]
  docker exec -i -e MIGRATE_DBUSER="$DBUSER" -e MIGRATE_DB="$DB" "$CONTAINER" \
    sh -c 'U="${MIGRATE_DBUSER:-$POSTGRES_USER}"; '"$1" sh "${@:2}"
}

echo "[litellm] $CONTAINER の DB「$DB」を書き出す(読み取りのみ)" >&2
in_db 'exec pg_dump -U "$U" -d "$MIGRATE_DB" -Fc --no-owner --no-privileges "$@"' "${EXTRA[@]}" \
  < /dev/null > "$OUT/litellm.dump.part"
mv "$OUT/litellm.dump.part" "$OUT/litellm.dump"

# 照合用の控え(版・最後の移行名・表ごとの行数)。値の中身は出さない
in_db 'exec psql -U "$U" -d "$MIGRATE_DB" -X -At -F "|" -v ON_ERROR_STOP=1' < "$HERE/sql/litellm_inventory.sql" \
  > "$OUT/inventory.txt"

python3 - "$OUT" "$DB" "$EXCLUDE_LOGS" <<'PY'
import json, os, sys, time
out, db, excl = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
info, rows, models = {}, {}, {}
for line in open(os.path.join(out, "inventory.txt"), encoding="utf-8"):
    parts = line.rstrip("\n").split("|")
    if len(parts) == 3 and parts[0] == "info":
        info[parts[1]] = parts[2]
    elif len(parts) == 3 and parts[0] == "rows":
        rows[parts[1]] = int(parts[2])
    elif len(parts) == 3 and parts[0] == "model":
        models[parts[1]] = int(parts[2])
keys = ["LiteLLM_VerificationToken", "LiteLLM_TeamTable", "LiteLLM_UserTable", "LiteLLM_BudgetTable",
        "LiteLLM_OrganizationTable", "LiteLLM_ProxyModelTable", "LiteLLM_CredentialsTable", "LiteLLM_Config",
        "LiteLLM_EndUserTable", "LiteLLM_SpendLogs"]
m = {"kind": "litellm-db-export", "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "db": db,
     "exclude_logs": excl, "source": info, "dump_bytes": os.path.getsize(os.path.join(out, "litellm.dump")),
     "row_counts": rows, "model_names_in_teams_and_keys": models}
with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
    json.dump(m, f, ensure_ascii=False, indent=2)
print(f"[litellm] dump {m['dump_bytes']} バイト / PostgreSQL {info.get('server_version')} / "
      f"最後の移行 {info.get('last_migration')}", file=sys.stderr)
print("[litellm] 主な表の行数: " + ", ".join(f"{k.replace('LiteLLM_', '')}={rows[k]}" for k in keys if k in rows),
      file=sys.stderr)
print("[litellm] チーム・鍵が参照する論理名: " + ", ".join(sorted(models)) +
      "(取り込み先のゲートウェイの設定に同じ名前があるか確かめる)", file=sys.stderr)
PY
echo "[litellm] 出力: $OUT(litellm.dump / manifest.json / inventory.txt)" >&2
echo "[litellm] 注意: 取り込み先の LITELLM_SALT_KEY は読み取り元と同じ値にする(DB 内の暗号化された値の鍵)" >&2
