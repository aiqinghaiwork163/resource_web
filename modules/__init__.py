"""插件装配（二期模块化）：扫描 modules/ 下带 plugin.json 的目录，
enabled 不为 false 的逐个 import 并调用 register(app) 挂载。
启停名单的持久化与商店页在三期（GitHub 插件商店）接入。
"""
import importlib
import json
import os


def register_modules(app):
    base = os.path.dirname(__file__)
    for name in sorted(os.listdir(base)):
        pkg = os.path.join(base, name)
        manifest = os.path.join(pkg, "plugin.json")
        if not os.path.isdir(pkg) or name.startswith("_") or not os.path.exists(manifest):
            continue
        try:
            with open(manifest, encoding="utf-8") as fh:
                meta = json.load(fh)
        except Exception:
            continue
        if meta.get("enabled") is False:
            continue
        mod = importlib.import_module(f"modules.{name}")
        mod.register(app)
