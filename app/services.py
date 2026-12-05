"""值班处置核心业务逻辑。

所有写操作都以“每个事件一个独立事务”为边界：
- 单条事件失败只回滚它自己，不影响同批已提交的事件；
- 隔离 = 隔离表 INSERT + 原表 DELETE（同一事务），失败则原表不动；
- 重试时以数据库真实状态重新核对，已在隔离表 / 发布单已补齐的事件自动跳过，
  因此不会重复隔离。
"""

from __future__ import annotations

import json
import threading
import uuid
from collections import Counter
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg2
from psycopg2.extras import Json, execute_values

from .db import dict_cursor, transaction

FK_CONSTRAINT = "fk_release_events_release_order"
FK_TABLE = "release_events"

# JSONL 批量导入：单文件允许的最大字节数（值班补交文件，10MiB 足够）
JSONL_MAX_BYTES = 10 * 1024 * 1024
IMPORT_SOURCE = "jsonl-import"

# 测试钩子（生产路径永不 arm，无任何影响）：
# arm 后，导入事务拿到发布单表锁会置位 lock_acquired 并阻塞等待 proceed，
# 用于确定性地复现“导入持锁期间值班员同时补单”的交错。
_import_lock_acquired = threading.Event()
_import_proceed = threading.Event()
_import_hook_armed = False


def arm_import_test_hook() -> None:
    global _import_hook_armed
    reset_import_test_hooks()
    _import_hook_armed = True


def reset_import_test_hooks() -> None:
    global _import_hook_armed
    _import_hook_armed = False
    _import_lock_acquired.clear()
    _import_proceed.clear()


class JsonlImportError(Exception):
    """JSONL 导入在解析或全量校验阶段失败：整批不入库，errors 标出出错行。"""

    def __init__(self, errors: list[dict[str, Any]]):
        super().__init__("JSONL 导入校验失败，整批未入库")
        self.errors = errors


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail


# ---------------------------------------------------------------------------
# 序列化辅助
# ---------------------------------------------------------------------------

def jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return float(value)
    return value


# ---------------------------------------------------------------------------
# 外键真实状态（直接读 pg_constraint / pg_get_constraintdef）
# ---------------------------------------------------------------------------

def get_fk_status(conn) -> dict[str, Any]:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT c.conname                                   AS name,
                   c.convalidated                              AS validated,
                   c.conislocal                                AS is_local,
                   c.condeferrable                             AS deferrable,
                   c.condeferred                               AS deferred,
                   pg_get_constraintdef(c.oid)                 AS definition,
                   ns.nspname                                  AS schema_name,
                   cl.relname                                  AS table_name
            FROM pg_constraint c
            JOIN pg_class cl ON cl.oid = c.conrelid
            JOIN pg_namespace ns ON ns.oid = cl.relnamespace
            WHERE c.contype = 'f' AND cl.relname = %s
            ORDER BY c.conname
            """,
            (FK_TABLE,),
        )
        constraints = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT count(*) AS total,
                   count(*) FILTER (
                       WHERE e.release_order_id IS NULL
                          OR NOT EXISTS (
                              SELECT 1 FROM release_orders o
                              WHERE o.id = e.release_order_id
                          )
                   ) AS orphan_count
            FROM release_events e
            """
        )
        counts = dict(cur.fetchone())

        cur.execute("SELECT count(*) AS n FROM quarantine_events")
        quarantine_count = dict(cur.fetchone())["n"]

        cur.execute("SELECT count(*) AS n FROM release_orders")
        order_count = dict(cur.fetchone())["n"]

    primary = next((c for c in constraints if c["name"] == FK_CONSTRAINT), None)
    return {
        "constraint": jsonable(primary),
        "all_foreign_keys": jsonable(constraints),
        "release_event_total": counts["total"],
        "orphan_count": counts["orphan_count"],
        "quarantine_count": quarantine_count,
        "release_order_count": order_count,
    }


def validate_foreign_key(conn) -> dict[str, Any]:
    """在网页发起 ALTER TABLE ... VALIDATE CONSTRAINT。

    若原表仍有孤儿，PostgreSQL 会直接报错且 convalidated 保持 false。
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"ALTER TABLE public.{FK_TABLE} "
                f"VALIDATE CONSTRAINT {FK_CONSTRAINT}"
            )
        conn.commit()
    except psycopg2.Error as exc:
        conn.rollback()
        raise ApiError(
            409,
            "fk_validation_failed",
            "外键验证失败：原表仍存在找不到发布单的事件，PostgreSQL 拒绝将约束标记为已验证",
            {"pg_error": str(exc).strip()},
        ) from exc
    return get_fk_status(conn)


# ---------------------------------------------------------------------------
# 发布单补录
# ---------------------------------------------------------------------------

def create_release_order(conn, payload: dict[str, Any], operator: str = "duty-page") -> dict:
    code = (payload.get("order_code") or "").strip()
    title = (payload.get("title") or "").strip()
    raw_id = payload.get("id")
    if not code:
        raise ApiError(400, "bad_request", "发布单号 order_code 不能为空")

    oid = None
    if raw_id not in (None, "",):
        try:
            oid = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "bad_request", "发布单 ID 必须是整数") from exc
        if oid <= 0:
            raise ApiError(400, "bad_request", "发布单 ID 必须为正整数")

    try:
        with dict_cursor(conn) as cur:
            cur.execute(
                """
                INSERT INTO release_orders (id, order_code, title)
                VALUES (COALESCE(%s, nextval(pg_get_serial_sequence('release_orders','id'))),
                        %s, %s)
                RETURNING id, order_code, title, created_at
                """,
                (oid, code, title),
            )
            order = dict(cur.fetchone())
        conn.commit()
    except psycopg2.errors.UniqueViolation as exc:
        conn.rollback()
        raise ApiError(
            409,
            "duplicate_release_order",
            f"发布单已存在（ID 或单号冲突）：{code}",
            {"pg_error": str(exc).strip()},
        ) from exc
    except psycopg2.Error as exc:
        conn.rollback()
        raise ApiError(500, "db_error", "补录发布单失败", {"pg_error": str(exc).strip()}) from exc

    return jsonable(order)


# ---------------------------------------------------------------------------
# 事件上报（外部写入入口；外键在这里立即拦截缺单事件）
# ---------------------------------------------------------------------------

def report_event(conn, payload: dict[str, Any]) -> dict:
    order_id = payload.get("release_order_id")
    order_code = (payload.get("order_code") or "").strip() or None
    event_type = (payload.get("event_type") or "publish").strip()
    source = (payload.get("source") or "report-api").strip()
    event_payload = payload.get("payload")
    if event_payload is None:
        event_payload = {}
    if isinstance(event_payload, str):
        try:
            event_payload = json.loads(event_payload)
        except json.JSONDecodeError as exc:
            raise ApiError(400, "bad_request", "payload 必须是合法 JSON") from exc

    if order_id in (None, "") and not order_code:
        raise ApiError(
            400,
            "bad_request",
            "上报事件必须提供 release_order_id 或 order_code（外键要求事件归属发布单）",
        )

    try:
        if order_id not in (None, ""):
            order_id = int(order_id)
        else:
            with dict_cursor(conn) as cur:
                cur.execute(
                    "SELECT id FROM release_orders WHERE order_code = %s",
                    (order_code,),
                )
                row = cur.fetchone()
            if row is None:
                # 显式给出一个不存在的 id，让外键给出与直连一致的拒收错误
                order_id = -1
            else:
                order_id = row["id"]
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "bad_request", "release_order_id 必须是整数") from exc

    try:
        with dict_cursor(conn) as cur:
            cur.execute(
                """
                INSERT INTO release_events
                    (release_order_id, event_type, payload, source)
                VALUES (%s, %s, %s, %s)
                RETURNING id, event_uuid, release_order_id, event_type,
                          payload, source, created_at
                """,
                (order_id, event_type, Json(event_payload), source),
            )
            event = dict(cur.fetchone())
        conn.commit()
    except psycopg2.errors.ForeignKeyViolation as exc:
        conn.rollback()
        raise ApiError(
            409,
            "foreign_key_violation",
            "数据库外键拒收：找不到对应的发布单，事件未入库",
            {"pg_error": str(exc).strip()},
        ) from exc
    except psycopg2.Error as exc:
        conn.rollback()
        raise ApiError(500, "db_error", "事件上报失败", {"pg_error": str(exc).strip()}) from exc

    return jsonable(event)


# ---------------------------------------------------------------------------
# 值班页状态聚合
# ---------------------------------------------------------------------------

def get_duty_state(conn) -> dict[str, Any]:
    fk = get_fk_status(conn)
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT o.id, o.order_code, o.title, o.created_at,
                   (SELECT count(*) FROM release_events e
                      WHERE e.release_order_id = o.id) AS event_count
            FROM release_orders o
            ORDER BY o.id
            """
        )
        orders = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT e.id, e.event_uuid, e.release_order_id, e.event_type,
                   e.payload, e.source, e.created_at,
                   o.order_code AS order_code
            FROM release_events e
            LEFT JOIN release_orders o ON o.id = e.release_order_id
            WHERE e.release_order_id IS NULL OR o.id IS NULL
            ORDER BY e.id
            """
        )
        orphans = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT e.id, e.event_uuid, e.release_order_id, e.event_type,
                   e.payload, e.source, e.created_at, o.order_code
            FROM release_events e
            LEFT JOIN release_orders o ON o.id = e.release_order_id
            ORDER BY e.id DESC
            LIMIT 30
            """
        )
        recent_events = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT q.id, q.event_uuid, q.release_order_id, q.event_type,
                   q.payload, q.source, q.original_created_at,
                   q.quarantined_at, q.batch_id, q.reason,
                   b.fault_injected AS batch_fault_injected,
                   b.requested_by   AS batch_requested_by
            FROM quarantine_events q
            LEFT JOIN quarantine_batches b ON b.id = q.batch_id
            ORDER BY q.quarantined_at DESC, q.id DESC
            """
        )
        quarantined = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT b.id, b.created_at, b.requested_by, b.fault_injected,
                   b.selected_count, b.note,
                   (SELECT count(*) FROM quarantine_events q
                      WHERE q.batch_id = b.id) AS remaining_in_quarantine,
                   (SELECT count(*) FROM quarantine_event_log l
                      WHERE l.batch_id = b.id AND l.action = 'quarantine'
                        AND l.outcome = 'moved') AS moved_count,
                   (SELECT count(*) FROM quarantine_event_log l
                      WHERE l.batch_id = b.id AND l.action = 'quarantine'
                        AND l.outcome = 'write_failed') AS failed_count
            FROM quarantine_batches b
            ORDER BY b.created_at DESC, b.id DESC
            LIMIT 20
            """
        )
        batches = [dict(r) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT l.id, l.created_at, l.batch_id, l.event_id, l.action,
                   l.outcome, l.detail, l.operator
            FROM quarantine_event_log l
            ORDER BY l.id DESC
            LIMIT 40
            """
        )
        logs = [dict(r) for r in cur.fetchall()]

    return jsonable(
        {
            "fk": fk,
            "orders": orders,
            "orphan_events": orphans,
            "recent_events": recent_events,
            "quarantine_events": quarantined,
            "batches": batches,
            "logs": logs,
        }
    )


# ---------------------------------------------------------------------------
# 隔离批次
# ---------------------------------------------------------------------------

def _normalize_ids(raw_ids: Any) -> list[int]:
    ids: list[int] = []
    for raw in raw_ids or []:
        try:
            eid = int(raw)
        except (TypeError, ValueError):
            continue
        if eid > 0 and eid not in ids:
            ids.append(eid)
    return ids


def _write_log(cur, batch_id, event_id, action, outcome, detail, operator):
    cur.execute(
        """
        INSERT INTO quarantine_event_log
            (batch_id, event_id, action, outcome, detail, operator)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (batch_id, event_id, action, outcome, detail[:2000] if detail else None, operator),
    )


def _quarantine_one(conn, eid: int, batch_id: uuid.UUID,
                    fault_inject: bool, write_seq: int, operator: str) -> dict:
    """单个事件的隔离事务。返回逐条结果，不向外抛数据库异常。"""
    try:
        with dict_cursor(conn) as cur:
            cur.execute(
                """
                SELECT id, event_uuid, release_order_id, event_type, payload,
                       source, created_at
                FROM release_events
                WHERE id = %s
                FOR UPDATE
                """,
                (eid,),
            )
            event = cur.fetchone()

            if event is None:
                # 原表已没有该行：可能已被之前的批次隔离（重试场景）
                cur.execute(
                    "SELECT batch_id FROM quarantine_events WHERE id = %s",
                    (eid,),
                )
                qrow = cur.fetchone()
                conn.commit()
                where = f"（隔离批次 {qrow['batch_id']}）" if qrow else ""
                return {
                    "id": eid,
                    "outcome": "already_quarantined",
                    "detail": f"事件 {eid} 已不在原表、且已在隔离表{where}，跳过，不重复隔离",
                }

            if event["release_order_id"] is not None:
                cur.execute(
                    "SELECT 1 FROM release_orders WHERE id = %s",
                    (event["release_order_id"],),
                )
                if cur.fetchone() is not None:
                    conn.commit()
                    return {
                        "id": eid,
                        "outcome": "order_resolved",
                        "detail": (
                            f"提交时重新核对：发布单 {event['release_order_id']} 已补录存在，"
                            "事件留在原表"
                        ),
                    }

            # 仍为孤儿：执行隔离写入。故障注入只在第 2 次实际写入时触发。
            if fault_inject:
                cur.execute("SET LOCAL app.quarantine_fault_armed = 'on'")
                cur.execute(f"SET LOCAL app.quarantine_write_seq = {int(write_seq)}")

            cur.execute(
                """
                INSERT INTO quarantine_events
                    (id, event_uuid, release_order_id, event_type, payload,
                     source, original_created_at, batch_id, reason)
                VALUES
                    (%(id)s, %(event_uuid)s, %(release_order_id)s, %(event_type)s,
                     %(payload)s, %(source)s, %(created_at)s, %(batch_id)s,
                     'orphan_release_order')
                """,
                {
                    "id": event["id"],
                    "event_uuid": event["event_uuid"],
                    "release_order_id": event["release_order_id"],
                    "event_type": event["event_type"],
                    "payload": Json(event["payload"])
                    if not isinstance(event["payload"], Json)
                    else event["payload"],
                    "source": event["source"],
                    "created_at": event["created_at"],
                    "batch_id": batch_id,
                },
            )
            cur.execute("DELETE FROM release_events WHERE id = %s", (eid,))
            _write_log(
                cur, batch_id, eid, "quarantine", "moved",
                "旧孤儿事件移入隔离表", operator,
            )
        conn.commit()
        return {
            "id": eid,
            "outcome": "quarantined",
            "detail": f"事件 {eid} 已移入隔离表（批次 {str(batch_id)[:8]}）",
        }
    except Exception as exc:  # noqa: BLE001 - 逐条隔离必须兜底并回滚本事件
        conn.rollback()
        pg_detail = str(exc).strip()
        try:
            with dict_cursor(conn) as cur:
                _write_log(
                    cur, batch_id, eid, "quarantine", "write_failed",
                    f"{type(exc).__name__}: {pg_detail}", operator,
                )
            conn.commit()
        except Exception:  # noqa: BLE001
            conn.rollback()
        return {
            "id": eid,
            "outcome": "write_failed",
            "detail": f"隔离写入失败，事件 {eid} 留在原表：{pg_detail}",
            "error_type": type(exc).__name__,
        }


def run_quarantine(conn, raw_ids: Any, fault_inject: bool = False,
                   operator: str = "duty-page") -> dict:
    ids = _normalize_ids(raw_ids)
    if not ids:
        raise ApiError(400, "bad_request", "未选择任何事件")

    batch_id = uuid.uuid4()
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            INSERT INTO quarantine_batches
                (id, requested_by, fault_injected, selected_count, note)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                batch_id,
                operator,
                bool(fault_inject),
                len(ids),
                "网页故障注入：第 2 条隔离写入报错" if fault_inject else None,
            ),
        )
    conn.commit()

    results: list[dict] = []
    write_seq = 0
    for eid in ids:
        # seq 只在“真正尝试写隔离表”时递增（跳过的事件不占用序号）
        attempt_seq = write_seq + 1
        item = _quarantine_one(
            conn, eid, batch_id, bool(fault_inject), attempt_seq, operator
        )
        if item["outcome"] in ("quarantined", "write_failed"):
            write_seq += 1
        results.append(item)

    counts = dict(Counter(r["outcome"] for r in results))
    return jsonable(
        {
            "batch_id": str(batch_id),
            "fault_injected": bool(fault_inject),
            "selected": len(ids),
            "results": results,
            "counts": counts,
        }
    )


# ---------------------------------------------------------------------------
# 批次 / 单条退回原表
# ---------------------------------------------------------------------------

def _return_one(conn, qid: int, operator: str) -> dict:
    try:
        with dict_cursor(conn) as cur:
            cur.execute("SELECT * FROM quarantine_events WHERE id = %s FOR UPDATE", (qid,))
            q = cur.fetchone()
            if q is None:
                conn.commit()
                return {"id": qid, "outcome": "absent", "detail": f"隔离表中没有事件 {qid}"}

            # 退回原表时外键同样生效：若发布单仍缺失，INSERT 被拒，本事件留在隔离表。
            # payload 从 jsonb 读回是 dict，必须用 Json 适配器再写回。
            payload = q["payload"]
            if not isinstance(payload, Json):
                payload = Json(payload)
            params = {
                "id": q["id"],
                "event_uuid": q["event_uuid"],
                "release_order_id": q["release_order_id"],
                "event_type": q["event_type"],
                "payload": payload,
                "source": q["source"],
                "original_created_at": q["original_created_at"],
            }
            cur.execute(
                """
                INSERT INTO release_events
                    (id, event_uuid, release_order_id, event_type, payload,
                     source, created_at)
                VALUES
                    (%(id)s, %(event_uuid)s, %(release_order_id)s, %(event_type)s,
                     %(payload)s, %(source)s, %(original_created_at)s)
                """,
                params,
            )
            cur.execute("DELETE FROM quarantine_events WHERE id = %s", (qid,))
            _write_log(
                cur, q["batch_id"], qid, "return", "returned",
                "隔离事件随批次退回原表", operator,
            )
        conn.commit()
        return {"id": qid, "outcome": "returned", "detail": f"事件 {qid} 已退回原表"}
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        pg_detail = str(exc).strip()
        try:
            with dict_cursor(conn) as cur:
                _write_log(
                    cur, None, qid, "return", "return_blocked",
                    f"{type(exc).__name__}: {pg_detail}", operator,
                )
            conn.commit()
        except Exception:  # noqa: BLE001
            conn.rollback()
        return {
            "id": qid,
            "outcome": "return_blocked",
            "detail": (
                f"退回失败，事件 {qid} 留在隔离表：{pg_detail}"
            ),
            "error_type": type(exc).__name__,
        }


def return_quarantine_batch(conn, batch_id_raw: str, raw_ids: Any = None,
                            operator: str = "duty-page") -> dict:
    try:
        batch_id = uuid.UUID(str(batch_id_raw))
    except (ValueError, AttributeError) as exc:
        raise ApiError(400, "bad_request", "批次 ID 不是合法 UUID") from exc

    ids = _normalize_ids(raw_ids) if raw_ids else []
    if not ids:
        with dict_cursor(conn) as cur:
            cur.execute(
                "SELECT id FROM quarantine_events WHERE batch_id = %s ORDER BY id",
                (batch_id,),
            )
            ids = [r["id"] for r in cur.fetchall()]

    if not ids:
        raise ApiError(404, "not_found", f"批次 {batch_id} 在隔离表中已没有事件（可能已全部退回）")

    results = [_return_one(conn, qid, operator) for qid in ids]
    counts = dict(Counter(r["outcome"] for r in results))
    return jsonable(
        {"batch_id": str(batch_id), "results": results, "counts": counts}
    )


def return_quarantine_event(conn, event_id_raw: str, operator: str = "duty-page") -> dict:
    try:
        qid = int(event_id_raw)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "bad_request", "事件 ID 必须是整数") from exc
    result = _return_one(conn, qid, operator)
    return jsonable(result)


# ---------------------------------------------------------------------------
# JSON Lines 补交文件批量导入（发布单 + 事件混排，整批原子）
# ---------------------------------------------------------------------------
#
# 文件每行一个 JSON 对象，两种记录：
#   发布单：{"type":"order", "id": 9001, "order_code": "REL-...", "title": "..."}
#   事件：  {"type":"event", "release_order_id": 9001, "event_type": "published",
#            "payload": {...}}   （或用 order_code 引用发布单）
#
# 语义：
#   * 事件可以排在对应发布单之前，也可以引用库里已有的单；
#   * 已存在的发布单只有 ID 与单号同时相同才沿用；任一项撞到别的单即整批失败；
#   * 读完整份文件仍有事件找不到发布单，同样整批失败；
#   * 任何错误都标注行号，整批不入库；成功时单事务提交，返回实际新增单数/事件数。

_ORDER_TYPES = {"order", "release_order"}
_EVENT_TYPES = {"event", "release_event"}


def _first_present(obj: dict, *keys):
    for key in keys:
        if key in obj and obj[key] is not None:
            return obj[key]
    return None


def _as_order_id(value, line_no: int, errors: list, field: str = "id"):
    try:
        oid = int(value)
    except (TypeError, ValueError):
        errors.append({"line": line_no, "code": "bad_order_id",
                       "message": f"发布单 {field} 必须是整数，收到：{value!r}"})
        return None
    if oid <= 0:
        errors.append({"line": line_no, "code": "bad_order_id",
                       "message": f"发布单 {field} 必须是正整数，收到：{oid}"})
        return None
    return oid


def parse_jsonl(raw_bytes: bytes) -> list[dict[str, Any]]:
    """逐行解析 JSONL，返回带行号的记录列表。任何解析错误都记录行号并中止。"""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonlImportError([{
            "line": 0,
            "code": "encoding_error",
            "message": f"文件不是合法 UTF-8 文本：{exc}",
        }]) from exc

    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            # 空行不计入记录，保留行号语义
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append({
                "line": idx,
                "code": "invalid_json",
                "message": f"不是合法 JSON：{exc.msg}（第 {exc.lineno} 行第 {exc.colno} 列）",
            })
            continue
        if not isinstance(obj, dict):
            errors.append({
                "line": idx,
                "code": "invalid_record",
                "message": "每行必须是一个 JSON 对象（{}），收到数组或标量",
            })
            continue
        obj["_line"] = idx
        records.append(obj)

    if errors:
        raise JsonlImportError(errors)
    return records


def _validate_and_plan(records: list[dict[str, Any]]) -> dict[str, Any]:
    """纯内存校验 + 形成写入计划。此阶段不访问数据库。"""
    errors: list[dict[str, Any]] = []
    order_rows: list[dict[str, Any]] = []          # 待插入/比对的发布单
    event_rows: list[dict[str, Any]] = []          # 待插入的事件
    file_orders_by_id: dict[int, dict] = {}        # 文件内发布单（按 ID）
    file_codes: dict[str, int] = {}                # 单号 -> 首次出现行

    for rec in records:
        line_no = rec["_line"]
        rec_type = str(_first_present(rec, "type", "record_type", "kind") or "").strip().lower()

        if rec_type in _ORDER_TYPES:
            oid = _as_order_id(_first_present(rec, "id", "release_order_id", "order_id"),
                               line_no, errors)
            code = str(_first_present(rec, "order_code", "code", "order_no") or "").strip()
            title = str(_first_present(rec, "title", "name") or "").strip()
            if not code:
                errors.append({"line": line_no, "code": "missing_order_code",
                               "message": "发布单记录缺少 order_code"})
            if oid is None or not code:
                continue

            if oid in file_orders_by_id:
                prev = file_orders_by_id[oid]
                if prev["order_code"] != code:
                    errors.append({
                        "line": line_no, "code": "duplicate_id_conflict",
                        "message": (f"发布单 ID {oid} 在第 {prev['_line']} 行已用于单号 "
                                    f"{prev['order_code']!r}，本行单号 {code!r} 与之冲突"),
                    })
                    continue
                # ID + 单号完全相同：幂等沿用，不重复插入
                continue
            if code in file_codes:
                errors.append({
                    "line": line_no, "code": "duplicate_code_conflict",
                    "message": (f"单号 {code!r} 已在第 {file_codes[code]} 行用于另一个发布单 ID，"
                                f"本行 ID {oid} 与之冲突"),
                })
                continue

            row = {"id": oid, "order_code": code, "title": title, "_line": line_no}
            file_orders_by_id[oid] = row
            file_codes[code] = line_no
            order_rows.append(row)

        elif rec_type in _EVENT_TYPES:
            raw_oid = _first_present(rec, "release_order_id", "order_id", "id")
            raw_code = str(_first_present(rec, "order_code", "code", "order_no") or "").strip() or None
            event_type = str(_first_present(rec, "event_type", "type_code") or "publish").strip() or "publish"
            payload = _first_present(rec, "payload", "body", "data")
            if payload is None:
                payload = {}
            elif isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except json.JSONDecodeError as exc:
                    errors.append({"line": line_no, "code": "bad_payload",
                                   "message": f"事件 payload 字符串不是合法 JSON：{exc.msg}"})
                    payload = None
            if not isinstance(payload, (dict, list)):
                errors.append({"line": line_no, "code": "bad_payload",
                               "message": "事件 payload 必须是 JSON 对象或数组"})
                payload = None

            oid = None
            id_provided = raw_oid not in (None, "")
            id_parse_failed = False
            if id_provided:
                oid = _as_order_id(raw_oid, line_no, errors, field="release_order_id")
                id_parse_failed = oid is None
            # 显式给了 ID 却解析失败：本行已记录 bad_order_id，直接跳过，
            # 不能静默退回到 order_code，否则会掩盖字段错误。
            if id_parse_failed:
                continue
            if oid is None and not raw_code:
                errors.append({
                    "line": line_no, "code": "missing_order_ref",
                    "message": "事件记录必须提供 release_order_id 或 order_code 以归属发布单",
                })
                continue
            if payload is None:
                continue
            event_rows.append({
                "release_order_id": oid, "order_code": raw_code,
                "event_type": event_type, "payload": payload, "_line": line_no,
            })
        else:
            errors.append({
                "line": line_no, "code": "unknown_record_type",
                "message": (f"无法识别的记录类型 {rec_type!r}："
                            f"type 应为 order（发布单）或 event（事件）"),
            })

    return {"errors": errors, "orders": order_rows, "events": event_rows,
            "file_orders_by_id": file_orders_by_id, "file_codes": file_codes}


def import_jsonl(conn, raw_bytes: bytes, filename: str = "upload.jsonl",
                 operator: str = "duty-page") -> dict[str, Any]:
    """导入 JSONL 补交文件。

    全量校验通过后在单个事务内写入（发布单 -> 推进 identity 序列 -> 事件），
    任何错误抛出 JsonlImportError / ApiError，调用方保证连接回滚、整批不入库。
    """
    if not raw_bytes:
        raise ApiError(400, "empty_file", "上传文件为空")
    if len(raw_bytes) > JSONL_MAX_BYTES:
        raise ApiError(
            413, "file_too_large",
            f"文件超过 {JSONL_MAX_BYTES // (1024 * 1024)} MiB 上限，拒绝导入",
        )

    records = parse_jsonl(raw_bytes)
    if not records:
        raise ApiError(400, "empty_file", "文件中没有任何记录（仅空行）")

    plan = _validate_and_plan(records)
    errors = list(plan["errors"])
    order_rows = plan["orders"]
    event_rows = plan["events"]
    file_orders_by_id = plan["file_orders_by_id"]
    file_codes = plan["file_codes"]

    # 单事务 + 可重复读：导入期间对发布单表取共享行排他锁，
    # 与值班员同时补录发布单（INSERT）互斥，保证“撞单”判断基于提交时刻的真实状态。
    # transaction() 保证任何异常都 rollback，绝不会把拒收批次的部分行落库。
    try:
        with transaction(conn, psycopg2.extensions.ISOLATION_LEVEL_REPEATABLE_READ) as cur:
            cur.execute("LOCK TABLE release_orders IN SHARE ROW EXCLUSIVE MODE")

            # 测试钩子：仅当外部显式 arm 过才暂停，生产环境默认放行
            if _import_hook_armed:
                _import_lock_acquired.set()
                if not _import_proceed.wait(timeout=30):
                    raise ApiError(500, "test_hook_timeout", "导入测试钩子等待超时")

            # ---- 与库内已有发布单撞单核对 -----------------------------------
            # 查询范围必须同时包含：
            #   1) 文件中要导入的发布单 ID/单号（撞单核对）；
            #   2) 事件直接按 ID 引用、但文件未带该发布单的 ID（引用库内已有单）；
            #   3) 事件按单号引用的全部单号。
            event_ref_ids = {
                e["release_order_id"]
                for e in event_rows
                if e["release_order_id"] is not None
            }
            event_ref_codes = {
                e["order_code"] for e in event_rows if e["order_code"]
            }
            ids = list({r["id"] for r in order_rows} | event_ref_ids)
            codes = list({r["order_code"] for r in order_rows} | event_ref_codes)
            db_by_id: dict[int, dict] = {}
            db_by_code: dict[str, dict] = {}
            if ids:
                cur.execute(
                    "SELECT id, order_code, title FROM release_orders WHERE id = ANY(%s)",
                    (ids,),
                )
                for row in cur.fetchall():
                    db_by_id[row["id"]] = dict(row)
            if codes:
                cur.execute(
                    "SELECT id, order_code, title FROM release_orders WHERE order_code = ANY(%s)",
                    (codes,),
                )
                for row in cur.fetchall():
                    db_by_code[row["order_code"]] = dict(row)

            # ---- 与库内已有发布单撞单核对 -----------------------------------
            reusable: set[int] = set()
            for row in order_rows:
                line_no = row["_line"]
                hit_id = db_by_id.get(row["id"])
                hit_code = db_by_code.get(row["order_code"])
                if (
                    hit_id is not None
                    and hit_code is not None
                    and hit_id["id"] == hit_code["id"]
                ):
                    # ID 与单号都指向库内同一张单：沿用，不新增
                    reusable.add(row["id"])
                    continue
                if hit_id is not None:
                    errors.append({
                        "line": line_no, "code": "order_id_taken",
                        "message": (f"发布单 ID {row['id']} 已被库内单号 {hit_id['order_code']!r} 占用，"
                                    f"本文件单号 {row['order_code']!r} 不同，不能沿用，整批拒收"),
                    })
                if hit_code is not None:
                    errors.append({
                        "line": line_no, "code": "order_code_taken",
                        "message": (f"单号 {row['order_code']!r} 已属于库内发布单 ID {hit_code['id']}，"
                                    f"本文件 ID {row['id']} 不同，不能沿用，整批拒收"),
                    })

            # ---- 解析每个事件最终归属的发布单 ID -----------------------------
            resolved_events: list[dict[str, Any]] = []
            for ev in event_rows:
                line_no = ev["_line"]
                oid = ev["release_order_id"]
                if oid is None:
                    # 仅给单号：文件内优先，其次库内
                    found = next(
                        (r for r in file_orders_by_id.values()
                         if r["order_code"] == ev["order_code"]),
                        None,
                    )
                    if found is not None:
                        oid = found["id"]
                    else:
                        hit = db_by_code.get(ev["order_code"])
                        if hit is not None:
                            oid = hit["id"]
                        else:
                            errors.append({
                                "line": line_no, "code": "order_not_found",
                                "message": f"事件引用的单号 {ev['order_code']!r} 在文件与库内均不存在",
                            })
                            continue
                else:
                    in_file = oid in file_orders_by_id
                    in_db = oid in db_by_id
                    if not in_file and not in_db:
                        errors.append({
                            "line": line_no, "code": "order_not_found",
                            "message": f"事件引用的发布单 ID {oid} 在文件与库内均不存在",
                        })
                        continue
                    if ev["order_code"]:
                        # 同时给了 ID 和单号：二者必须指向同一张单
                        target = file_orders_by_id.get(oid) or db_by_id.get(oid)
                        if target is not None and target["order_code"] != ev["order_code"]:
                            errors.append({
                                "line": line_no, "code": "order_ref_conflict",
                                "message": (f"事件同时给出 release_order_id={oid} 与 order_code="
                                            f"{ev['order_code']!r}，但该 ID 对应的单号是 "
                                            f"{target['order_code']!r}"),
                            })
                            continue
                resolved_events.append({**ev, "release_order_id": oid})

            if errors:
                raise JsonlImportError(_sort_errors(errors))

            # ---- 全量校验通过：执行写入 --------------------------------------
            to_insert = [r for r in order_rows if r["id"] not in reusable]
            if to_insert:
                execute_values(
                    cur,
                    "INSERT INTO release_orders (id, order_code, title) VALUES %s",
                    [(r["id"], r["order_code"], r["title"]) for r in to_insert],
                )
                # 显式 ID 插入后推进 identity 序列，避免后续自动分配撞号
                cur.execute(
                    """
                    SELECT setval(
                        pg_get_serial_sequence('release_orders', 'id'),
                        GREATEST((SELECT max(id) FROM release_orders), 1)
                    )
                    """
                )

            execute_values(
                cur,
                """
                INSERT INTO release_events
                    (release_order_id, event_type, payload, source)
                VALUES %s
                """,
                [(e["release_order_id"], e["event_type"], Json(e["payload"]), IMPORT_SOURCE)
                 for e in resolved_events],
            )
    except JsonlImportError:
        # 事务上下文已回滚；拒收批次不允许留下任何行
        raise
    except psycopg2.Error as exc:
        raise ApiError(500, "db_error", "导入写入失败，整批已回滚未入库",
                       {"pg_error": str(exc).strip()}) from exc

    return jsonable({
        "filename": filename,
        "operator": operator,
        "orders_created": len(to_insert),
        "orders_reused": len(reusable),
        "events_created": len(resolved_events),
        "lines_total": len(records),
        "created_order_ids": sorted(r["id"] for r in to_insert),
        "reused_order_ids": sorted(reusable),
    })


def _sort_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(errors, key=lambda e: (e.get("line", 0), e.get("code", "")))
