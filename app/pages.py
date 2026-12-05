"""值班页（服务端渲染首屏数据，交互由 static/app.js 调 API 完成）。"""

from flask import Blueprint, redirect, render_template, url_for

from .db import get_conn
from .services import get_duty_state

pages_bp = Blueprint("pages", __name__)


@pages_bp.get("/")
def index():
    return redirect(url_for("pages.duty"))


@pages_bp.get("/duty")
def duty():
    state = get_duty_state(get_conn())
    return render_template("duty.html", state=state)
