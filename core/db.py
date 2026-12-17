"""数据库层（自 app.py 抽离，一期模块化）：连接池、get_db、db_session、settings 读取。"""
import os
import threading
import time

import pymysql
import pymysql.cursors


# ==================== 配置 ====================
DB_CONFIG = {
    "host": os.environ.get("DB_HOST", "172.23.0.2"),
    "port": int(os.environ.get("DB_PORT", 3306)),
    "user": os.environ.get("DB_USER", "root"),
    "password": os.environ.get("DB_PASSWORD"),
    "database": os.environ.get("DB_NAME", "pan_resource"),
    "charset": "utf8mb4",
    "cursorclass": pymysql.cursors.DictCursor,
    "connect_timeout": 10,
    "read_timeout": 30,
    "write_timeout": 30,
}

# ==================== 限流 ====================
from dbutils.pooled_db import PooledDB

_pool = PooledDB(
    creator=pymysql,
    maxconnections=50,
    mincached=5,
    maxcached=15,
    blocking=True,
    maxusage=None,
    setsession=["SET NAMES utf8mb4", "SET time_zone = '+08:00'"],
    ping=1,  # ping before use
    **DB_CONFIG,
)


def get_db():
    return _pool.connection()


from contextlib import contextmanager

@contextmanager
def db_session():
    """数据库会话上下文管理器：统一 cursor 获取/commit/异常回滚/连接归还。

    消除散落在 60+ 路由里的 db=get_db(); try: ... finally: db.close() 样板。
    用法:
        with db_session() as cur:
            cur.execute(...)
            rows = cur.fetchall()
    语义: 正常退出自动 commit；抛异常自动 rollback 并向上抛；连接始终归还池。
    """
    db = get_db()
    try:
        cur = db.cursor()
        yield cur
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        db.close()


# ==================== Settings 进程内缓存（TTL 60s） ====================
_settings_cache = {}  # key -> (value, expire_ts)
_SETTINGS_TTL = 60
_settings_lock = threading.Lock()


def _get_tmdb_api_key():
    """从 settings 表中获取 TMDB API Key，环境变量 TMDB_API_KEY 优先"""
    env_key = os.environ.get("TMDB_API_KEY")
    if env_key:
        return env_key
    try:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute("SELECT `value` FROM settings WHERE `key`='tmdb_api_key'")
            row = cur.fetchone()
            if row and row.get("value"):
                return row["value"]
        finally:
            db.close()
    except Exception:
        pass
    raise RuntimeError("TMDB API Key 未配置：请设置环境变量 TMDB_API_KEY 或在 settings 表中添加 tmdb_api_key")



def _get_setting(key, default=None):
    """从 settings 表读取配置，环境变量优先，数据库兜底。
    进程内 TTL 60s 缓存减少热点 key（site_name 等）的重复 DB 查询。
    """
    env_val = os.environ.get(key.upper())
    if env_val:
        return env_val

    # 检查进程内缓存
    now = time.monotonic()
    with _settings_lock:
        hit = _settings_cache.get(key)
        if hit and now < hit[1]:
            return hit[0]

    try:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute("SELECT `value` FROM settings WHERE `key`=%s", (key.lower(),))
            row = cur.fetchone()
            val = row["value"] if row and row.get("value") else default
        finally:
            db.close()
        with _settings_lock:
            _settings_cache[key] = (val, now + _SETTINGS_TTL)
        return val
    except Exception:
        pass
    return default


def _upsert_setting(key, value, description=None):
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT `key` FROM settings WHERE `key`=%s", (key,))
        if cur.fetchone():
            cur.execute("UPDATE settings SET value=%s WHERE `key`=%s", (str(value), key))
        else:
            cur.execute(
                "INSERT INTO settings (`key`, value, description) VALUES (%s, %s, %s)",
                (key, str(value), description or ""),
            )
        db.commit()
    finally:
        db.close()
    # 写入后失效缓存
    with _settings_lock:
        _settings_cache.pop(key, None)
