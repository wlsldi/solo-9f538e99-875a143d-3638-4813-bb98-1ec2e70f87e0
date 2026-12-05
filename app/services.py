"""值班处置核心业务逻辑。

所有写操作都以“每个事件一个独立事务”为边界：
- 单条事件失败只回滚它自己，不影响同批已提交的事件；
- 隔离 = 隔离表 INSERT + 原表 DELETE（同一事务），失败则原表不动；
- 重试时以数据库真实状态重新核对，已在隔离表 / 发布单已补齐的事件自动跳过，
  因此不会重复隔离。
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg2
from psycopg2.extras import Json

from .db import dict_cursor

FK_CONSTRAINT = "fk_release_events_release_order"
FK_TABLE = "release_events"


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
