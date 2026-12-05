"""JSON API：值班页前端与自动化核验共用同一套接口。"""

from flask import Blueprint, jsonify, request

from .db import get_conn
from . import services
from .services import JsonlImportError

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


@api_bp.post("/imports/jsonl")
def import_jsonl():
    """值班页补交 JSON Lines 文件：发布单与事件混排，整批原子导入。"""
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify({
            "ok": False,
            "error": "missing_file",
            "message": "请在字段 file 中选择要补交的 .jsonl 文件",
        }), 400

    raw_bytes = upload.read()
    operator = (request.form.get("operator") or "duty-page").strip() or "duty-page"
    try:
        summary = services.import_jsonl(
            get_conn(), raw_bytes, filename=upload.filename, operator=operator
        )
    except JsonlImportError as exc:
        # 校验失败：整批不入库，errors 逐条标出行号
        return jsonify({
            "ok": False,
            "error": "jsonl_import_rejected",
            "message": f"导入被拒收：{len(exc.errors)} 处错误，整批未入库",
            "errors": exc.errors,
        }), 422
    return jsonify({"ok": True, "import": summary}), 200


# --- 仅用于自动化验收的并发钩子（无业务功能；默认关闭，不影响生产请求）-------
@api_bp.post("/test-hooks/import-lock/arm")
def arm_import_lock_hook():
    services.arm_import_test_hook()
    return jsonify({"ok": True, "hook": "armed"})


@api_bp.post("/test-hooks/import-lock/release")
def release_import_lock_hook():
    services._import_proceed.set()
    return jsonify({"ok": True, "hook": "released"})


@api_bp.post("/test-hooks/import-lock/reset")
def reset_import_lock_hook():
    services.reset_import_test_hooks()
    return jsonify({"ok": True, "hook": "reset"})


@api_bp.get("/test-hooks/import-lock/status")
def import_lock_hook_status():
    return jsonify({
        "ok": True,
        "armed": services._import_hook_armed,
        "lock_acquired": services._import_lock_acquired.is_set(),
        "released": services._import_proceed.is_set(),
    })
