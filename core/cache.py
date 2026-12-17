"""Redis 缓存层（自 app.py 抽离，一期模块化）。"""
import hashlib
import json
import os
from functools import wraps

from flask import jsonify, request

from core.db import _get_setting  # get_redis 的密码兜底读 settings 表


# ==================== Redis 连接池（线程安全，复用连接） ====================
_redis_pool = None
_redis_client = None


def _get_redis_pool():
    """懒初始化 Redis 连接池，避免每 worker 重复建连。"""
    global _redis_pool
    if _redis_pool is None:
        import redis as _redis_lib
        pool_kwargs = dict(
            host=os.environ.get("REDIS_HOST", "127.0.0.1"),
            port=int(os.environ.get("REDIS_PORT", "6379")),
            db=int(os.environ.get("REDIS_DB", "0")),
            socket_timeout=2,
            socket_connect_timeout=2,
            socket_keepalive=True,
            health_check_interval=30,
        )
        pwd = os.environ.get("REDIS_PASSWORD") or None
        if not pwd:
            try:
                pwd = _get_setting("redis_password") or None
            except Exception:
                pwd = None
        if pwd:
            pool_kwargs["password"] = pwd
        _redis_pool = _redis_lib.ConnectionPool(**pool_kwargs)
    return _redis_pool


def get_redis():
    """返回绑定连接池的 Redis 客户端（线程安全，连接复用）。"""
    global _redis_client
    if _redis_client is None:
        import redis as _redis_lib
        _redis_client = _redis_lib.Redis(connection_pool=_get_redis_pool())
    return _redis_client

def _make_cache_key(*args):
    """生成 Redis 缓存 key，保留第一个参数作为可扫描的前缀。

    例如 _make_cache_key("resources", q, page) → res_web:resources:<md5>
    前缀化后 _invalidate_resource_cache 才能用 scan_iter("res_web:resources:*")
    精确清掉对应缓存（旧版本 key 无前缀，失效逻辑形同虚设）。
    """
    raw = "|".join(str(a) for a in args)
    prefix = str(args[0]) if args else "k"
    return f"res_web:{prefix}:" + hashlib.md5(raw.encode()).hexdigest()


def _json_default(o):
    """JSON 序列化兜底：datetime/date/Decimal 等非原生类型转字符串。

    注意: 缓存写入用的是标准库 json.dumps，它不像 Flask 的 jsonify 那样
    支持 datetime。缺少这个 default 会让 json.dumps 抛 TypeError，
    进而被调用处的 except 静默吞掉，导致缓存永远写不进去。
    """
    import datetime as _dt
    import decimal as _dec
    if isinstance(o, (_dt.datetime, _dt.date, _dt.time)):
        return o.isoformat()
    if isinstance(o, _dt.timedelta):
        return o.total_seconds()
    if isinstance(o, _dec.Decimal):
        return float(o)
    if isinstance(o, (bytes, bytearray)):
        return o.decode("utf-8", "replace")
    return str(o)


def _invalidate_resource_cache(keyword=None, source=None, affected_types=None):
    """导入/删除资源后清缓存（精确失效模式）。
    
    Args:
        keyword: 受影响的关键词（只清该关键词的缓存）
        source: 受影响的来源（只清该来源的缓存）
        affected_types: 受影响的资源类型列表（只清这些类型的缓存）
    
    如果都不传,退化为清全部（兼容旧调用）。
    如果传了任一参数,只清受影响的 key,大幅减少缓存清除范围。
    """
    try:
        r = get_redis()
        
        # 如果传了精确参数,只清受影响的缓存
        if keyword or source or affected_types:
            # 清对应关键词的资源缓存
            if keyword:
                for key in r.scan_iter(f"res_web:resources:*{hashlib.md5(keyword.encode()).hexdigest()}*"):
                    r.delete(key)
                # 也清包含该关键词的统计缓存
                for prefix in ("res_web:stats:", "res_web:keywords:"):
                    for key in r.scan_iter(prefix + "*"):
                        if keyword.lower() in key.lower() or _key_contains_keyword(r, key, keyword):
                            r.delete(key)
            
            # 清对应来源的缓存
            if source:
                for key in r.scan_iter(f"res_web:resources:*{hashlib.md5(source.encode()).hexdigest()}*"):
                    r.delete(key)
            
            # 清受影响的类型缓存
            if affected_types:
                for t in affected_types:
                    for key in r.scan_iter(f"res_web:*:{t}:*"):
                        r.delete(key)
        else:
            # 退化为清全部（兼容旧调用）
            for key in r.scan_iter("res_web:resources:*"):
                r.delete(key)
            for key in r.scan_iter("res_web:rcount:*"):
                r.delete(key)
            for prefix in ("res_web:stats:", "res_web:keywords:", "res_web:hot_searches:"):
                for key in r.scan_iter(prefix + "*"):
                    r.delete(key)
    except Exception:
        pass


def _key_contains_keyword(redis_client, key, keyword):
    """检查缓存 key 是否包含某个关键词（通过读取缓存内容判断）。"""
    try:
        val = redis_client.get(key)
        if val and keyword.lower() in val.lower():
            return True
    except Exception:
        pass
    return False


def redis_cached(ttl=1800, key_prefix="api"):
    """Redis 缓存装饰器：跨 worker 共享缓存，解决进程内 _cache 命中率低的问题。

    - key = res_web:{key_prefix}:{md5(request.url)}
    - 命中返回缓存的 JSON；miss 则执行原函数并回写
    - Redis 不可用时自动降级为直接计算（不缓存），与原有逻辑一致
    
    TTL 默认 1800s (30分钟),从原来的 300s 提升,减少缓存过期频率。
    """
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            key = _make_cache_key(key_prefix, request.url)
            try:
                r = get_redis()
                cached = r.get(key)
                if cached:
                    return jsonify(json.loads(cached))
            except Exception:
                pass  # Redis 不可用 → 直接计算
            result = f(*args, **kwargs)
            try:
                data = result.get_json()
                if data is not None:
                    r = get_redis()
                    r.setex(key, ttl, json.dumps(data, default=_json_default))
            except Exception:
                pass  # 写入失败不影响响应
            return result
        wrapper.__name__ = f.__name__
        wrapper.__doc__ = f.__doc__
        return wrapper
    return decorator
