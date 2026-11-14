"""共享查询辅助（自 app.py 抽离，二期模块化）：来源归一、过滤词条件等被多接口共用的小件。"""
import re

from core.db import get_db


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
