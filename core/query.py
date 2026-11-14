"""共享查询辅助（自 app.py 抽离，二期模块化）：来源归一、过滤词条件等被多接口共用的小件。"""
import re
import time

from core.db import get_db
from core.memcache import _cache


def _merge_source(src):
    """把 plugin:xxx 归类到主网盘类型"""
    if src.startswith("plugin:"):
        return "other"
    return src


def _filter_words_condition(cur):
    """
    v2: 结构化优化，放弃 70+ NOT LIKE 全表扫。
    直接利用 DB 层新增的 is_filtered = 0 字段查询。
    """
    return "is_filtered = 0", []


_FW_CACHE_KEY = "_filter_words"


_FW_CACHE_TTL = 300  # 300秒缓存


def _get_cached_filter_words():
    """从内存缓存获取filter_words列表，TTL 300秒"""
    now = time.time()
    if _FW_CACHE_KEY in _cache:
        data, expire = _cache[_FW_CACHE_KEY]
        if now < expire:
            return data
    # 缓存过期，从DB加载
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT word FROM filter_words")
        fwords = [r["word"] for r in cur.fetchall()]
    finally:
        db.close()
    _cache[_FW_CACHE_KEY] = (fwords, now + _FW_CACHE_TTL)
    return fwords
