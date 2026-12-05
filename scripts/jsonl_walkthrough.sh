#!/usr/bin/env bash
# JSONL 补交文件批量导入的人工可读实测走查（含 psql 数据库侧交叉核对）。
#
# 覆盖：
#   1) 乱序导入：事件排在发布单之前、事件引用库内已有单 -> 成功，返回实际新增数
#   2) 幂等沿用：ID+单号都相同的已存在发布单被沿用，不覆盖标题
#   3) 撞单/缺单：标出错误行号，HTTP 422，整批回滚、库内零变化
#   4) 导入与值班员补单交错（确定性锁测试钩子）：补单在导入持锁期间阻塞
#   5) 原上报入口与普通 SQL 仍即时拒收缺单事件
#
# 环境变量：
#   BASE_URL  默认 http://127.0.0.1:8000
#   PG_DSN    形如 postgresql://gsb@127.0.0.1:5439/release_duty（提供则做 psql 核对）
#   PSQL      psql 可执行文件路径
set -u

BASE="${BASE_URL:-http://127.0.0.1:8000}"
PSQL_BIN="${PSQL:-psql}"
PG_DSN="${PG_DSN:-}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

line() { printf '\n\033[1;36m======================================================================\n%s\033[0m\n' "$*"; }

jt() { # 美化 JSON 且保留中文（不转义为 \uXXXX）
  python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), ensure_ascii=False, indent=4))' "$1" 2>/dev/null || cat "$1"
}

pg() {
  if [ -n "$PG_DSN" ] && command -v "$PSQL_BIN" >/dev/null 2>&1; then
    "$PSQL_BIN" "$PG_DSN" -tAc "$1"
  else
    echo "(psql 未配置，跳过数据库核对: $1)"
  fi
}

upload() { # $1=文件路径
  local code tmp
  tmp="$(mktemp)"
  code=$(curl -sS -m 60 -X POST -F "operator=walkthrough" \
    -F "file=@$1;type=application/x-ndjson" -o "$tmp" -w '%{http_code}' "$BASE/api/imports/jsonl")
  echo "[HTTP $code] POST /api/imports/jsonl  ($1)"
  jt "$tmp"
  rm -f "$tmp"
}

line "0. 初始库内状态（种子：3 张发布单 / 8 条事件 / 4 条旧孤儿 / 外键 NOT VALID）"
pg "SELECT 'orders='||count(*) FROM release_orders;
    SELECT 'events='||count(*) FROM release_events;
    SELECT 'orphans='||count(*) FROM release_events e
      WHERE NOT EXISTS (SELECT 1 FROM release_orders o WHERE o.id=e.release_order_id);"

line "1. 乱序导入：3 条事件先于 2 张发布单，其中 1 条事件引用库内已有的单 id=2"
cat > "$WORK/good.jsonl" <<'EOF'
{"type":"event","release_order_id":6001,"event_type":"queued","payload":{"seq":1}}
{"type":"event","order_code":"REL-2026-6002","payload":{"seq":2}}
{"type":"event","release_order_id":2,"payload":{"note":"引用库内已有单"}}
{"type":"order","id":6001,"order_code":"REL-2026-6001","title":"补交单 A"}
{"type":"order","id":6002,"order_code":"REL-2026-6002","title":"补交单 B"}
{"type":"event","release_order_id":6001,"event_type":"rollout","payload":{"seq":4}}
EOF
upload "$WORK/good.jsonl"
echo "-- psql 核对：新增 2 单 4 事件，事件全部挂到有效发布单 --"
pg "SELECT id||' '||order_code||' '||title FROM release_orders WHERE id IN (6001,6002) ORDER BY id;
    SELECT 'import_events='||count(*) FROM release_events WHERE source='jsonl-import';
    SELECT 'import_orphans='||count(*) FROM release_events e
      WHERE e.source='jsonl-import'
        AND NOT EXISTS (SELECT 1 FROM release_orders o WHERE o.id=e.release_order_id);"

line "2. 幂等沿用：同 ID+同单号的已存在单沿用（标题不被覆盖），事件照常入库"
cat > "$WORK/reuse.jsonl" <<'EOF'
{"type":"order","id":6001,"order_code":"REL-2026-6001","title":"试图改标题不应生效"}
{"type":"event","release_order_id":6001,"payload":{"seq":5}}
EOF
upload "$WORK/reuse.jsonl"
pg "SELECT '6001 标题仍为: '||title FROM release_orders WHERE id=6001;"

line "3a. 撞单拒收：同 ID 不同单号（第 1 行）+ 事件缺单（第 2 行），整批回滚"
before=$(pg "SELECT count(*) FROM release_events;")
cat > "$WORK/bad1.jsonl" <<'EOF'
{"type":"order","id":6001,"order_code":"REL-CONFLICT-CODE"}
{"type":"event","release_order_id":6666,"payload":{}}
EOF
upload "$WORK/bad1.jsonl"
after=$(pg "SELECT count(*) FROM release_events;")
echo "psql 核对：事件数 before=$before after=$after（应相等），冲突单号不存在："
pg "SELECT 'conflict_code_rows='||count(*) FROM release_orders WHERE order_code='REL-CONFLICT-CODE';"

line "3b. 撞单号拒收：新 ID 复用已有单号"
cat > "$WORK/bad2.jsonl" <<'EOF'
{"type":"order","id":7777,"order_code":"REL-2026-6001"}
EOF
upload "$WORK/bad2.jsonl"
pg "SELECT 'id_7777_rows='||count(*) FROM release_orders WHERE id=7777;"

line "3c. 坏 JSON 行：错误必须标出行号"
printf '%s\n' \
  '{"type":"order","id":7901,"order_code":"REL-7901"}' \
  '{"type":"order","id":7902,}' \
  > "$WORK/bad3.jsonl"
upload "$WORK/bad3.jsonl"

line "4. 导入与值班员补单交错（确定性并发钩子，需单 worker 多线程运行）"
curl -sS -X POST "$BASE/api/test-hooks/import-lock/arm" >/dev/null
cat > "$WORK/race.jsonl" <<'EOF'
{"type":"order","id":7201,"order_code":"REL-RACE-7201","title":"导入侧"}
{"type":"event","release_order_id":7201,"payload":{"race":1}}
EOF
# 导入在后台运行：拿到锁后会在钩子处暂停，等待 release
curl -sS -m 30 -X POST -F "file=@$WORK/race.jsonl;type=application/x-ndjson" \
  "$BASE/api/imports/jsonl" -o "$WORK/race-resp.json" -w '导入请求 [HTTP %{http_code}]\n' &
import_pid=$!
# 等导入拿到锁
for _ in $(seq 1 50); do
  st=$(curl -sS "$BASE/api/test-hooks/import-lock/status")
  echo "$st" | grep -q '"lock_acquired":true' && break
  sleep 0.1
done
echo "导入持锁状态: $st"
echo "-- 此时值班员补同 ID 不同单号，应被阻塞直到导入提交（给 8 秒上限观察）--"
curl -sS -m 8 -X POST -H 'Content-Type: application/json' \
  --data '{"id":7201,"order_code":"REL-OPERATOR-7201"}' \
  "$BASE/api/orders" -w '\n补单请求 [HTTP %{http_code}]（超时说明仍在等锁）\n' || true
echo "-- 放行导入事务 --"
curl -sS -X POST "$BASE/api/test-hooks/import-lock/release" >/dev/null
wait "$import_pid" 2>/dev/null
echo "导入响应:"; jt "$WORK/race-resp.json"
# 导入提交后再补一次单：这次应立刻被唯一约束拒绝
curl -sS -X POST -H 'Content-Type: application/json' \
  --data '{"id":7201,"order_code":"REL-OPERATOR-7201"}' \
  "$BASE/api/orders" -w '\n锁释放后补单 [HTTP %{http_code}]\n'
curl -sS -X POST "$BASE/api/test-hooks/import-lock/reset" >/dev/null
pg "SELECT '7201 最终归属: '||order_code FROM release_orders WHERE id=7201;"

line "5. 原上报入口与普通 SQL 仍即时拒收缺单事件"
echo "-- HTTP 上报缺单 --"
curl -sS -X POST -H 'Content-Type: application/json' \
  --data '{"release_order_id":9999,"source":"walkthrough-missing"}' \
  "$BASE/api/events/report" -w '\n[HTTP %{http_code}]\n'
if [ -n "$PG_DSN" ] && command -v "$PSQL_BIN" >/dev/null 2>&1; then
  echo "-- 普通 SQL 直写缺单（应被外键拒绝）--"
  "$PSQL_BIN" "$PG_DSN" -v ON_ERROR_STOP=1 -c \
    "INSERT INTO release_events (release_order_id, source) VALUES (9999,'raw-sql');" 2>&1 | head -3
fi

line "6. 最终库内状态"
pg "SELECT 'orders='||count(*) FROM release_orders;
    SELECT 'events='||count(*) FROM release_events;
    SELECT 'jsonl_import_events='||count(*) FROM release_events WHERE source='jsonl-import';
    SELECT 'raw_sql_leak='||count(*) FROM release_events WHERE source IN ('raw-sql','walkthrough-missing');"
echo "走查完成。"
