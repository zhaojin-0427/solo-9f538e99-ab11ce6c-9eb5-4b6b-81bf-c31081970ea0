"""Flask 应用工厂。"""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional

from flask import Flask, jsonify, render_template, request

from .db import close_db, default_db_path, get_db, init_db


def create_app(test_config: Optional[Mapping[str, Any]] = None) -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "darkroom-baseline-dev-secret"),
        DATABASE=os.environ.get("DARKROOM_DB", default_db_path()),
        JSON_AS_ASCII=False,
    )
    if test_config:
        app.config.update(test_config)

    # 中文 JSON 直接可读（Flask 3 使用 DefaultJSONProvider）
    try:
        app.json.ensure_ascii = False
    except AttributeError:  # 旧版 Flask 回退到配置项
        app.config["JSON_AS_ASCII"] = False

    db_dir = os.path.dirname(os.path.abspath(app.config["DATABASE"]))
    if db_dir and not os.path.isdir(db_dir):
        os.makedirs(db_dir, exist_ok=True)

    app.teardown_appcontext(close_db)

    with app.app_context():
        init_db(get_db())

    from .routes import api_bp, web_bp

    app.register_blueprint(web_bp)
    app.register_blueprint(api_bp, url_prefix="/api")

    @app.route("/healthz")
    def healthz() -> tuple:
        return {"ok": True, "service": "darkroom-strip-exposure"}, 200

    @app.errorhandler(404)
    def not_found(_exc):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "资源不存在"}), 404
        return render_template("404.html"), 404

    @app.errorhandler(400)
    def bad_request(_exc):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "请求参数有误"}), 400
        return render_template("404.html"), 400

    return app
