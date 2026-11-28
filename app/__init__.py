"""Flask 应用工厂。"""
from flask import Flask

from .database import init_db
from .engine import manager
from .failover import failover_manager
from .routes import bp
from .seed import seed_all


def create_app(seed=True):
    app = Flask(__name__)
    app.register_blueprint(bp)

    init_db()
    if seed:
        seed_all()
        # 主备演练库依赖内置备份，必须在 seed 之后初始化（幂等）
        failover_manager.ensure_initialized()
    manager.recover_on_startup()
    failover_manager.recover_on_startup()
    return app
