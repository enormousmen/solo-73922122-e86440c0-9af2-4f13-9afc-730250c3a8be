"""Flask 应用工厂。"""
from flask import Flask

from .database import init_db
from .engine import manager
from .routes import bp
from .seed import seed_all


def create_app(seed=True):
    app = Flask(__name__)
    app.register_blueprint(bp)

    init_db()
    if seed:
        seed_all()
    manager.recover_on_startup()
    return app
