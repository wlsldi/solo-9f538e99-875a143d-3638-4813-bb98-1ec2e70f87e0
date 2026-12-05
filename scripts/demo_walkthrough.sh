#!/usr/bin/env bash
# 值班场景实测走查（人工可读转录）：
#   1) 查看 PostgreSQL 真实外键状态（pg_constraint）
#   2) 试报缺单事件 -> 数据库立即拒收；正常上报 -> 入库
#   3) 勾选 4 条旧孤儿、注入“第 2 条隔离写入失败”提交
#   4) 核对：第 1/3/4 条实际进隔离表，第 2 条留在原表
#   5) 为失败事件补录发布单 9002，重试同一批 -> 重新核对、不重复隔离
#   6) （扩展）补齐其余发布单 -> 整批退回 -> 原表无孤儿 -> 网页发起 VALIDATE -> convalidated=true
#
# 依赖：curl、python3（json.tool）、psql（可选，用于数据库侧交叉核对）。
# 环境变量：BASE_URL（默认 http://127.0.0.1:8000）
#           PG_DSN（可选，形如 postgresql://postgres@127.0.0.1:5439/release_duty）
set -u

BASE="${BASE_URL:-http://127.0.0.1:8000}"
PSQL_BIN="${PSQL:-psql}"
PG_DSN="${PG_DSN:-}"

line() { printf '\n\033[1;36m======================================================================\n%s\033[0m\n' "$*"; }

# 发请求：响应体用 json.tool 美化后输出到 stdout；HTTP 状态码输出到 stderr。
# 这样 `RESP="$(req ...)"` 拿到的仍是完整 JSON，可再解析。
req() {
  local method="$1" path="$2" body="${3:-}" tmp code
  tmp="$(mktemp)"
  if [ -n "$body" ]; then
    code=$(curl -sS -m 30 -X "$method" -H 'Content-Type: application/json' \
      --data "$body" -o "$tmp" -w '%{http_code}' "$BASE$path")
  else
    code=$(curl -sS -m 30 -X "$method" -o "$tmp" -w '%{http_code}' "$BASE$path")
  fi
  echo "[HTTP $code] $method $path" >&2
  if ! python3 -m json.tool "$tmp" 2>/dev/null; then
    cat "$tmp"
  fi
  rm -f "$tmp"
}

pg() {
  if [ -n "$PG_DSN" ] && command -v "$PSQL_BIN" >/dev/null 2>&1; then
    "$PSQL_BIN" "$PG_DSN" -v ON_ERROR_STOP=1 -P pager=off -c "$1"
  else
    echo "(跳过 psql 交叉核对：未设置 PG_DSN 或无 psql)"
  fi
}

extract_batch() {
  python3 -c 'import sys,json
raw=sys.stdin.read()
s=raw.find("{")
d=json.loads(raw[s:raw.rfind("}")+1])
print(d["batch"]["batch_id"])' 2>/dev/null || true
}

line "步骤 0：PostgreSQL 中外键的真实初始状态（应为 NOT VALID / convalidated=f）"
pg "SELECT conname, convalidated, pg_get_constraintdef(oid) AS def FROM pg_constraint WHERE conname='fk_release_events_release_order';"
req GET /api/fk/status

line "步骤 1a：试报【缺单事件】release_order_id=9999 —— 期望 409 foreign_key_violation"
req POST /api/events/report '{"release_order_id":9999,"event_type":"publish","source":"demo-missing"}'

line "步骤 1b：试报【正常事件】release_order_id=1 —— 期望 201 入库"
req POST /api/events/report '{"release_order_id":1,"event_type":"published","payload":{"demo":"ok"},"source":"demo-ok"}'

line "步骤 2：值班页首屏（HTTP 200，含 4 条孤儿勾选行与外键状态徽章）"
curl -sS -m 10 -o /tmp/gsb/duty-demo.html -w 'GET /duty -> HTTP %{http_code}, %{size_download} bytes\n' "$BASE/duty"
grep -c 'class="orphan-check"' /tmp/gsb/duty-demo.html | sed 's/^/页面孤儿勾选框数量: /'

line "步骤 3：提交隔离，勾选 [101,102,103,104]，勾选故障注入（第 2 条写入隔离表报错）"
RESP="$(req POST /api/quarantine '{"ids":[101,102,103,104],"fault_inject":true,"operator":"demo-duty"}')"
echo "$RESP"
BATCH="$(printf '%s' "$RESP" | extract_batch)"
echo "本批批次号: $BATCH"

line "步骤 4a：数据库侧核对 —— 隔离表实际行（期望 101/103/104）"
pg "SELECT id, release_order_id, batch_id FROM quarantine_events ORDER BY id;"

line "步骤 4b：数据库侧核对 —— 原表仍为孤儿的事件（期望只剩 102）"
pg "SELECT e.id, e.release_order_id FROM release_events e LEFT JOIN release_orders o ON o.id=e.release_order_id WHERE o.id IS NULL ORDER BY e.id;"

line "步骤 4c：网页 /api/state 汇总计数"
req GET /api/state | python3 -c 'import sys,json; d=json.load(sys.stdin)["state"]; print("fk:", json.dumps(d["fk"], ensure_ascii=False)); print("quarantine:", [q["id"] for q in d["quarantine_events"]]); print("orphans:", [e["id"] for e in d["orphan_events"]]); print("logs:", [(l["event_id"],l["outcome"]) for l in d["logs"][:6]])'

line "步骤 5：为失败留在原表的事件 102 补录发布单（显式 ID=9002）"
req POST /api/orders '{"id":9002,"order_code":"REL-2026-9002","title":"值班补录发布单 B"}'

line "步骤 6：重试同一批 [101,102,103,104]（不注入故障）—— 期望：101/103/104 已在隔离表跳过，102 已补单留在原表，无新隔离"
req POST /api/quarantine '{"ids":[101,102,103,104],"fault_inject":false,"operator":"demo-retry"}'

line "步骤 7：再次核对隔离表（仍为 101/103/104，重试没有重复隔离）与原表孤儿（0）"
pg "SELECT id FROM quarantine_events ORDER BY id;"
pg "SELECT count(*) AS orphan_in_original FROM release_events e LEFT JOIN release_orders o ON o.id=e.release_order_id WHERE e.release_order_id IS NULL OR o.id IS NULL;"

line "步骤 8（扩展）：补齐隔离中 101/103/104 引用的发布单 9001/9003/9004"
for oid in 9001 9003 9004; do
  req POST /api/orders "{\"id\":$oid,\"order_code\":\"REL-2026-$oid\",\"title\":\"值班补录发布单 $oid\"}" \
    | python3 -c 'import sys,json
raw=sys.stdin.read(); s=raw.find("{"); d=json.loads(raw[s:raw.rfind("}")+1])
print("补单结果:", d.get("ok"), d.get("order",{}).get("order_code"))'
done

line "步骤 9（扩展）：将故障批次 $BATCH 的剩余事件整批退回原表（外键此时已满足）"
if [ -n "$BATCH" ]; then
  req POST "/api/quarantine/batches/$BATCH/return" '{}'
fi

line "步骤 10：原表无孤儿，在网页发起外键验证 VALIDATE CONSTRAINT"
req POST /api/fk/validate '{}'

line "步骤 11：PostgreSQL 实际验证状态（convalidated 应为 t）"
pg "SELECT conname, convalidated, pg_get_constraintdef(oid) AS def FROM pg_constraint WHERE conname='fk_release_events_release_order';"

line "走查完成。"
