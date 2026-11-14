"""收藏/片单插件入口。"""
from .routes import bp


def register(app):
    app.register_blueprint(bp)
