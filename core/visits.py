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


def _auto_scan_unchecked_bg(limit=50):
    """并发扫描未检测的资源链接（自动多线程并发）"""
    from concurrent.futures import ThreadPoolExecutor
    try:
        db = get_db()
        cur = db.cursor()
        cur.execute(
            """SELECT id, source, url FROM resources 
            WHERE (source NOT IN ('magnet','ed2k','other') AND url NOT LIKE 'magnet:%' AND url NOT LIKE 'ed2k:%') 
              AND last_checked IS NULL 
            ORDER BY id DESC LIMIT %s""", (limit,)
        )
        items = cur.fetchall()
        db.close()

        if not items:
            return

        def _check_and_update(item):
            try:
                url = item.get("url") or ""
                source = (item.get("source") or "").lower()
                rid = item.get("id")
                if not url or not rid:
                    return
                status, code, msg = _check_single_link(url, source)
                db2 = get_db()
                try:
                    cur2 = db2.cursor()
                    cur2.execute("UPDATE resources SET last_checked=NOW(), link_status=%s WHERE id=%s", (status, rid))
                    db2.commit()
                finally:
                    db2.close()
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=15) as pool:
            pool.map(_check_and_update, items)
    except Exception:
        pass


def _check_single_link(url, source=""):
    """委托给 services.link_checker（各盘官方/半官方 API）。"""
    from services.link_checker import check_single_link

    return check_single_link(url, source)
