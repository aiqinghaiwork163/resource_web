"""公告插件入口：register(app) 挂载蓝图（插件协议样板）。"""
from .routes import bp


def register(app):
    app.register_blueprint(bp)
