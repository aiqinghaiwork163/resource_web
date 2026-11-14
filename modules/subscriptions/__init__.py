"""插件 subscriptions 入口。"""
from .routes import bp


def register(app):
    app.register_blueprint(bp)
