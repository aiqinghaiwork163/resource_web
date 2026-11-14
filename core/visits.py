"""访问计数（自 app.py 抽离，二期模块化）：主页与后台仪表盘共用。"""
import re
from datetime import datetime

from core.cache import get_redis
from core.db import _upsert_setting, get_db
from core.growth import _setting_db


_VISIT_REDIS_KEY = "res_web:visits:total"
_VISIT_DAILY_PREFIX = "res_web:visits:daily:"

def _visit_today_key():
    return f"{_VISIT_DAILY_PREFIX}{datetime.now().strftime('%Y-%m-%d')}"


def _get_visit_counts():
    """读取累计/今日访问；Redis 优先，settings 兜底并回填 Redis。"""
    total, today = 0, 0
    daily_key = _visit_today_key()
    try:
        r = get_redis()
        raw = r.get(_VISIT_REDIS_KEY)
        if raw is not None:
            total = int(raw)
        else:
            total = int(_setting_db("total_visits", "0") or 0)
            r.set(_VISIT_REDIS_KEY, total)
        raw_d = r.get(daily_key)
        today = int(raw_d) if raw_d is not None else 0
    except Exception:
        try:
            total = int(_setting_db("total_visits", "0") or 0)
        except (TypeError, ValueError):
            total = 0
        today = 0
    return total, today


def _incr_visit_counts():
    """原子自增累计/今日访问，并持久化到 settings。"""
    daily_key = _visit_today_key()
    try:
        r = get_redis()
        # 首次从 DB 回填，避免 Redis 空 key 从 0 重新计
        if r.get(_VISIT_REDIS_KEY) is None:
            seed = int(_setting_db("total_visits", "0") or 0)
            r.set(_VISIT_REDIS_KEY, seed)
        total = int(r.incr(_VISIT_REDIS_KEY))
        today = int(r.incr(daily_key))
        r.expire(daily_key, 86400 * 3)
        if total % 10 == 0:
            _upsert_setting("total_visits", str(total), "累计访问量")
        return total, today
    except Exception:
        # Redis 不可用时走 MySQL 原子更新
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute(
                "INSERT INTO settings (`key`, value, description) VALUES ('total_visits', '1', '累计访问量') "
                "ON DUPLICATE KEY UPDATE value = CAST(value AS UNSIGNED) + 1"
            )
            db.commit()
            cur.execute("SELECT value FROM settings WHERE `key`='total_visits'")
            row = cur.fetchone()
            total = int((row or {}).get("value") or 1)
            return total, 0
        finally:
            db.close()
