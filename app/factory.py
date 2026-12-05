"""Flask 应用工厂。"""

from flask import Flask, jsonify

from .config import Config
from .db import close_conn, init_pool
from .services import ApiError


def create_app(config_object: type | None = None) -> Flask:
    app = Flask(
        __name__,
        static_folder="static",
        template_folder="templates",
    )
    app.config.from_object(config_object or Config)
    app.json.ensure_ascii = False

    init_pool(app)
    app.teardown_request(close_conn)

    from .api import api_bp
    from .pages import pages_bp

    app.register_blueprint(api_bp)
    app.register_blueprint(pages_bp)

    @app.template_filter("dt")
    def _dt_filter(value):
        if not value:
            return ""
        return str(value).replace("T", " ")[:19]

    @app.get("/healthz")
    def healthz():
        # 轻量探活：不强制查库，容器健康检查用；/api/state 可验证数据库
        return jsonify({"ok": True, "service": "release-duty"})

    @app.errorhandler(ApiError)
    def handle_api_error(err: ApiError):
        return jsonify({"ok": False, "error": err.code, "message": err.message,
                        "detail": err.detail}), err.status

    @app.errorhandler(404)
    def handle_404(_err):
        if _request_wants_json():
            return jsonify({"ok": False, "error": "not_found", "message": "路径不存在"}), 404
        return ("<h1>404</h1><p>页面不存在。</p>", 404)

    @app.errorhandler(413)
    def handle_413(_err):
        return jsonify({
            "ok": False,
            "error": "file_too_large",
            "message": "上传文件超过 10 MiB 上限，服务器已拒收（未入库）",
        }), 413

    @app.errorhandler(500)
    def handle_500(err):
        return jsonify({"ok": False, "error": "internal", "message": f"服务器内部错误: {err}"}), 500

    return app


def _request_wants_json() -> bool:
    from flask import request

    if request.path.startswith("/api/"):
        return True
    return "application/json" in request.headers.get("Accept", "")
