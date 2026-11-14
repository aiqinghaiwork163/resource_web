"""导入服务共用件（自 importer 插件提升为 core，二期模块化）：导入 API 地址簿与密钥打码。

importer 与 resources（在线搜索）共用，故不放在任一插件内。
"""
import json
import re

from flask import current_app, session

from core.db import _get_setting, get_db


def _mask_secrets(items, key="password"):
    """未登录访客不应拿到网盘提取码（password）。

    已登录用户保持原样；返回新 list/dict，不改原对象。
    REQUIRE_LOGIN=0 时全站读取面公开，提取码必须对访客屏蔽。
    """
    if items is None:
        return items
    single = isinstance(items, dict)
    seq = [items] if single else list(items)
    if not session.get("user_id"):
        masked = []
        for it in seq:
            if isinstance(it, dict) and it.get(key):
                it = dict(it)
                it[key] = ""
            masked.append(it)
        seq = masked
    return seq[0] if single else seq


def _get_import_api_urls():
    """从 settings 表读取 import_api_url（支持多个，换行分隔），失败回退默认"""
    try:
        db = get_db()
        cur = db.cursor()
        cur.execute("SELECT value FROM settings WHERE `key`='import_api_url'")
        row = cur.fetchone()
        db.close()
        if row and row["value"]:
            urls = [u.strip() for u in row["value"].split("\n") if u.strip()]
            if urls:
                return urls
    except Exception:
        pass
    return ["https://pansou.42078207.qzz.io/api/search", "https://pansou.42078207.xyz/api/search"]
