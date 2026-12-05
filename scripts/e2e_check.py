#!/usr/bin/env python3
"""端到端验收脚本：针对运行中的值班页（默认 http://127.0.0.1:8000）
按任务要求的完整链路断言：

  1. 外键存在且初始为 NOT VALID（convalidated=false）
  2. 试报缺单事件 -> 409 foreign_key_violation，不入库
  3. 正常上报 -> 201 入库
  4. 看到 4 条旧孤儿
  5. 故障注入批次：第 2 条隔离写入报错；第 1/3/4 条实际隔离，第 2 条留原表
  6. 补录失败事件对应的发布单（ID=9002）
  7. 重试同一批：已隔离的不重复隔离，已补单的留在原表
  8. 整批退回：发布单仍缺的被外键挡在隔离表
  9. 补齐其余发布单后整批退回成功
 10. 原表无孤儿 -> 网页发起 VALIDATE -> pg_constraint.convalidated=true
 11. 再次重试隔离 -> 全部跳过，绝不重复隔离

用法：BASE_URL=http://127.0.0.1:8000 python3 scripts/e2e_check.py
"""

import json
import os
import sys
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


def result_map(batch):
    return {r["id"]: r for r in (batch or {}).get("results", [])}


def main():
    print(f"== 目标服务: {BASE} ==")

    status, health = call("GET", "/healthz")
    check("healthz 200", status == 200 and health.get("ok") is True, f"status={status} body={health}")

    # 1. 外键初始状态 -------------------------------------------------------
    status, fkresp = call("GET", "/api/fk/status")
    fk = fkresp.get("fk", {})
    c = fk.get("constraint") or {}
    check("GET /api/fk/status 200", status == 200, f"status={status}")
    check("存在 fk_release_events_release_order", c.get("name") == "fk_release_events_release_order", str(c))
    check("初始 convalidated=false（NOT VALID，旧孤儿保留）", c.get("validated") is False, str(c.get("validated")))
    check("约束定义含 NOT VALID", "NOT VALID" in (c.get("definition") or ""), c.get("definition"))
    check("初始孤儿数=4", fk.get("orphan_count") == 4, f"orphan_count={fk.get('orphan_count')}")
    check("初始隔离数=0", fk.get("quarantine_count") == 0, f"q={fk.get('quarantine_count')}")

    # 2. 试报缺单事件 -> 立即拒收 ------------------------------------------
    status, resp = call("POST", "/api/events/report",
                        {"release_order_id": 9999, "event_type": "publish", "source": "e2e-missing"})
    check("缺单事件上报返回 409", status == 409, f"status={status} body={resp}")
    check("错误码 foreign_key_violation", resp.get("error") == "foreign_key_violation", str(resp.get("error")))
    check("PG 错误信息提到外键", "foreign key" in (resp.get("detail", {}).get("pg_error", "")).lower(),
          str(resp.get("detail")))

    # 3. 正常上报 -----------------------------------------------------------
    status, resp = call("POST", "/api/events/report",
                        {"release_order_id": 1, "event_type": "publish",
                         "payload": {"e2e": True}, "source": "e2e-ok"})
    check("正常事件上报 201", status == 201, f"status={status} body={resp}")
    check("正常事件返回 id", bool((resp.get("event") or {}).get("id")), str(resp)[:200])

    status, resp = call("POST", "/api/events/report",
                        {"order_code": "REL-2026-0001", "event_type": "published"})
    check("按 order_code 上报 201", status == 201, f"status={status} body={resp}")

    # 4. 孤儿列表 -----------------------------------------------------------
    status, state_resp = call("GET", "/api/state")
    state = state_resp["state"]
    orphan_ids = [e["id"] for e in state["orphan_events"]]
    check("孤儿事件恰为 101..104", orphan_ids == [101, 102, 103, 104], str(orphan_ids))

    # 5. 故障注入隔离批次 ----------------------------------------------------
    status, resp = call("POST", "/api/quarantine",
                        {"ids": [101, 102, 103, 104], "fault_inject": True, "operator": "e2e"})
    check("故障批次请求返回 200（逐条结果）", status == 200, f"status={status} body={resp}")
    batch = resp.get("batch", {})
    rm = result_map(batch)
    check("批次号存在", bool(batch.get("batch_id")), str(batch)[:200])
    check("101 已隔离", rm[101]["outcome"] == "quarantined", rm.get(101, {}).get("detail"))
    check("102 第2条写入失败", rm[102]["outcome"] == "write_failed", rm.get(102, {}).get("detail"))
    check("102 失败原因是故障注入触发器",
          "FAULT_INJECTION" in rm[102].get("detail", "") or "第 2 条" in rm[102].get("detail", ""),
          rm.get(102, {}).get("detail"))
    check("103 已隔离（故障未波及后续）", rm[103]["outcome"] == "quarantined", rm.get(103, {}).get("detail"))
    check("104 已隔离", rm[104]["outcome"] == "quarantined", rm.get(104, {}).get("detail"))
    check("批次计数 quarantined=3 / write_failed=1",
          batch.get("counts", {}).get("quarantined") == 3
          and batch.get("counts", {}).get("write_failed") == 1,
          str(batch.get("counts")))
    batch_id = batch["batch_id"]

    # 6. 落库真实状态核对 ----------------------------------------------------
    status, state_resp = call("GET", "/api/state")
    state = state_resp["state"]
    q_ids = sorted(q["id"] for q in state["quarantine_events"])
    o_ids = [e["id"] for e in state["orphan_events"]]
    check("隔离表实际为 [101,103,104]", q_ids == [101, 103, 104], str(q_ids))
    check("原表剩余孤儿仅 102（失败事件留在原表）", o_ids == [102], str(o_ids))

    # 7. 补录 102 引用的发布单 9002 ------------------------------------------
    status, resp = call("POST", "/api/orders",
                        {"id": 9002, "order_code": "REL-2026-9002", "title": "E2E 补录发布单 B"})
    check("补录发布单 9002 返回 201", status == 201, f"status={status} body={resp}")

    # 8. 重试同一批 ----------------------------------------------------------
    status, resp = call("POST", "/api/quarantine",
                        {"ids": [101, 102, 103, 104], "fault_inject": False, "operator": "e2e-retry"})
    check("重试请求 200", status == 200, f"status={status} body={resp}")
    rb = resp.get("batch", {})
    rrm = result_map(rb)
    check("重试：101 已在隔离表->跳过", rrm[101]["outcome"] == "already_quarantined", rrm[101].get("detail"))
    check("重试：102 发布单已补齐->留在原表", rrm[102]["outcome"] == "order_resolved", rrm[102].get("detail"))
    check("重试：103 已在隔离表->跳过", rrm[103]["outcome"] == "already_quarantined", rrm[103].get("detail"))
    check("重试：104 已在隔离表->跳过", rrm[104]["outcome"] == "already_quarantined", rrm[104].get("detail"))
    check("重试没有新隔离（quarantined=0）", rb.get("counts", {}).get("quarantined", 0) == 0, str(rb.get("counts")))

    status, state_resp = call("GET", "/api/state")
    state = state_resp["state"]
    q_ids = sorted(q["id"] for q in state["quarantine_events"])
    check("重试后隔离表仍为 [101,103,104]（不重复隔离）", q_ids == [101, 103, 104], str(q_ids))
    check("重试后原表孤儿清零（102 已补单）", state["fk"]["orphan_count"] == 0,
          f"orphan={state['fk']['orphan_count']}")

    # 9. 整批退回：9001/9003/9004 仍缺失 -> 被外键挡下 ----------------------
    status, resp = call("POST", f"/api/quarantine/batches/{batch_id}/return", {})
    check("整批退回请求 200（逐条结果）", status == 200, f"status={status} body={resp}")
    br = result_map(resp.get("batch", {}))
    blocked = [i for i in (101, 103, 104) if br.get(i, {}).get("outcome") == "return_blocked"]
    check("缺单的 101/103/104 退回均被外键拒绝并留在隔离表", blocked == [101, 103, 104],
          str({i: br.get(i, {}).get("outcome") for i in (101, 103, 104)}))
    check("退回被拒的 PG 原因确为 foreign key 约束",
          all("foreign key" in br.get(i, {}).get("detail", "").lower() for i in (101, 103, 104)),
          str({i: br.get(i, {}).get("detail", "")[:220] for i in (101, 103, 104)}))
    status, state_resp = call("GET", "/api/state")
    check("退回被拒后隔离表仍是 [101,103,104]",
          sorted(q["id"] for q in state_resp["state"]["quarantine_events"]) == [101, 103, 104], "")

    # 10. 补齐其余发布单后整批退回成功 ---------------------------------------
    for oid, code, title in [
        (9001, "REL-2026-9001", "E2E 补录发布单 A"),
        (9003, "REL-2026-9003", "E2E 补录发布单 C"),
        (9004, "REL-2026-9004", "E2E 补录发布单 D"),
    ]:
        s, r = call("POST", "/api/orders", {"id": oid, "order_code": code, "title": title})
        check(f"补录发布单 {oid} 201", s == 201, f"status={s} body={r}")

    status, resp = call("POST", f"/api/quarantine/batches/{batch_id}/return", {})
    check("补齐后整批退回请求 200", status == 200, f"status={status} body={resp}")
    br = result_map(resp.get("batch", {}))
    returned = [i for i in (101, 103, 104) if br.get(i, {}).get("outcome") == "returned"]
    check("101/103/104 全部成功退回原表", returned == [101, 103, 104],
          str({i: br.get(i, {}).get("outcome") for i in (101, 103, 104)}))

    status, state_resp = call("GET", "/api/state")
    state = state_resp["state"]
    check("隔离表已清空", len(state["quarantine_events"]) == 0,
          str([q["id"] for q in state["quarantine_events"]]))
    original_ids = [e["id"] for e in state["recent_events"]]
    check("退回的 101/103/104 回到原表最近事件中",
          all(i in original_ids for i in (101, 103, 104)), str(original_ids[:15]))
    check("原表孤儿仍为 0", state["fk"]["orphan_count"] == 0, str(state["fk"]["orphan_count"]))

    # 11. 网页发起外键验证 ----------------------------------------------------
    status, resp = call("POST", "/api/fk/validate", {})
    check("VALIDATE 请求 200", status == 200, f"status={status} body={resp}")
    check("验证后 convalidated=true", (resp.get("fk", {}).get("constraint") or {}).get("validated") is True,
          str(resp.get("fk", {}).get("constraint")))

    status, fkresp = call("GET", "/api/fk/status")
    check("GET /api/fk/status 显示 convalidated=true（PG 实际状态）",
          (fkresp.get("fk", {}).get("constraint") or {}).get("validated") is True, str(fkresp)[:300])

    # 12. 最终重试隔离：全部因发布单存在而留在原表，绝不重复 ------------------
    status, resp = call("POST", "/api/quarantine",
                        {"ids": [101, 102, 103, 104], "fault_inject": False})
    rb = resp.get("batch", {})
    rrm = result_map(rb)
    check("最终重试四条均 order_resolved（留在原表）",
          all(rrm[i]["outcome"] == "order_resolved" for i in (101, 102, 103, 104)),
          str({i: rrm[i]["outcome"] for i in (101, 102, 103, 104)}))
    status, state_resp = call("GET", "/api/state")
    check("最终隔离表仍为空", state_resp["state"]["fk"]["quarantine_count"] == 0, "")

    print(f"\n== 结果: {PASSES} 通过, {len(FAILURES)} 失败 ==")
    if FAILURES:
        print("失败项:")
        for name in FAILURES:
            print("  -", name)
        sys.exit(1)
    print("全部验收断言通过 ✅")


if __name__ == "__main__":
    main()
