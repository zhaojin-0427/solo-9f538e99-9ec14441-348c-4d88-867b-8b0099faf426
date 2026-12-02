import os

from flask import Flask

from .db import init_db


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    app.config["DATABASE"] = db_path or os.environ.get(
        "DATABASE_PATH", os.path.join(os.getcwd(), "data", "judging.db")
    )

    init_db(app)

    from . import routes
    from .loan_routes import bp as loans_bp

    app.register_blueprint(routes.bp)
    app.register_blueprint(loans_bp)

    @app.template_filter("role_cn")
    def role_cn(role: str) -> str:
        return {"reader": "读卡员", "referee": "裁判"}.get(role, role)

    @app.template_filter("fen_yuan")
    def fen_yuan(fen) -> str:
        """整数分 -> 元的定点字符串，避免浮点误差。"""
        try:
            n = int(fen)
        except (TypeError, ValueError):
            return str(fen)
        sign = "-" if n < 0 else ""
        n = abs(n)
        return f"{sign}{n // 100}.{n % 100:02d}"

    return app
