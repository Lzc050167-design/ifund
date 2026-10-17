"""Flask 应用工厂：注册蓝图、JWT、SQLite 建表、SPA fallback。"""
from __future__ import annotations

import datetime
import os
import sqlite3
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory
from flask_jwt_extended import JWTManager

from app.config import jwt_secret, load_config
from app.db.migrations import SCHEMA_VERSION


def create_app() -> Flask:
    # Sequential calculation stages retain named intermediate values for auditability.
    # pylint: disable=too-many-locals,redefined-outer-name
    """创建并配置 Flask 应用。"""
    # pylint: disable=import-outside-toplevel
    load_config()
    backend_dir = Path(__file__).resolve().parents[1]
    static_dir = backend_dir / "static"

    app = Flask(__name__, static_folder=str(static_dir), static_url_path="")
    app.config["JWT_SECRET_KEY"] = jwt_secret()
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    app.config["JWT_TOKEN_LOCATION"] = ["headers"]
    app.config["JWT_HEADER_TYPE"] = "Bearer"
    # access token 有效期：默认 30 天（本地个人工具，免于频繁重登）。
    # JWT_EXPIRES_DAYS 限制在 1~30 天内。
    try:
        expires_days = float(os.getenv("JWT_EXPIRES_DAYS", "30"))
    except ValueError:
        expires_days = 30
    app.config["JWT_ACCESS_TOKEN_EXPIRES"] = (
        datetime.timedelta(days=min(30, max(1, expires_days)))
    )
    jwt = JWTManager(app)

    # 统一的鉴权失败状态码：本应用前端只在 401 时清 token 并跳登录页。
    # flask-jwt-extended 默认对「签名校验失败」返回 422，会绕过前端的 401 处理，
    # 导致 token 过期/更换密钥后所有需要登录的接口静默失败。这里统一收敛为 401。
    @jwt.unauthorized_loader
    def _jwt_unauthorized(_reason):
        return jsonify({"detail": "缺少访问令牌"}), 401

    @jwt.invalid_token_loader
    def _jwt_invalid(reason):
        return jsonify({"detail": f"访问令牌无效：{reason}"}), 401

    @jwt.expired_token_loader
    def _jwt_expired(_jwt_header, _jwt_payload):
        return jsonify({"detail": "访问令牌已过期"}), 401

    # SQLite 后端：启动时自动建表（幂等）
    from app import db as database
    if os.getenv("DB_BACKEND", "sqlite").lower() == "sqlite":
        schema_sql = (backend_dir / "schema_sqlite.sql").read_text(encoding="utf-8")
        database.init_db(schema_sql)
        from app.db.migrations import migrate
        migrate(database.get_db())

    @jwt.token_in_blocklist_loader
    def _revoked_pat(_header, payload):
        pat_id = payload.get("pat_id")
        if pat_id is None:
            return False
        row = database.select_one("api_tokens", {"id": f"eq.{pat_id}"})
        user = database.select_one("users", {"username": f"eq.{payload.get('sub', '')}"})
        return not row or bool(row.get("revoked")) or not user or row["user_id"] != user["id"]

    @jwt.revoked_token_loader
    def _jwt_revoked(_header, _payload):
        return jsonify({"detail": "访问令牌已撤销"}), 401

    @app.errorhandler(database.UniqueViolation)
    def _conflict(_error):
        return jsonify({'detail': '已有同类任务或记录，请刷新后重试'}), 409

    @app.errorhandler(ValueError)
    def _bad_input(error):
        return jsonify({"detail": str(error)}), 400

    # 注册蓝图
    from app.routers.auth import bp as auth_bp
    from app.fund.api.router import bp as fund_bp
    from app.fund_detail.api.router import bp as fund_detail_bp
    from app.fund_holdings.api.router import bp as holdings_bp
    from app.fund_nav.api.router import bp as nav_bp
    from app.trade_calendar.api.router import bp as calendar_bp
    from app.stock_industry.api.router import bp as industry_bp
    from app.cluster.api.router import bp as cluster_bp
    from app.position.api.router import bp as position_bp
    from app.reconcile.api.router import bp as reconcile_bp
    from app.ai_analyze.router import bp as ai_analyze_bp
    from app.perpetual.api.router import bp as perpetual_bp
    from app.fund_manager.api.router import bp as fund_manager_bp
    for blueprint in (auth_bp, fund_bp, fund_detail_bp, holdings_bp, nav_bp,
                      calendar_bp, industry_bp, cluster_bp, position_bp, reconcile_bp,
                      ai_analyze_bp, perpetual_bp, fund_manager_bp):
        app.register_blueprint(blueprint)

    @app.get("/api/health")
    def health():
        return jsonify({'status': 'ok', 'pid': os.getpid(),
                        'version': (backend_dir.parent / 'VERSION').read_text('utf-8').strip()})

    @app.get('/api/ready')
    def ready():
        checks = {'database': False, 'schema': False, 'frontend': (static_dir / 'index.html').is_file()}
        try:
            row = database.select_one('schema_versions', {'order': 'version.desc'})
            checks['database'] = True
            checks['schema'] = bool(row and row['version'] == SCHEMA_VERSION)
        except (RuntimeError, sqlite3.Error):
            pass
        ok = all(checks.values())
        return jsonify({'status': 'ready' if ok else 'not_ready', 'checks': checks,
                        'version': (backend_dir.parent / 'VERSION').read_text('utf-8').strip(),
                        'schema_version': SCHEMA_VERSION, 'pid': os.getpid(),
                        'ai_configured': bool(os.getenv('DEEPSEEK_API_KEY'))}), 200 if ok else 503

    @app.after_request
    def security_headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'same-origin'
        response.headers['X-Frame-Options'] = 'DENY'
        if request.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.errorhandler(404)
    def spa_fallback(_err):
        if request.path.startswith("/api"):
            return jsonify({"detail": "not found"}), 404
        index = static_dir / "index.html"
        if index.exists():
            return send_from_directory(str(static_dir), "index.html")
        return jsonify({"detail": "frontend not built"}), 404

    return app


app = create_app()
