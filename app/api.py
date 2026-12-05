"""JSON API：值班页前端与自动化核验共用同一套接口。"""

from flask import Blueprint, jsonify, request

from .db import get_conn
from . import services

api_bp = Blueprint("api", __name__, url_prefix="/api")


def _body() -> dict:
    data = request.get_json(silent=True)
    if data is None:
        # 兼容表单编码提交
        data = {k: v for k, v in request.form.items()}
    return data if isinstance(data, dict) else {}


@api_bp.get("/state")
def state():
    return jsonify({"ok": True, "state": services.get_duty_state(get_conn())})


@api_bp.get("/fk/status")
def fk_status():
    return jsonify({"ok": True, "fk": services.get_fk_status(get_conn())})


@api_bp.post("/fk/validate")
def fk_validate():
    status = services.validate_foreign_key(get_conn())
    return jsonify({"ok": True, "message": "外键验证完成，PostgreSQL 已更新验证状态", "fk": status})


@api_bp.post("/orders")
def create_order():
    order = services.create_release_order(get_conn(), _body())
    return jsonify({"ok": True, "order": order}), 201


@api_bp.post("/events/report")
def report_event():
    event = services.report_event(get_conn(), _body())
    return jsonify({"ok": True, "event": event}), 201


@api_bp.post("/quarantine")
def quarantine():
    body = _body()
    result = services.run_quarantine(
        get_conn(),
        body.get("ids"),
        fault_inject=bool(body.get("fault_inject", False)),
        operator=str(body.get("operator") or "duty-page"),
    )
    return jsonify({"ok": True, "batch": result}), 200


@api_bp.post("/quarantine/batches/<batch_id>/return")
def return_batch(batch_id: str):
    body = _body()
    result = services.return_quarantine_batch(
        get_conn(),
        batch_id,
        raw_ids=body.get("ids"),
        operator=str(body.get("operator") or "duty-page"),
    )
    return jsonify({"ok": True, "batch": result})


@api_bp.post("/quarantine/events/<event_id>/return")
def return_event(event_id: str):
    result = services.return_quarantine_event(get_conn(), event_id)
    return jsonify({"ok": True, "result": result})
