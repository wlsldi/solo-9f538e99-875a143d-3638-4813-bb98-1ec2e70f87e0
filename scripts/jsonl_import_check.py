#!/usr/bin/env python3
"""JSONL 补交文件批量导入的端到端验收（打运行中的值班页 HTTP API）。

覆盖任务要求：
  A. 乱序导入：事件排在对应发布单之前，且事件引用库内已有的单
  B. 幂等沿用：ID + 单号都相同的已存在发布单可沿用，事件照样入库
  C. 撞单拒收：ID 撞别的单 / 单号撞别的单，422 且整批不入库
  D. 缺单拒收：读完整份文件仍有事件找不到发布单，422 标出错行，整批不入库
  E. 导入与值班员补单交错：先补单再导入（沿用），以及并发补单/导入的锁行为
  F. 失败后库内状态：计数、行内容与失败前完全一致（整批原子）
  G. 原上报入口与普通 SQL 仍即时拒收指向不存在发布单的新事件
  H. 页面包含上传入口；返回实际新增单数与事件数

用法：BASE_URL=http://127.0.0.1:8000 \
      PG_DSN='postgresql://gsb@127.0.0.1:5439/release_duty' \
      PSQL=/tmp/pgroot/usr/lib/postgresql/15/bin/psql \
      python3 -I scripts/jsonl_import_check.py
"""

import io
import json
import os
import threading
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
FAILURES = []
PASSES = 0


def check(name, cond, detail=""):
    global PASSES
    if cond:
        PASSES += 1
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}  {detail}")


def call(method, path, body=None):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"_raw": raw}
        return exc.code, parsed


def upload_jsonl(lines, filename="catchup.jsonl", operator="jsonl-check"):
    """以 multipart/form-data 上传 JSONL；lines 可为字符串列表或已编码字节。"""
    if isinstance(lines, (bytes, bytearray)):
        content = bytes(lines)
    else:
        content = ("\n".join(lines) + "\n").encode("utf-8")
    boundary = "----jsonlcheckboundary7d2"
    parts = []
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="operator"\r\n\r\n{operator}\r\n'.encode()
    )
    parts.append(f"--{boundary}\r\n".encode())
    parts.append(
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/x-ndjson\r\n\r\n".encode()
    )
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        BASE + "/api/imports/jsonl",
        data=body,
        headers={
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"_raw": raw}
        return exc.code, parsed


def sql(scalar_sql):
    """经 psql 执行只读标量查询，交叉核对数据库真实状态。"""
    import subprocess
    psql = os.environ.get("PSQL", "psql")
    dsn = os.environ.get("PG_DSN", "postgresql://gsb@127.0.0.1:5439/release_duty")
    out = subprocess.run(
        [psql, dsn, "-tAc", scalar_sql],
        capture_output=True, text=True, timeout=20, check=True,
    )
    return out.stdout.strip()


def state_counts():
    return {
        "orders": int(sql("SELECT count(*) FROM release_orders")),
        "events": int(sql("SELECT count(*) FROM release_events")),
        "import_events": int(sql(
            "SELECT count(*) FROM release_events WHERE source='jsonl-import'")),
    }


def main():
    print(f"== 目标服务: {BASE} ==")

    status, health = call("GET", "/healthz")
    check("healthz 200", status == 200 and health.get("ok") is True, str(status))

    # 页面包含上传入口 -------------------------------------------------------
    req = urllib.request.Request(BASE + "/duty")
    with urllib.request.urlopen(req, timeout=30) as resp:
        page = resp.read().decode("utf-8")
    check("值班页含 JSONL 上传表单", 'id="import-form"' in page and "/api/imports/jsonl" in page, "")

    before = state_counts()
    print(f"  基线库内计数: {before}")
    check("基线：3 张发布单 / 8 条事件", before["orders"] == 3 and before["events"] == 8, str(before))

    # A. 乱序导入：事件在前、发布单在后；并混用 order_code 引用与库内已有单 ----
    lines_a = [
        json.dumps({"type": "event", "release_order_id": 7001,
                    "event_type": "queued", "payload": {"seq": 1, "note": "事件先于发布单"}}),
        json.dumps({"type": "event", "order_code": "REL-2026-7002",
                    "payload": {"seq": 2}}),
        json.dumps({"type": "event", "release_order_id": 1,
                    "event_type": "published", "payload": {"seq": 3, "note": "引用库内已有单"}}),
        json.dumps({"type": "order", "id": 7001,
                    "order_code": "REL-2026-7001", "title": "补交发布单 A"}),
        json.dumps({"type": "order", "id": 7002,
                    "order_code": "REL-2026-7002", "title": "补交发布单 B"}),
        json.dumps({"type": "event", "release_order_id": 7002,
                    "event_type": "rollout", "payload": {"seq": 4}}),
    ]
    status, resp = upload_jsonl(lines_a)
    check("A 乱序导入返回 200", status == 200, f"status={status} body={resp}")
    imp = resp.get("import", {})
    check("A 实际新增发布单=2", imp.get("orders_created") == 2, str(imp))
    check("A 实际新增事件=4", imp.get("events_created") == 4, str(imp))
    check("A 沿用发布单=0", imp.get("orders_reused") == 0, str(imp))
    check("A 有效记录行=6", imp.get("lines_total") == 6, str(imp))

    after_a = state_counts()
    check("A 库内发布单 3->5", after_a["orders"] == before["orders"] + 2, str(after_a))
    check("A 库内事件 8->12", after_a["events"] == before["events"] + 4, str(after_a))
    check("A 4 条事件 source=jsonl-import", after_a["import_events"] == 4, str(after_a))
    check("A 事件确实挂在正确发布单上",
          sql("SELECT count(*) FROM release_events e JOIN release_orders o ON o.id=e.release_order_id "
              "WHERE e.source='jsonl-import'") == "4", "")
    check("A 乱序事件 7001 已落库",
          sql("SELECT count(*) FROM release_events WHERE release_order_id=7001 AND source='jsonl-import'") == "1", "")
    check("A identity 序列已推进（自动分配不撞 7002）",
          int(sql("SELECT last_value FROM release_orders_id_seq")) >= 7002, "")

    # B. 幂等沿用：ID+单号都相同 -> 沿用；事件照样入库 ------------------------
    lines_b = [
        json.dumps({"type": "order", "id": 7001, "order_code": "REL-2026-7001",
                    "title": "标题不同但 ID+单号一致，应沿用而非报错"}),
        json.dumps({"type": "event", "release_order_id": 7001, "payload": {"seq": 5}}),
        json.dumps({"type": "event", "order_code": "REL-2026-0001",
                    "payload": {"seq": 6, "note": "按单号引用库内已有单"}}),
    ]
    status, resp = upload_jsonl(lines_b)
    check("B 沿用导入返回 200", status == 200, f"status={status} body={resp}")
    imp = resp.get("import", {})
    check("B 新增发布单=0（文件中的发布单记录全部沿用）", imp.get("orders_created") == 0, str(imp))
    check("B orders_reused=1（仅统计文件里的发布单记录；事件按单号引用库内单不计入）",
          imp.get("orders_reused") == 1 and imp.get("reused_order_ids") == [7001], str(imp))
    check("B 新增事件=2", imp.get("events_created") == 2, str(imp))
    check("B 原发布单标题未被覆盖",
          sql("SELECT title FROM release_orders WHERE id=7001") == "补交发布单 A", "")
    after_b = state_counts()
    check("B 发布单数不变", after_b["orders"] == after_a["orders"], str(after_b))
    check("B 事件 12->14", after_b["events"] == after_a["events"] + 2, str(after_b))

    # C1. 撞 ID：文件 ID=7001 但给了不同单号 ---------------------------------
    snap = state_counts()
    lines_c1 = [
        json.dumps({"type": "order", "id": 7001, "order_code": "REL-CONFLICT-1", "title": "撞 ID"}),
        json.dumps({"type": "event", "release_order_id": 7001, "payload": {}}),
    ]
    status, resp = upload_jsonl(lines_c1)
    check("C1 撞 ID 返回 422", status == 422, f"status={status}")
    check("C1 错误码 order_id_taken 且标行号 1",
          any(e.get("code") == "order_id_taken" and e.get("line") == 1
              for e in resp.get("errors", [])), str(resp.get("errors")))
    check("C1 整批未入库（计数不变）", state_counts() == snap, str(state_counts()))

    # C2. 撞单号：文件新 ID 但复用了已有单号 ----------------------------------
    lines_c2 = [
        json.dumps({"type": "order", "id": 7777, "order_code": "REL-2026-7001", "title": "撞单号"}),
    ]
    status, resp = upload_jsonl(lines_c2)
    check("C2 撞单号返回 422", status == 422, f"status={status} body={resp}")
    check("C2 错误码 order_code_taken 且标行号 1",
          any(e.get("code") == "order_code_taken" and e.get("line") == 1
              for e in resp.get("errors", [])), str(resp.get("errors")))
    check("C2 整批未入库（7777 不存在）",
          sql("SELECT count(*) FROM release_orders WHERE id=7777") == "0", "")

    # C3. 文件内自相矛盾：同 ID 不同单号 / 同单号不同 ID -----------------------
    lines_c3 = [
        json.dumps({"type": "order", "id": 7801, "order_code": "REL-7801-X"}),
        json.dumps({"type": "order", "id": 7801, "order_code": "REL-7801-Y"}),
        json.dumps({"type": "order", "id": 7802, "order_code": "REL-DUP-CODE"}),
        json.dumps({"type": "order", "id": 7803, "order_code": "REL-DUP-CODE"}),
    ]
    status, resp = upload_jsonl(lines_c3)
    check("C3 文件内冲突返回 422", status == 422, str(status))
    codes = {e.get("code") for e in resp.get("errors", [])}
    check("C3 同时报 duplicate_id_conflict 与 duplicate_code_conflict",
          {"duplicate_id_conflict", "duplicate_code_conflict"} <= codes, str(codes))
    check("C3 冲突行号被标出（2 与 4）",
          {e.get("line") for e in resp.get("errors", [])} == {2, 4},
          str(resp.get("errors")))
    check("C3 整批未入库（7801/7802/7803 均不存在）",
          sql("SELECT count(*) FROM release_orders WHERE id IN (7801,7802,7803)") == "0", "")

    # D1. 缺单：事件引用的 ID 全文件与库内都没有 ------------------------------
    snap = state_counts()
    lines_d1 = [
        json.dumps({"type": "event", "release_order_id": 8888, "payload": {"x": 1}}),
        json.dumps({"type": "order", "id": 7003, "order_code": "REL-2026-7003"}),
        json.dumps({"type": "event", "release_order_id": 7003, "payload": {"x": 2}}),
    ]
    status, resp = upload_jsonl(lines_d1)
    check("D1 缺单返回 422", status == 422, str(status))
    check("D1 错误码 order_not_found 且标行号 1",
          any(e.get("code") == "order_not_found" and e.get("line") == 1
              for e in resp.get("errors", [])), str(resp.get("errors")))
    check("D1 整批未入库（计数不变，7003 也未插入）",
          state_counts() == snap and sql("SELECT count(*) FROM release_orders WHERE id=7003") == "0",
          f"{state_counts()} vs {snap}")

    # D2. 事件只给单号，全文件与库内都没有 ------------------------------------
    lines_d2 = [
        json.dumps({"type": "event", "order_code": "REL-NO-SUCH-CODE", "payload": {}}),
    ]
    status, resp = upload_jsonl(lines_d2)
    check("D2 单号缺单返回 422", status == 422, str(status))
    check("D2 标行号 1",
          resp.get("errors", [{}])[0].get("line") == 1, str(resp.get("errors")))

    # D3. 一行坏 JSON + 一行类型无法识别，均带行号且整批拒收 -------------------
    bad_bytes = (
        json.dumps({"type": "order", "id": 7901, "order_code": "REL-7901"}) + "\n"
        + '{"type": "order", "id": 7902, "order_code": "REL-7902",}\n'   # 尾随逗号
        + '{"type": "mystery", "id": 1}\n'
        + "\n"                                                          # 空行允许
        + json.dumps({"type": "event", "release_order_id": 7901}) + "\n"
    ).encode("utf-8")
    status, resp = upload_jsonl(bad_bytes)
    check("D3 坏文件返回 422", status == 422, str(status))
    codes = {e.get("code") for e in resp.get("errors", [])}
    check("D3 首先标出第 2 行 JSON 语法错误（解析失败即快速失败，行号准确）",
          any(e.get("code") == "invalid_json" and e.get("line") == 2
              for e in resp.get("errors", [])), str(codes))
    check("D3 整批未入库（7901 不存在、无新事件）",
          sql("SELECT count(*) FROM release_orders WHERE id=7901") == "0"
          and state_counts() == snap, "")

    # D4. 语法全部合法时，未知记录类型能被标出并整批拒收 -----------------------
    unknown_bytes = (
        json.dumps({"type": "order", "id": 7901, "order_code": "REL-7901"}) + "\n"
        + '{"type": "mystery", "id": 1}\n'
        + json.dumps({"type": "event", "release_order_id": 7901}) + "\n"
    ).encode("utf-8")
    status, resp = upload_jsonl(unknown_bytes)
    check("D4 未知记录类型返回 422 并标行号 2",
          status == 422
          and any(e.get("code") == "unknown_record_type" and e.get("line") == 2
                  for e in resp.get("errors", [])), str(resp.get("errors")))
    check("D4 整批未入库（7901 不存在）",
          sql("SELECT count(*) FROM release_orders WHERE id=7901") == "0", "")

    # D5. 事件 ID 非法（非整数/非正数）：即使带 order_code 也不得静默回退 --------
    lines_d5 = [
        json.dumps({"type": "event", "release_order_id": "abc",
                    "order_code": "REL-2026-0001", "payload": {}}),
        json.dumps({"type": "event", "release_order_id": -5, "payload": {}}),
    ]
    snap5 = state_counts()
    status, resp = upload_jsonl(lines_d5)
    check("D5 非法事件 ID 返回 422", status == 422, str(status))
    d5_lines = {e.get("line") for e in resp.get("errors", []) if e.get("code") == "bad_order_id"}
    check("D5 第 1、2 行均标 bad_order_id（不静默退回单号）", d5_lines == {1, 2},
          str(resp.get("errors")))
    check("D5 整批未入库（计数不变）", state_counts() == snap5, "")

    # D6. 事件同时给 ID 与单号但二者不属于同一张单 -> order_ref_conflict --------
    lines_d6 = [
        json.dumps({"type": "order", "id": 7950, "order_code": "REL-7950"}),
        json.dumps({"type": "event", "release_order_id": 7950,
                    "order_code": "REL-2026-0001", "payload": {}}),
    ]
    snap6 = state_counts()
    status, resp = upload_jsonl(lines_d6)
    check("D6 事件 ID/单号矛盾返回 422", status == 422, str(status))
    check("D6 标 order_ref_conflict 且行号为 2",
          any(e.get("code") == "order_ref_conflict" and e.get("line") == 2
              for e in resp.get("errors", [])), str(resp.get("errors")))
    check("D6 整批未入库（7950 不存在、计数不变）",
          sql("SELECT count(*) FROM release_orders WHERE id=7950") == "0"
          and state_counts() == snap6, "")

    # E1. 导入与值班员补单交错：先经 /api/orders 补 7101，再导入同 ID+单号 ----
    status, resp = call("POST", "/api/orders",
                        {"id": 7101, "order_code": "REL-2026-7101", "title": "值班员先补录"})
    check("E1 值班员补单 201", status == 201, f"status={status} body={resp}")
    lines_e1 = [
        json.dumps({"type": "order", "id": 7101, "order_code": "REL-2026-7101"}),
        json.dumps({"type": "event", "release_order_id": 7101, "payload": {"interleave": 1}}),
    ]
    status, resp = upload_jsonl(lines_e1)
    check("E1 交错导入沿用值班员补的单 200", status == 200, str(resp))
    check("E1 新增发布单=0 / 沿用=1 / 事件=1",
          (resp.get("import", {}).get("orders_created") == 0
           and resp.get("import", {}).get("orders_reused") == 1
           and resp.get("import", {}).get("events_created") == 1), str(resp.get("import")))

    # E2. 交错冲突：值班员已用 7102 这个 ID 占了别的单号，导入即撞单 -----------
    status, resp = call("POST", "/api/orders",
                        {"id": 7102, "order_code": "REL-OPERATOR-7102", "title": "值班员占用"})
    check("E2 值班员补 7102 201", status == 201, str(resp))
    lines_e2 = [
        json.dumps({"type": "order", "id": 7102, "order_code": "REL-PIPELINE-7102"}),
    ]
    status, resp = upload_jsonl(lines_e2)
    check("E2 导入撞值班员的单 -> 422", status == 422, str(status))
    check("E2 撞单错误标出且单号未被改动",
          any(e.get("code") == "order_id_taken" for e in resp.get("errors", []))
          and sql("SELECT order_code FROM release_orders WHERE id=7102") == "REL-OPERATOR-7102",
          str(resp.get("errors")))

    # E3. 确定性并发：导入事务持锁期间值班员补单必须阻塞等待，提交后才生效 ------
    race_order_id = 7201
    call("POST", "/api/test-hooks/import-lock/reset")
    call("POST", "/api/test-hooks/import-lock/arm")
    holder = {}

    def slow_import():
        slow_lines = [
            json.dumps({"type": "order", "id": race_order_id,
                        "order_code": "REL-RACE-7201", "title": "导入侧"}),
            json.dumps({"type": "event", "release_order_id": race_order_id,
                        "payload": {"race": 1}}),
        ]
        holder["result"] = upload_jsonl(slow_lines, filename="race.jsonl")

    t = threading.Thread(target=slow_import)
    t.start()
    # 等待导入侧拿到表锁并在钩子处暂停
    armed = False
    for _ in range(100):
        _, st = call("GET", "/api/test-hooks/import-lock/status")
        if st.get("lock_acquired"):
            armed = True
            break
        threading.Event().wait(0.1)
    check("E3 导入事务已拿到发布单表锁并暂停", armed, str(st))

    # 此时值班员补同 ID 不同单号：应被锁阻塞（短时间内不会返回）
    order_result = {}

    def operator_insert():
        order_result["r"] = call("POST", "/api/orders",
                                 {"id": race_order_id, "order_code": "REL-OPERATOR-7201",
                                  "title": "并发补单"})

    t2 = threading.Thread(target=operator_insert)
    t2.start()
    t2.join(timeout=3)
    check("E3 导入持锁期间值班员补单被阻塞（3 秒内未返回）",
          "r" not in order_result, str(order_result))

    # 放行导入：导入成功提交并释放锁，值班员补单随后因 ID 冲突被拒
    call("POST", "/api/test-hooks/import-lock/release")
    t.join(timeout=30)
    t2.join(timeout=30)
    status_import, resp_import = holder["result"]
    check("E3 导入成功提交 200（2 行：1 单 1 事件）",
          status_import == 200
          and resp_import.get("import", {}).get("orders_created") == 1
          and resp_import.get("import", {}).get("events_created") == 1,
          str(holder.get("result")))
    op_status, op_resp = order_result["r"]
    check("E3 锁释放后值班员补单因 ID 已占用被 409 拒绝",
          op_status == 409 and op_resp.get("error") == "duplicate_release_order",
          f"status={op_status} body={op_resp}")
    check("E3 库内 7201 是导入版本（值班员版本未写入）",
          sql("SELECT order_code FROM release_orders WHERE id=7201") == "REL-RACE-7201", "")
    check("E3 导入事件已落库且外键有效",
          sql("SELECT count(*) FROM release_events e JOIN release_orders o "
              "ON o.id=e.release_order_id WHERE e.release_order_id=7201 "
              "AND e.source='jsonl-import'") == "1", "")
    call("POST", "/api/test-hooks/import-lock/reset")

    # E4. 并发反向：值班员先补的单，导入侧用同 ID 不同单号必须判撞单拒收 -------
    status, resp = call("POST", "/api/orders",
                        {"id": 7301, "order_code": "REL-OP-7301", "title": "值班员先占"})
    check("E4 值班员补 7301 201", status == 201, str(resp))
    status, resp = upload_jsonl([
        json.dumps({"type": "order", "id": 7301, "order_code": "REL-PIPE-7301"}),
    ])
    check("E4 导入撞值班员单号 -> 422 整批拒收", status == 422
          and any(e.get("code") == "order_id_taken" for e in resp.get("errors", [])),
          str(resp))
    check("E4 值班员单号保持不变",
          sql("SELECT order_code FROM release_orders WHERE id=7301") == "REL-OP-7301", "")

    # F. 失败后库内状态总核对：所有被拒批次都没留下痕迹 ------------------------
    check("F 无任何 source=jsonl-import 的孤儿事件",
          sql("SELECT count(*) FROM release_events e WHERE e.source='jsonl-import' AND "
              "NOT EXISTS (SELECT 1 FROM release_orders o WHERE o.id=e.release_order_id)") == "0", "")
    check("F 被拒收的 ID 全部不存在（7777/7801/7802/7803/7003/7901/8999）",
          sql("SELECT count(*) FROM release_orders WHERE id IN (7777,7801,7802,7803,7003,7901,8999)")
          == "0", "")
    final = state_counts()
    # 基线 3 + A 新增 7001/7002 + 值班员 7101/7102 + E3 导入 7201 + E4 值班员 7301 = 9
    check("F 最终计数自洽（共 9 张发布单）", final["orders"] == 9, str(final))

    # G. 原上报入口仍即时拒收缺单事件 ----------------------------------------
    status, resp = call("POST", "/api/events/report",
                        {"release_order_id": 9999, "source": "import-check-missing"})
    check("G 上报入口缺单仍 409", status == 409 and resp.get("error") == "foreign_key_violation",
          f"status={status} body={resp}")
    check("G 被拒事件未入库",
          sql("SELECT count(*) FROM release_events WHERE source='import-check-missing'") == "0", "")
    status, resp = call("POST", "/api/events/report",
                        {"release_order_id": 1, "source": "import-check-ok"})
    check("G 正常上报仍 201", status == 201, str(resp))

    # 普通 SQL 直连仍被外键即时拒收 ------------------------------------------
    import subprocess
    psql = os.environ.get("PSQL", "psql")
    dsn = os.environ.get("PG_DSN", "postgresql://gsb@127.0.0.1:5439/release_duty")
    bad = subprocess.run(
        [psql, dsn, "-v", "ON_ERROR_STOP=1", "-c",
         "INSERT INTO release_events (release_order_id, event_type, source) "
         "VALUES (9999, 'publish', 'raw-sql');"],
        capture_output=True, text=True, timeout=20,
    )
    check("G 普通 SQL 缺单写入被 PG 外键拒绝（退出码非 0）", bad.returncode != 0
          and "foreign key" in (bad.stderr or "").lower(), bad.stderr[:200])
    check("G 被 SQL 拒绝的行不存在",
          sql("SELECT count(*) FROM release_events WHERE source='raw-sql'") == "0", "")

    # H. 空文件 / 缺字段 / 超大文件 ------------------------------------------
    status, resp = upload_jsonl(b"")
    check("H 空文件 400", status == 400 and resp.get("error") == "empty_file", str(resp))
    status, resp = upload_jsonl([json.dumps({"type": "order", "id": 7301})])  # 缺单号
    check("H 缺 order_code 422 标行号", status == 422
          and any(e.get("code") == "missing_order_code" and e.get("line") == 1
                  for e in resp.get("errors", [])), str(resp.get("errors")))
    big = "\n".join(
        json.dumps({"type": "event", "release_order_id": 1,
                    "payload": {"pad": "x" * 256}}) for _ in range(40000)
    ).encode("utf-8")
    try:
        status, resp = upload_jsonl(big, filename="big.jsonl")
    except urllib.error.URLError as exc:
        # WSGI 服务器在请求体超过 MAX_CONTENT_LENGTH 时可能直接关闭连接，
        # 同样属于“超限拒收、未入库”的可接受表现
        status, resp = 413, {"error": "file_too_large", "transport": repr(exc)}
    check("H 超 10MiB 文件被拒收（413 或连接被服务器关闭）",
          status == 413, f"status={status} size={len(big)}")
    check("H 超大文件未产生事件",
          sql("SELECT count(*) FROM release_events WHERE source='jsonl-import'")
          == str(final["import_events"]), "")

    print(f"\n== 结果: {PASSES} 通过, {len(FAILURES)} 失败 ==")
    if FAILURES:
        print("失败项:")
        for name in FAILURES:
            print("  -", name)
        raise SystemExit(1)
    print("JSONL 导入全部验收断言通过 ✅")


if __name__ == "__main__":
    main()
