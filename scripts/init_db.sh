#!/usr/bin/env bash
# 把 db/init/*.sql 按序应用到目标 PostgreSQL（Docker Compose 首次启动时由
# 官方镜像自动执行同一批文件；本地裸跑 PG 时可用本脚本）。
#
# 环境变量：
#   PGHOST（默认 127.0.0.1） PGPORT（默认 5432） PGUSER（默认 postgres）
#   PGDATABASE（默认 release_duty）
#   若数据库不存在会先 createdb。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PGHOST="${PGHOST:-127.0.0.1}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-postgres}"
export PGDATABASE="${PGDATABASE:-release_duty}"

PSQL="${PSQL:-psql}"
CREATEDB="${CREATEDB:-createdb}"

echo "[init-db] 目标 ${PGUSER}@${PGHOST}:${PGPORT}/${PGDATABASE}"
if ! "$PSQL" -v ON_ERROR_STOP=1 -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='${PGDATABASE}'" | grep -q 1; then
  "$CREATEDB" -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" "$PGDATABASE"
  echo "[init-db] 已创建数据库 ${PGDATABASE}"
fi

for f in "$ROOT"/db/init/*.sql; do
  echo "[init-db] 应用 $(basename "$f")"
  "$PSQL" -v ON_ERROR_STOP=1 -q -d "$PGDATABASE" -f "$f"
done
echo "[init-db] 完成"
