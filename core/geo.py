"""IP 地理判定（自 app.py 抽离，二期模块化）：供公告过滤、登录地理逻辑等共用。

依赖仅 core.cache 的 get_redis（判定结果走 Redis 缓存）。
"""
import json

from core.cache import get_redis


def _is_foreign_ip(client_ip: str) -> bool:
    """精准判断客户端是否为境外 IP。国内 IP / 内网 IP 均返回 False（隐藏 TG 登录）。"""
    import ipaddress
    if not client_ip:
        return False
    try:
        ip_obj = ipaddress.ip_address(client_ip.strip())
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            return False
    except Exception:
        return False

    r = get_redis()
    cache_key = f"res_web:ip_geo:{client_ip}"
    if r:
        try:
            cached = r.get(cache_key)
            if cached:
                return cached.decode("utf-8") == "foreign"
        except Exception:
            pass

    # 双通道地理位置解析
    is_foreign = False
    try:
        import urllib.request
        # 1. 优先查国内权威库 pconline，国内 IP 100% 极速命中
        req = urllib.request.Request(
            f"http://whois.pconline.com.cn/ipJson.jsp?ip={client_ip}&json=true",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=1.2) as resp:
            data = json.loads(resp.read().decode("gbk", errors="ignore"))
            if data.get("proCode") and data.get("proCode") != "999999":
                is_foreign = False
            else:
                # 2. 非国内库省份时，查 ip-api
                req2 = urllib.request.Request(
                    f"http://ip-api.com/json/{client_ip}?fields=countryCode",
                    headers={"User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req2, timeout=1.2) as resp2:
                    d2 = json.loads(resp2.read().decode("utf-8"))
                    is_foreign = bool(d2.get("countryCode") and d2.get("countryCode") != "CN")
    except Exception:
        is_foreign = False

    if r:
        try:
            r.setex(cache_key, 86400, "foreign" if is_foreign else "china")
        except Exception:
            pass

    return is_foreign
