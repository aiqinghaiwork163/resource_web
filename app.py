#!/usr/bin/env python3
"""
网盘资源浏览 Web 应用 v3.0
Flask + MySQL，支持连接池、admin认证、搜索限流
"""
import os
import re
import time
import hashlib
import secrets
import html as html_mod
from functools import wraps
from datetime import datetime, timedelta

import pymysql
import pymysql.cursors
import requests as http_requests
from flask import Flask, jsonify, request, send_from_directory, session, redirect
from requests_oauthlib import OAuth2Session
import json
import bcrypt
import hashlib

from flask_wtf.csrf import generate_csrf

from core.extensions import csrf
from core.cache import get_redis, redis_cached, _make_cache_key, _json_default, _invalidate_resource_cache  # 一期模块化：已抽至 core/cache.py

# ==================== 密码哈希工具（bcrypt） ====================


app = Flask(__name__)
# secret_key 在 _get_setting() 定义后设置（见下方）
# 与 :5001 生产站隔离 Cookie，避免同主机登录会话互相覆盖
app.config['SESSION_COOKIE_NAME'] = os.environ.get('SESSION_COOKIE_NAME', 'session')
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# ==================== 日志轮转 ====================
# 落盘到 /app/logs/app.log（卷挂载持久化），RotatingFileHandler 防止无限增长
try:
    import logging as _logging
    from logging.handlers import RotatingFileHandler as _RotatingFileHandler
    _log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    os.makedirs(_log_dir, exist_ok=True)
    _fh = _RotatingFileHandler(
        os.path.join(_log_dir, "app.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
        delay=True,
    )
    _fh.setFormatter(_logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    ))
    app.logger.addHandler(_fh)
    app.logger.setLevel(_logging.INFO)
except Exception as _log_e:
    app.logger.warning("日志轮转初始化失败: %s", _log_e)

# ==================== CSRF 保护 ====================
csrf.init_app(app)  # 二期模块化：实例托管于 core/extensions.py
# 允许 API 端点通过 Header 传递 CSRF token
app.config['WTF_CSRF_HEADERS'] = ['X-CSRFToken', 'X-CSRF-Token']

import gzip
import io
from functools import wraps

# ==================== Gzip 压缩 ====================
@app.after_request
def add_gzip(response):
    """对 JSON/HTML/CSS/JS 响应启用 gzip 压缩"""
    try:
        if response.status_code != 200:
            return response
        # 已经压缩过的不再压缩（防止双重gzip）
        if response.headers.get("Content-Encoding"):
            return response
        accept = request.headers.get("Accept-Encoding", "")
        if "gzip" not in accept:
            return response
        ct = response.content_type or ""
        if not any(t in ct for t in ["json", "html", "javascript", "css", "text"]):
            return response
        data = response.get_data()
        if len(data) < 500:
            return response
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6) as f:
            f.write(data)
        response.set_data(buf.getvalue())
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = len(response.get_data())
        response.headers["Vary"] = "Accept-Encoding"
    except (RuntimeError, TypeError):
        pass  # send_from_directory 直接流式响应，跳过压缩
    return response


# ==================== 图片代理缓存 ====================
import hashlib
import threading
from collections import OrderedDict
_img_cache = OrderedDict()  # url -> (data, content_type, expire)
_IMG_CACHE_MAX = 200  # 单进程内存缓存条目数（Redis 才是主缓存，这里只做热点快取）
_IMG_TTL = 604800  # 7 天
_img_cache_lock = threading.Lock()  # gunicorn 每 worker 2 线程，OrderedDict 需要保护

def _img_cache_evict():
    """淘汰最早的缓存条目，保持 _img_cache 不超过 _IMG_CACHE_MAX"""
    while len(_img_cache) > _IMG_CACHE_MAX:
        _img_cache.popitem(last=False)  # 删除最早插入的条目


def _img_redis_key(url):
    return "res_web:img:" + hashlib.md5(url.encode()).hexdigest()

# 图片代理白名单（精确域名后缀匹配；校验见 _img_proxy_url_ok）
_IMG_ALLOWED_HOSTS = ("tmdb.org", "doubanio.com")


def _img_proxy_url_ok(url):
    """校验 img_proxy 的 url 参数，防 SSRF。

    历史 bug: 旧实现用 `"tmdb.org" in url` 子串匹配，可被绕过：
      - https://evil.com/?x=image.tmdb.org       (子串命中，实际回源 evil.com)
      - https://tmdb.org.evil.com/steal          (域名伪装，实际回源攻击者域名)
      - https://image.tmdb.org@evil.com/x.jpg    (userinfo 混淆)
    正确做法: 解析 URL 后只对 hostname 做后缀比对（且域名边界必须是 '.'），
    并把域名解析到 IP，拒绝私网/环回/保留地址，避免 DNS 重绑定与直连内网。

    返回 (ok, reason)。
    """
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    raw = (url or "").strip()
    if not raw:
        return False, "empty"
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False, "unparsable"
    if parts.scheme != "https":
        return False, "scheme"
    if parts.username or parts.password:
        return False, "userinfo"
    host = (parts.hostname or "").lower()
    if not host:
        return False, "no-host"
    # 后缀比对，且必须落在域名边界上（evil-tmdb.org 通过，tmdb.org.evil.com 拒绝）
    if not any(host == d or host.endswith("." + d) for d in _IMG_ALLOWED_HOSTS):
        return False, "host"
    # 域名解析后校验 IP：拒绝私网/环回/链路本地/保留地址
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False, "dns"
    if not infos:
        return False, "dns"
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False, "bad-ip"
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            return False, "private-ip"
    return True, ""


@app.route("/api/img_proxy")
def img_proxy():
    """代理 TMDB 图片。三级缓存: 进程内存 -> Redis(跨 worker 共享) -> 回源 TMDB。

    注意: 早期版本只有进程内存缓存，但 gunicorn 跑 4 个 worker 是独立进程、
    内存不共享，同一张图最多要回源下载 4 次，首屏 20 张图实测需 8.8 秒。
    加 Redis 层后 4 个 worker 共享缓存。
    """
    import hashlib as _hl
    url = request.args.get("url", "")
    if not url:
        return "", 400
    ok, reason = _img_proxy_url_ok(url)
    if not ok:
        app.logger.warning("img_proxy 拒绝非白名单 URL (reason=%s): %.200s", reason, url)
        return "", 400
    now = time.time()

    def _respond(data, ct):
        etag = '"' + _hl.md5(data).hexdigest() + '"'
        if request.headers.get("If-None-Match") == etag:
            return "", 304
        return data, 200, {
            "Content-Type": ct,
            "Cache-Control": "public, max-age=604800, immutable",
            "ETag": etag,
        }

    # L1: 进程内存
    with _img_cache_lock:
        hit = _img_cache.get(url)
    if hit:
        data, ct, expire = hit
        if now < expire:
            return _respond(data, ct)

    # L2: Redis（跨 worker 共享）
    rkey = _img_redis_key(url)
    try:
        cached = get_redis().hgetall(rkey)
        if cached:
            data = cached.get(b"d")
            ct = (cached.get(b"c") or b"image/jpeg").decode()
            if data:
                with _img_cache_lock:
                    _img_cache[url] = (data, ct, now + _IMG_TTL)
                    _img_cache_evict()
                return _respond(data, ct)
    except Exception as e:
        app.logger.warning("img_proxy Redis 读取失败: %s: %s", type(e).__name__, e)

    # L3: 回源 TMDB
    # 禁止重定向：白名单域名仍可能 302 到内网/第三方，跟随等于绕过上面的 SSRF 校验
    try:
        import requests as _req
        r = _req.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"},
                     allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            app.logger.warning("img_proxy 回源重定向被拒 %s -> %.200s",
                               url, r.headers.get("Location", ""))
            return "", 400
        if r.status_code == 200:
            ct = r.headers.get("Content-Type", "image/jpeg")
            if not ct.lower().startswith("image/"):
                # 防止把 HTML/脚本等内容以图片名义代理回来
                app.logger.warning("img_proxy 回源非图片内容 (%s): %.200s", ct, url)
                return "", 400
            with _img_cache_lock:
                _img_cache[url] = (r.content, ct, now + _IMG_TTL)
                _img_cache_evict()
            try:
                pipe = get_redis().pipeline()
                pipe.hset(rkey, mapping={"d": r.content, "c": ct})
                pipe.expire(rkey, _IMG_TTL)
                pipe.execute()
            except Exception as e:
                app.logger.warning("img_proxy Redis 写入失败: %s: %s", type(e).__name__, e)
            return _respond(r.content, ct)
    except Exception as e:
        app.logger.warning("img_proxy 回源失败 %s: %s: %s", url, type(e).__name__, e)
    return "", 404


# ==================== 静态文件长缓存 ====================
@app.after_request
def cache_static(response):
    """静态文件长缓存；API 响应禁止缓存（防止登录态/动态数据被浏览器/CDN 缓存）"""
    if request.path.startswith("/api/img_proxy"):
        return response  # 图片代理自带 ETag + immutable 缓存头，不覆盖
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response
    if request.path.startswith("/login"):
        return response
    if response.status_code == 200 and not response.headers.get("Cache-Control"):
        response.headers["Cache-Control"] = "public, max-age=300"
    return response



@app.after_request
def add_security_headers(response):
    """添加安全响应头：HSTS / CSP / 防嗅探 / 防嵌框"""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # 现代浏览器已弃用 X-XSS-Protection，留着反而可能引入反射XSS问题，移除
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    # CSP：默认仅同源，挡 XSS / 注入；图片允许 tmdb/douban 代理域名
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' https://image.tmdb.org https://*.doubanio.com data:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline'; "
        "connect-src 'self'"
    )
    return response


from core.db import DB_CONFIG, get_db, db_session, _get_tmdb_api_key, _get_setting  # 一期模块化：已抽至 core/db.py
from core.geo import _is_foreign_ip
from core.importsvc import _get_import_api_urls, _mask_secrets
from core.query import _filter_words_condition, _merge_source
from core.visits import _get_visit_counts, _incr_visit_counts
from core.memcache import _CACHE_MAX_SIZE, _cache, _cleanup_cache, cached  # 二期模块化
from core.ratelimit import LOGIN_FAIL_MAX, LOGIN_LOCK_SECONDS, RATE_LIMIT_MAX, RATE_LIMIT_WINDOW, _login_failures, _login_failures_lock, _login_key, _rate_limits, _rate_limits_lock, check_login_limit, check_rate_limit  # 二期模块化
from core.oplog import _log_op
from core.growth import _oauth_http_proxies, _setting_db, _telegram_bot_token, _telegram_superadmin_ids, _telegram_required_chat, _tme_url, _telegram_search_bot, _telegram_channel, _growth_info, _favorites_gate_response, group_required_for_favorites, _telegram_user_in_required_group, _telegram_group_gate, _user_pass_internal_beta_gate, _telegram_api, _telegram_webhook_base, _public_site_url  # 二期模块化：TG/增长/门禁子系统已抽至 core/growth.py
from core.growth import _ensure_growth_tables, _ensure_telegram_settings_keys  # auth 前置
from core.query import _get_cached_filter_words  # auth 前置
from core.growth import _ensure_telegram_id_column, _ensure_telegram_webhook, _telegram_bot_username, _telegram_webhook_secret  # 二期模块化回引
from core.auth import REQUIRE_LOGIN, _norm_role, _is_superadmin_role, _is_staff_role, _is_admin_role, _grant_session, admin_required, _safe_next_url, login_required, hash_password, verify_password, _build_oauth_redirect_uri, GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, GITHUB_AUTHORIZATION_BASE_URL, GITHUB_TOKEN_URL, GITHUB_API_URL  # 二期模块化：通用鉴权已抽至 core/auth.py, hash_password, verify_password

# 设置 secret_key（_get_setting 可用后）
app.secret_key = _get_setting("secret_key") or os.environ.get("SECRET_KEY")

ADMIN_USER = _get_setting("admin_user") or os.environ.get("ADMIN_USER")
ADMIN_PASS = _get_setting("admin_pass") or os.environ.get("ADMIN_PASS")

if not ADMIN_USER or not ADMIN_PASS or not app.secret_key:
    raise RuntimeError("环境变量 ADMIN_USER、ADMIN_PASS 和 SECRET_KEY 必须设置")

if not os.environ.get("DB_PASSWORD"):
    raise RuntimeError("环境变量 DB_PASSWORD 必须设置")

# ==================== 限流 ====================
# 注意: 限流状态必须放 Redis，不能放进程内存。gunicorn 跑 4 个 worker 是
# 独立进程，各算各的计数，实际阈值会被放大 4 倍（登录限流 5 次变成 20 次），
# 等于把暴力破解成本降低 4 倍。Redis 不可用时降级为进程内存 + Lock 兜底，
# 保证限流永远不会完全失效。
import threading as _threading





# ==================== 登录限流 ====================










# ==================== 内存缓存 ====================










# ==================== Admin 认证 ====================














# ==================== 登录门禁（主页可逛，搜索/详情/收藏要登录）====================
# 前台搜索/片源暂不强制登录；REQUIRE_LOGIN=1 可重新打开

# 未登录可访问的前缀（主页逛海报 + 登录链路）
_LOGIN_PUBLIC_PREFIXES = (
    "/login",
    "/logout",
    "/favicon",
    "/static/",
    "/manifest.webmanifest",
    "/sw.js",
    "/site-settings.js",
    "/api/user/me",
    "/api/csrf-token",
    "/api/health",
    "/api/site-settings",
    "/api/tmdb/",
    "/api/img_proxy",
    "/api/announcements",
    "/api/stats",
    "/api/telegram/login-config",
    "/api/auth/telegram/",
    "/api/telegram/bot-webhook/",
    "/api/visit",
    "/api/growth",
)




@app.before_request
def require_login_gate():
    """未登录：主页/海报/登录相关放行；搜索与片源等 API 返回 401；个人中心跳登录页。"""
    if not REQUIRE_LOGIN:
        return None
    if session.get("user_id"):
        return None
    if request.method == "OPTIONS":
        return None
    path = request.path or "/"
    if path == "/":
        return None
    for prefix in _LOGIN_PUBLIC_PREFIXES:
        if path == prefix or path.startswith(prefix):
            return None
    # 管理后台仍由 admin_required 处理（未登录也会 401/跳登录）
    if path.startswith("/api/"):
        next_url = _safe_next_url(request.args.get("next") or "/")
        return jsonify({
            "error": "请先登录后再使用搜索与片源",
            "login_required": True,
            "login_url": f"/login?next={next_url}",
        }), 401
    if path.startswith("/profile") or path.startswith("/admin"):
        return redirect(f"/login?next={_safe_next_url(path)}")
    return None


def _is_guest():
    """未登录访客判定（与 require_login_gate 同一口径）。"""
    return not session.get("user_id")








# ==================== OAuth 2.0 (GitHub) ====================










def _get_oauth_github():
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return None
    redirect_uri = _build_oauth_redirect_uri()
    return OAuth2Session(
        GITHUB_CLIENT_ID,
        redirect_uri=redirect_uri,
        scope=["user:email"],
    )






# ==================== Telegram Login Widget ====================
# 硬编码兜底超管 TG ID；后台 settings.telegram_superadmin_ids 可追加（逗号分隔）












def _mask_secret(val: str) -> str:
    if not val:
        return ""
    s = str(val)
    if len(s) <= 10:
        return "*" * len(s)
    return s[:6] + "…" + s[-4:]






















GROWTH_MEMBER_GOAL = 10000








def _telegram_member_count():
    """必加群当前人数。成功则顺带写快照。"""
    chat = _telegram_required_chat()
    if not chat:
        return None, "未配置必加群"
    cache_key = "growth:member_count"
    r = None
    try:
        r = get_redis()
        if r:
            cached = r.get(cache_key)
            if cached:
                return int(cached), None
    except Exception:
        r = None
    try:
        result = _telegram_api("getChatMemberCount", {"chat_id": chat}, timeout=12)
        count = int(result)
    except Exception as e:
        return None, str(e)[:160]
    try:
        if r:
            r.setex(cache_key, 600, str(count))
    except Exception:
        pass
    try:
        db = get_db()
        try:
            cur = db.cursor()
            _ensure_growth_tables(cur)
            cur.execute(
                "SELECT member_count, counted_at FROM group_member_snapshots ORDER BY id DESC LIMIT 1"
            )
            last = cur.fetchone()
            should = True
            if last:
                last_c = last.get("member_count")
                last_t = last.get("counted_at")
                if last_c == count and isinstance(last_t, datetime):
                    if datetime.now() - last_t < timedelta(hours=6):
                        should = False
            if should:
                cur.execute(
                    "INSERT INTO group_member_snapshots (counted_at, member_count) VALUES (NOW(), %s)",
                    (count,),
                )
                db.commit()
        finally:
            db.close()
    except Exception as e:
        app.logger.debug("member snapshot: %s", e)
    return count, None


def _growth_metrics():
    """引流监测：群人数、7 日群活跃、7 日登录、7 日搜索。"""
    goal = GROWTH_MEMBER_GOAL
    members, member_err = _telegram_member_count()
    db = get_db()
    try:
        cur = db.cursor()
        _ensure_growth_tables(cur)
        db.commit()
        cur.execute(
            "SELECT COUNT(*) c FROM group_activity WHERE day >= DATE_SUB(CURDATE(), INTERVAL 6 DAY)"
        )
        chatters_7d = (cur.fetchone() or {}).get("c") or 0
        cur.execute(
            """SELECT day, COUNT(*) c FROM group_activity
               WHERE day >= DATE_SUB(CURDATE(), INTERVAL 13 DAY)
               GROUP BY day ORDER BY day"""
        )
        activity_daily = []
        for row in cur.fetchall() or []:
            activity_daily.append({
                "date": str(row.get("day") or "")[:10],
                "count": row.get("c") or 0,
            })
        cur.execute(
            "SELECT COUNT(*) c FROM users WHERE last_login >= DATE_SUB(NOW(), INTERVAL 7 DAY)"
        )
        logins_7d = (cur.fetchone() or {}).get("c") or 0
        cur.execute(
            "SELECT COUNT(*) c FROM users WHERE last_login >= CURDATE()"
        )
        logins_today = (cur.fetchone() or {}).get("c") or 0
        cur.execute(
            "SELECT COUNT(*) c, COUNT(DISTINCT user_id) u FROM search_logs WHERE created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)"
        )
        row = cur.fetchone() or {}
        searches_7d = row.get("c") or 0
        searchers_7d = row.get("u") or 0
        cur.execute(
            "SELECT COUNT(*) c FROM search_logs WHERE created_at >= CURDATE()"
        )
        searches_today = (cur.fetchone() or {}).get("c") or 0
        cur.execute(
            """SELECT DATE(counted_at) d, MAX(member_count) member_count
               FROM group_member_snapshots
               WHERE counted_at >= DATE_SUB(NOW(), INTERVAL 30 DAY)
               GROUP BY DATE(counted_at)
               ORDER BY d"""
        )
        snaps = []
        for s in cur.fetchall() or []:
            snaps.append({
                "date": str(s.get("d") or "")[:10],
                "count": s.get("member_count") or 0,
            })
    finally:
        db.close()
    progress = 0.0
    if members:
        progress = min(1.0, members / float(goal))
    watery = bool(members and members >= 8000 and chatters_7d < 300)
    return {
        "goal": goal,
        "chat": _telegram_required_chat(),
        "members": members,
        "members_error": member_err,
        "progress": round(progress, 4),
        "ready_to_monetize": False,  # 现阶段只引流，暂不变现
        "watery": watery,
        "group_chatters_7d": int(chatters_7d),
        "group_activity_daily": activity_daily,
        "site_logins_7d": int(logins_7d),
        "site_logins_today": int(logins_today),
        "searches_7d": int(searches_7d),
        "searchers_7d": int(searchers_7d),
        "searches_today": int(searches_today),
        "member_history": snaps[-30:],
    }






















# ==================== Telegram Bot 绑定（深链 /start bind_xxx） ====================






def _telegram_api_proxies():
    return _oauth_http_proxies()


























































# ==================== 主页 ====================


# ==================== API: 统计 ====================
# ── 用户信息 API ──




@app.route("/api/growth")
def api_growth():
    """公开引流信息：进群 / 搜片 Bot / 频道 / 网站。"""
    _ensure_telegram_settings_keys()
    return jsonify(_growth_info())




# ==================== 累计访问 ====================












# ==================== API: 网盘分类标签 ====================


# ==================== API: 资源列表 ====================


# ==================== API: 来源统计 ====================





def _clear_filter_words_cache():
    """清除filter_words缓存"""
    _cache.pop(_FW_CACHE_KEY, None)
    _invalidate_resource_cache()






# ==================== API: 关键词统计 ====================
@app.route("/api/keywords")
@redis_cached(ttl=300, key_prefix="keywords")
def api_keywords():
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT keyword, COUNT(*) as count FROM resources GROUP BY keyword ORDER BY count DESC LIMIT 20"
        )
        return jsonify(list(cur.fetchall()))
    finally:
        db.close()


# ==================== API: 数据导入（带限流） ====================


















# ==================== CSRF Token ====================
@app.route("/api/csrf-token")
def api_csrf_token():
    """返回 CSRF token 给前端"""
    return jsonify({"csrf_token": generate_csrf()})

# ==================== API: 健康检查 ====================
@app.route("/api/health")
def api_health():
    health = {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "services": {},
    }

    try:
        db = get_db()
        cur = db.cursor()
        cur.execute("SELECT COUNT(*) as total FROM resources")
        total = cur.fetchone()["total"]
        db.close()
        health["services"]["database"] = {"status": "connected", "resource_count": total}
    except Exception as e:
        health["services"]["database"] = {"status": "error", "error": str(e)}
        health["status"] = "degraded"

    return jsonify(health)


# ==================== 管理页面 ====================
@app.route("/admin")
@admin_required
def admin_page():
    # Force no-cache with version-busting
    from flask import make_response
    with open("admin.html", "rb") as _f:
        _data = _f.read()
    resp = make_response(_data)
    resp.content_type = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    resp.headers["X-Version"] = "1782288805"
    return resp


# ==================== 用户管理 API ====================















@app.route("/terms")
@app.route("/disclaimer")
def page_terms():
    """使用条款与免责声明页面"""
    return send_from_directory(app.root_path, "terms.html")


# ==================== 积分与签到管理接口 ====================











# ==================== 官方邮箱验证码与邮箱注册 ====================




















# ==================== API: 资源来源管理 ====================








# ==================== 用户信息 API ====================

# ==================== 修改密码（任意登录用户） ====================














# ==================== 搜索历史 API ====================
@app.route("/api/search_history")
def api_search_hist():
    uid = session.get("user_id")
    if not uid: return jsonify({"error": "未登录"}), 401
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT keyword, COUNT(*) as cnt, MAX(created_at) as last_at FROM search_history WHERE user_id = %s GROUP BY keyword ORDER BY last_at DESC LIMIT 30", (uid,))
        items = cur.fetchall()
        for i in items: i["last_at"] = str(i["last_at"]) if i["last_at"] else ""
        return jsonify({"items": items})
    finally: db.close()

@app.route("/api/search_history", methods=["POST"])
@csrf.exempt
def api_search_hist_add():
    uid = session.get("user_id")
    if not uid: return jsonify({"ok": False}), 200
    data = request.get_json()
    kw = data.get("keyword", "").strip()
    if not kw: return jsonify({"ok": False}), 200
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("INSERT INTO search_history (user_id, keyword) VALUES (%s, %s)", (uid, kw))
        db.commit()
        return jsonify({"ok": True})
    finally: db.close()

@app.route("/api/search_history", methods=["DELETE"])
@csrf.exempt
def api_search_hist_clear():
    uid = session.get("user_id")
    if not uid: return jsonify({"error": "未登录"}), 401
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM search_history WHERE user_id = %s", (uid,))
        db.commit()
        return jsonify({"ok": True})
    finally: db.close()

# ==================== 点击统计 ====================
@app.route("/api/click/<int:rid>", methods=["POST"])
def api_click(rid):
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("UPDATE resources SET click_count = click_count + 1 WHERE id = %s", (rid,))
        db.commit()
        _invalidate_resource_cache()
        return jsonify({"ok": True})
    finally: db.close()
# ==================== 个人中心页面 ====================
@app.route("/profile")
@app.route("/profile.html")
def profile_page():
    if not session.get("user_id"):
        return redirect(f"/login?next={_safe_next_url(request.path)}")
    resp = send_from_directory(".", "profile.html")
    resp.cache_control.max_age = 0
    resp.cache_control.no_cache = True
    resp.cache_control.no_store = True
    resp.cache_control.must_revalidate = True
    return resp


# ==================== 搜索日志收集（所有搜索） ====================
@app.route("/api/search_log", methods=["POST"])
def api_search_log():
    """记录搜索关键词（含未登录用户）"""
    data = request.get_json()
    kw = data.get("keyword", "").strip()
    if not kw or len(kw) < 2:
        return jsonify({"ok": False}), 200
    uid = session.get("user_id")
    ip = request.remote_addr
    db = get_db()
    try:
        cur = db.cursor()
        # 检查过滤词
        blocked = [w.lower() for w in _get_cached_filter_words()]
        if any(b in kw.lower() for b in blocked):
            _log_op(uid, session.get("username"), "search_blocked", f"关键词: {kw}", ip)
            return jsonify({"ok": False, "blocked": True}), 200
        # 记录搜索
        cur.execute("INSERT INTO search_logs (user_id, keyword, ip) VALUES (%s, %s, %s)", (uid, kw, ip))
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()




# ==================== 管理员：待导入搜索词 ====================
@app.route("/api/admin/pending_imports")
@admin_required
def api_pending_imports():
    """获取待导入的搜索关键词（聚合去重，排除已有资源的关键词）"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("""
            SELECT sl.keyword, COUNT(*) as search_count, MAX(created_at) as last_search
            FROM search_logs sl
            WHERE sl.is_imported = 0
              AND NOT EXISTS (
                  SELECT 1 FROM resources r WHERE r.keyword = sl.keyword
              )
            GROUP BY sl.keyword ORDER BY search_count DESC, last_search DESC
            LIMIT 100
        """)
        items = cur.fetchall()
        for i in items:
            i["last_search"] = str(i["last_search"]) if i["last_search"] else ""
        return jsonify({"items": items, "total": len(items)})
    finally:
        db.close()


# ==================== 管理员：确认导入 ====================
@app.route("/api/admin/confirm_import", methods=["POST"])
@admin_required

def api_confirm_import():
    """管理员确认导入指定关键词"""
    data = request.get_json()
    keywords = data.get("keywords", [])
    if not keywords:
        return jsonify({"error": "请选择关键词"}), 400

    import requests as http_requests
    API_URL = _get_import_api_urls()[0]
    results = {"total_imported": 0, "details": []}

    db = get_db()
    try:
        cur = db.cursor()
        for kw in keywords:
            try:
                resp = http_requests.post(API_URL, json={"kw": kw, "limit": 30}, timeout=60)
                api_data = resp.json()
                if api_data.get("code") != 0:
                    results["details"].append({"keyword": kw, "error": "API错误"})
                    continue
                merged = api_data["data"].get("merged_by_type", {})
                imported = 0
                for source, items in merged.items():
                    for item in items:
                        cur.execute("""INSERT IGNORE INTO resources
                            (keyword, source, url, title, note, password, datetime, quality, type, year, created_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                            (kw, source, item.get("url", ""), item.get("note", "") or item.get("title", ""),
                             item.get("note", ""), item.get("password", ""), item.get("datetime", ""), "", "", 0))
                        imported += 1
                # 标记为已导入
                cur.execute("UPDATE search_logs SET is_imported = 1 WHERE keyword = %s", (kw,))
                db.commit()
                results["total_imported"] += imported
                results["details"].append({"keyword": kw, "imported": imported})
                time.sleep(1)
            except Exception as e:
                results["details"].append({"keyword": kw, "error": str(e)})
        _log_op(session.get("user_id"), session.get("username"), "import", f"导入{len(keywords)}个关键词")
    finally:
        db.close()
    return jsonify(results)


# ==================== 管理员：操作日志 ====================
@app.route("/api/admin/logs")
@admin_required
def api_operation_logs():
    """获取操作日志"""
    page = request.args.get("page", 1, type=int)
    per_page = min(request.args.get("per_page", 50, type=int), 200)
    action = request.args.get("action", "")
    offset = (page - 1) * per_page
    db = get_db()
    try:
        cur = db.cursor()
        conditions, params = [], []
        if action:
            conditions.append("action = %s")
            params.append(action)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        cur.execute(f"SELECT COUNT(*) as total FROM operation_logs {where}", params)
        total = cur.fetchone()["total"]
        cur.execute(f"SELECT * FROM operation_logs {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
                    params + [per_page, offset])
        items = cur.fetchall()
        for i in items:
            i["created_at"] = str(i["created_at"]) if i["created_at"] else ""
        return jsonify({"items": items, "total": total, "page": page})
    finally:
        db.close()


# ==================== 过滤词管理 ====================
@app.route("/api/admin/filter_words")
@admin_required

def api_filter_words():
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT * FROM filter_words ORDER BY category, id")
        items = cur.fetchall()
        for i in items: i["created_at"] = str(i["created_at"]) if i["created_at"] else ""
        return jsonify({"items": items, "total": len(items)})
    finally:
        db.close()

@app.route("/api/admin/filter_words", methods=["POST"])
@admin_required
def api_filter_words_add():
    data = request.get_json()
    word = data.get("word", "").strip()
    cat = data.get("category", "general")
    if not word: return jsonify({"error": "请输入过滤词"}), 400
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("INSERT IGNORE INTO filter_words (word, category) VALUES (%s, %s)", (word, cat))
        db.commit()
        _clear_filter_words_cache()
        # 后台异步更新这一个新词的打标，不卡前台响应
        import threading
        def _bg_update_one_word(w):
            try:
                d = get_db()
                c = d.cursor()
                c.execute("UPDATE resources SET is_filtered = 1 WHERE is_filtered = 0 AND (title LIKE %s OR note LIKE %s OR keyword LIKE %s)", (f"%{w}%", f"%{w}%", f"%{w}%"))
                d.commit()
                d.close()
            except Exception as e:
                app.logger.error(f"后台更新过滤词 {w} 失败: {e}")
        threading.Thread(target=_bg_update_one_word, args=(word,)).start()
        return jsonify({"ok": True})
    finally:
        db.close()

@app.route("/api/admin/filter_words/<int:fid>", methods=["DELETE"])
@admin_required
def api_filter_words_del(fid):
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM filter_words WHERE id = %s", (fid,))
        db.commit()
        _clear_filter_words_cache()
        # 后台异步重建全量打标
        import threading
        def _bg_rebuild_all():
            try:
                import time
                time.sleep(1) # wait for cache clear
                d = get_db()
                c = d.cursor()
                c.execute("UPDATE resources SET is_filtered = 0")
                words = _get_cached_filter_words()
                for w in words:
                    c.execute("UPDATE resources SET is_filtered = 1 WHERE is_filtered = 0 AND (title LIKE %s OR note LIKE %s OR keyword LIKE %s)", (f"%{w}%", f"%{w}%", f"%{w}%"))
                d.commit()
                d.close()
            except Exception as e:
                app.logger.error(f"后台重建过滤词失败: {e}")
        threading.Thread(target=_bg_rebuild_all).start()
        return jsonify({"ok": True})
    finally:
        db.close()



# ==================== 新功能 API ====================

# ── ① 热门搜索排行 ──


# ── ② 搜索自动补全 ──
@app.route("/api/autocomplete")
def api_autocomplete():
    """输入时返回匹配的搜索建议（搜索建议 + 资源库关键词 + 拼音）"""
    q = request.args.get("q", "").strip()
    if not q or len(q) < 1:
        return jsonify({"items": []})
    db = get_db()
    try:
        cur = db.cursor()
        # 先查搜索建议表
        cur.execute(
            "SELECT keyword, hit_count FROM search_suggestions "
            "WHERE keyword LIKE %s ORDER BY hit_count DESC LIMIT 8",
            (f"%{q}%",)
        )
        items = list(cur.fetchall())
        seen = {it["keyword"] for it in items}
        # 补充资源库高频关键词
        if len(items) < 8:
            if seen:
                placeholders = ",".join(["%s"] * len(seen))
                cur.execute(
                    f"SELECT keyword, COUNT(*) as hit_count FROM resources "
                    f"WHERE keyword LIKE %s AND keyword NOT IN ({placeholders}) "
                    f"GROUP BY keyword ORDER BY hit_count DESC LIMIT %s",
                    [f"%{q}%"] + list(seen) + [8 - len(items)]
                )
            else:
                cur.execute(
                    "SELECT keyword, COUNT(*) as hit_count FROM resources "
                    "WHERE keyword LIKE %s "
                    "GROUP BY keyword ORDER BY hit_count DESC LIMIT %s",
                    (f"%{q}%", 8 - len(items))
                )
            for r in cur.fetchall():
                if r["keyword"] not in seen:
                    items.append(r)
                    seen.add(r["keyword"])
        # 纯拉丁字母：尝试拼音首字母/全拼匹配
        if len(items) < 8 and re.fullmatch(r"[A-Za-z0-9]{1,20}", q):
            try:
                from services import home_feed as hf
                for r in hf.pinyin_candidates(cur, q, limit=8 - len(items)):
                    if r["keyword"] not in seen:
                        items.append(r)
                        seen.add(r["keyword"])
            except Exception:
                pass
        return jsonify({"items": items[:8]})
    finally:
        db.close()


# ── ③ 资源详情面板 ──
# ==================== 众包死链报错 ====================


@app.route("/api/resource/<int:rid>/detail")
def api_resource_detail(rid):
    """返回资源完整详情（含TMDB数据）"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT id, keyword, source, url, title, note, password, "
            "quality, type, year, rating, datetime, images, "
            "tmdb_id, created_at "
            "FROM resources WHERE id = %s", (rid,)
        )
        item = cur.fetchone()
        if not item:
            return jsonify({"error": "资源不存在"}), 404
        # 访客剥离提取码；见审计 P0 REQUIRE_LOGIN=0
        item = _mask_secrets(item)
        return jsonify({"item": item})
    finally:
        db.close()


# ── ④ TMDB 热门排行 ──



# ── ④ 推荐系统 ──
@app.route("/api/recommendations")
def api_recommendations():
    """TMDB 热门排行 + 本地有图资源混合推荐"""
    limit = min(int(request.args.get("limit", 12)), 30)
    db = get_db()
    try:
        cur = db.cursor()
        # 1. 先取有图片的本地热门资源
        cur.execute(
            "SELECT id, title, note, source, url, quality, type, year, rating, images "
            "FROM resources WHERE images IS NOT NULL AND images != '' "
            "ORDER BY created_at DESC LIMIT %s", (limit,)
        )
        local_items = cur.fetchall()
        for it in local_items:
            it["source_type"] = "local"
            # 解析 images JSON 获取海报
            imgs = it.get("images", "")
            if imgs:
                try:
                    import json as _j
                    arr = _j.loads(imgs)
                    it["poster"] = arr[0] if arr else ""
                except Exception:
                    it["poster"] = imgs
            else:
                it["poster"] = ""
        return jsonify({"items": local_items, "strategy": "local_with_posters"})
    finally:
        db.close()


# ── ⑤ 关键词订阅 ──
@app.route("/api/subscriptions")
def api_subscriptions():
    """获取当前用户的关键词订阅"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"items": []})
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT id, keyword, created_at FROM subscriptions "
            "WHERE user_id = %s ORDER BY created_at DESC", (uid,)
        )
        return jsonify({"items": cur.fetchall()})
    finally:
        db.close()


@app.route("/api/subscriptions", methods=["POST"])
@csrf.exempt
def api_subscription_add():
    """添加关键词订阅"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "请先登录"}), 401
    data = request.get_json() or {}
    keyword = (data.get("keyword") or "").strip()
    if not keyword:
        return jsonify({"error": "请输入关键词"}), 400
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "INSERT IGNORE INTO subscriptions (user_id, keyword) VALUES (%s, %s)",
            (uid, keyword)
        )
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/subscriptions/<int:sid>", methods=["DELETE"])
@csrf.exempt
def api_subscription_del(sid):
    """取消关键词订阅"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "请先登录"}), 401
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM subscriptions WHERE id = %s AND user_id = %s", (sid, uid))
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


# ── ⑧ 资源分享 ──
@app.route("/api/resource/<int:rid>/share", methods=["POST"])
@csrf.exempt
def api_resource_share(rid):
    """生成分享链接"""
    import secrets
    token = secrets.token_urlsafe(16)
    uid = session.get("user_id")
    db = get_db()
    try:
        cur = db.cursor()
        # 检查资源是否存在
        cur.execute("SELECT id FROM resources WHERE id = %s", (rid,))
        if not cur.fetchone():
            return jsonify({"error": "资源不存在"}), 404
        cur.execute(
            "INSERT INTO share_links (resource_id, token, created_by) VALUES (%s, %s, %s)",
            (rid, token, uid)
        )
        db.commit()
        share_url = f"{request.host_url}s/{token}"
        return jsonify({"ok": True, "url": share_url, "token": token})
    finally:
        db.close()


@app.route("/s/<token>")
def api_shared_resource(token):
    """通过分享链接访问资源"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT sl.resource_id, sl.click_count, "
            "r.id, r.title, r.note, r.source, r.url, r.quality, r.type, "
            "r.year, r.rating, r.poster_url, r.password "
            "FROM share_links sl "
            "JOIN resources r ON r.id = sl.resource_id "
            "WHERE sl.token = %s", (token,)
        )
        item = cur.fetchone()
        if not item:
            return "链接无效或已过期", 404
        # 更新点击数
        cur.execute(
            "UPDATE share_links SET click_count = click_count + 1 WHERE token = %s", (token,)
        )
        db.commit()
        # 返回简洁的分享页面
        title = item.get("title") or item.get("note") or "网盘资源"
        url = item.get("url", "")
        source = item.get("source", "")
        quality = item.get("quality", "")
        password = item.get("password", "")
        poster = item.get("poster_url", "")

        poster_html = ""
        if poster:
            poster_html = '<img src="' + html_mod.escape(poster, quote=True) + '" style="max-width:200px;border-radius:8px;margin-bottom:1rem">'

        quality_html = ""
        if quality:
            quality_html = '<span class="tag">' + html_mod.escape(quality) + '</span>'

        pw_html = ""
        if password:
            pw_html = '<div class="pw">🔑 提取码: ' + html_mod.escape(password) + '</div>'

        html_content = (
            '<!DOCTYPE html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>' + html_mod.escape(title) + ' - 分享</title>'
            '<style>'
            '*{margin:0;padding:0;box-sizing:border-box}'
            'body{background:#0f0f14;color:#e4e4e7;font-family:-apple-system,sans-serif;'
            'display:flex;align-items:center;justify-content:center;min-height:100vh;padding:1rem}'
            '.card{background:#1a1a24;border:1px solid #2a2a3e;border-radius:16px;padding:2rem;max-width:480px;width:100%;text-align:center}'
            'h2{font-size:1.2rem;margin-bottom:0.5rem}'
            '.tag{display:inline-block;background:#6366f1;color:white;padding:0.2rem 0.6rem;border-radius:6px;font-size:0.75rem;margin:0.2rem}'
            '.url{background:#12121c;border:1px solid #2a2a3e;border-radius:8px;padding:0.8rem;word-break:break-all;margin:1rem 0;font-size:0.85rem;user-select:all}'
            '.pw{color:#f59e0b;font-weight:600;margin:0.5rem 0}'
            '.btn{display:inline-block;background:#6366f1;color:white;padding:0.7rem 2rem;border:none;border-radius:8px;font-size:0.9rem;cursor:pointer;text-decoration:none;margin:0.3rem}'
            '.btn:hover{background:#4f46e5}'
            '.btn2{background:#374151}'
            '</style></head><body><div class="card">'
            + poster_html
            + '<h2>' + html_mod.escape(title) + '</h2>'
            '<div><span class="tag">' + html_mod.escape(source) + '</span>' + quality_html + '</div>'
            '<div class="url" id="u">' + html_mod.escape(url) + '</div>'
            + pw_html
            + '<button class="btn" onclick="copyU()">📋 复制链接</button>'
            '<a class="btn btn2" href="' + html_mod.escape(url, quote=True) + '" target="_blank">🔗 打开网盘</a>'
            '<a class="btn btn2" href="/" style="text-decoration:none">🏠 更多资源</a>'
            '<script>function copyU(){var u=document.getElementById("u").innerText;'
            'navigator.clipboard.writeText(u).then(function(){alert("已复制！")})}</script>'
            '</div></body></html>'
        )
        return html_content
    finally:
        db.close()


# ── ⑨ 后台数据统计面板 ──
@app.route("/api/admin/stats/dashboard")
@admin_required
def api_admin_dashboard():
    """后台统计数据（图表用）"""
    payload = {}
    db = get_db()
    try:
        cur = db.cursor()

        # 1. 每日新增资源（最近30天）
        cur.execute(
            "SELECT DATE(created_at) as date, COUNT(*) as count "
            "FROM resources WHERE created_at >= DATE_SUB(NOW(), INTERVAL 30 DAY) "
            "GROUP BY DATE(created_at) ORDER BY date"
        )
        daily_resources = cur.fetchall()

        # 2. 每日搜索量（最近30天）
        cur.execute(
            "SELECT DATE(created_at) as date, COUNT(*) as count "
            "FROM search_logs WHERE created_at >= DATE_SUB(NOW(), INTERVAL 30 DAY) "
            "GROUP BY DATE(created_at) ORDER BY date"
        )
        daily_searches = cur.fetchall()

        # 3. Top 20 搜索词
        cur.execute(
            "SELECT keyword, COUNT(*) as count FROM search_logs "
            "GROUP BY keyword ORDER BY count DESC LIMIT 20"
        )
        top_searches = cur.fetchall()

        # 4. 资源类型分布
        cur.execute(
            "SELECT COALESCE(type, '未分类') as type, COUNT(*) as count "
            "FROM resources GROUP BY type ORDER BY count DESC"
        )
        type_dist = cur.fetchall()

        # 5. 来源分布
        cur.execute(
            "SELECT source, COUNT(*) as count FROM resources "
            "GROUP BY source ORDER BY count DESC LIMIT 10"
        )
        source_dist = cur.fetchall()

        # 6. 画质分布
        cur.execute(
            "SELECT COALESCE(quality, '未知') as quality, COUNT(*) as count "
            "FROM resources GROUP BY quality ORDER BY count DESC"
        )
        quality_dist = cur.fetchall()

        # 7. 总览数据
        stats = {}
        for tbl in ["resources", "users", "search_logs", "favorites", "filter_words"]:
            cur.execute(f"SELECT COUNT(*) as c FROM {tbl}")
            stats[tbl] = cur.fetchone()["c"]
        total_visits, today_visits = _get_visit_counts()
        stats["total_visits"] = total_visits
        stats["today_visits"] = today_visits

        payload = {
            "daily_resources": daily_resources,
            "daily_searches": daily_searches,
            "top_searches": top_searches,
            "type_dist": type_dist,
            "source_dist": source_dist,
            "quality_dist": quality_dist,
            "overview": stats,
            "total_visits": total_visits,
            "today_visits": today_visits,
        }
    finally:
        db.close()
    try:
        payload["growth"] = _growth_metrics()
    except Exception as e:
        app.logger.warning("growth metrics: %s", e)
        payload["growth"] = {"error": str(e)[:160]}
    return jsonify(payload)


# ── ⑩ API 文档 ──
@app.route("/api/docs")
def api_docs():
    """自动生成 API 文档"""
    docs = []
    for rule in app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        func = app.view_functions.get(rule.endpoint)
        if not func:
            continue
        doc = {
            "path": rule.rule,
            "methods": sorted(rule.methods - {"OPTIONS", "HEAD"}),
            "name": func.__name__,
            "doc": (func.__doc__ or "").strip(),
            "auth": hasattr(func, "__wrapped__"),
        }
        docs.append(doc)
    docs.sort(key=lambda d: d["path"])
    return jsonify({"docs": docs, "total": len(docs)})



# ==================== 后台管理增强 API ====================

# ── 系统设置 ──
@app.route("/api/admin/settings")
@admin_required
def api_admin_settings():
    """获取所有系统设置（敏感值脱敏）"""
    _ensure_telegram_settings_keys()
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT `key`, value, description, updated_at FROM settings ORDER BY `key`")
        items = cur.fetchall()
        secret_keys = {"telegram_bot_token", "admin_pass", "tmdb_api_key", "secret_key"}
        for i in items:
            i["updated_at"] = str(i["updated_at"]) if i.get("updated_at") else ""
            if i.get("key") in secret_keys and i.get("value"):
                i["value_masked"] = _mask_secret(i["value"])
                i["has_value"] = True
                # 前端编辑用：不回传明文；有值时用占位提示
                i["value"] = ""
            else:
                i["has_value"] = bool(i.get("value"))
                i["value_masked"] = ""
        # 附带当前生效的 TG 登录状态（env 兜底也算）
        return jsonify({
            "items": items,
            "telegram_login": {
                "enabled": bool(_telegram_bot_token() and _telegram_bot_username()),
                "bot_username": _telegram_bot_username(),
                "token_configured": bool(_telegram_bot_token()),
                "superadmin_ids": sorted(_telegram_superadmin_ids()),
                "required_chat": _telegram_required_chat(),
                "required_chat_link": (
                    (lambda c: (c if c.startswith("http") else f"https://t.me/{c.lstrip('@')}"))(_telegram_required_chat())
                    if _telegram_required_chat() else ""
                ),
            },
        })
    finally:
        db.close()


@app.route("/api/admin/settings", methods=["POST"])
@admin_required
def api_admin_settings_update():
    """更新系统设置（upsert）"""
    _ensure_telegram_settings_keys()
    data = request.get_json() or {}
    db = get_db()
    try:
        cur = db.cursor()
        updated = 0
        settings_list = data.get("settings", [])
        pairs = []
        if settings_list:
            for item in settings_list:
                if isinstance(item, dict) and "key" in item and "value" in item:
                    pairs.append((item["key"], item["value"]))
        else:
            for k, v in data.items():
                if k in ("admin_pass", "settings"):
                    continue
                pairs.append((k, v))

        for k, v in pairs:
            k = str(k).strip()
            if not k:
                continue
            # 敏感字段留空 = 不修改
            if k in ("telegram_bot_token", "admin_pass", "tmdb_api_key") and (v is None or str(v).strip() == ""):
                continue
            if k == "telegram_bot_username":
                v = str(v).strip().lstrip("@")
            cur.execute("SELECT `key` FROM settings WHERE `key`=%s", (k,))
            if cur.fetchone():
                cur.execute("UPDATE settings SET value=%s WHERE `key`=%s", (str(v), k))
            else:
                cur.execute(
                    "INSERT INTO settings (`key`, value, description) VALUES (%s, %s, %s)",
                    (k, str(v), ""),
                )
            updated += 1

        # 可选：单独改管理员密码字段（旧逻辑兼容）
        admin_pass = data.get("admin_pass")
        if admin_pass:
            cur.execute("SELECT `key` FROM settings WHERE `key`='admin_pass'")
            if cur.fetchone():
                cur.execute("UPDATE settings SET value=%s WHERE `key`='admin_pass'", (str(admin_pass),))
            else:
                cur.execute(
                    "INSERT INTO settings (`key`, value, description) VALUES ('admin_pass', %s, '管理员密码')",
                    (str(admin_pass),),
                )
            updated += 1

        db.commit()
        for ck in list(_cache.keys()):
            if "/api/" in ck:
                del _cache[ck]
        return jsonify({"ok": True, "updated": updated})
    finally:
        db.close()


# ── 资源批量操作 ──
@app.route("/api/admin/search_logs")
@admin_required
def api_admin_search_logs():
    db = get_db()
    try:
        cur = db.cursor()
        per_page = min(int(request.args.get("per_page", 50)), 200)
        page = int(request.args.get("page", 1))
        offset = (page - 1) * per_page
        cur.execute(
            "SELECT id, keyword, user_id, ip, created_at FROM search_logs ORDER BY id DESC LIMIT %s OFFSET %s",
            (per_page, offset),
        )
        items = cur.fetchall()
        cur.execute("SELECT COUNT(*) as c FROM search_logs")
        total = cur.fetchone()["c"]
        return jsonify({"items": items, "total": total, "page": page, "per_page": per_page})
    finally:
        db.close()


@app.route("/api/admin/search_logs/<int:sid>", methods=["DELETE"])
@admin_required
def api_admin_search_logs_delete(sid):
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM search_logs WHERE id=%s", (sid,))
        db.commit()
        return jsonify({"ok": True, "affected": cur.rowcount})
    finally:
        db.close()


@app.route("/api/admin/search_logs/cleanup", methods=["POST"])
@admin_required
def api_admin_search_logs_cleanup():
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT value FROM settings WHERE `key`='search_log_retention_days'")
        row = cur.fetchone()
        days = int(row["value"]) if row and row["value"] else 90
        if days <= 0:
            return jsonify({"ok": True, "deleted": 0, "msg": "永久保留模式，未清理"})
        cur.execute(
            "DELETE FROM search_logs WHERE created_at < DATE_SUB(NOW(), INTERVAL %s DAY)",
            (days,),
        )
        db.commit()
        return jsonify({"ok": True, "deleted": cur.rowcount, "retention_days": days})
    finally:
        db.close()


# ── 资源批量操作 ──
@app.route("/api/admin/resources/batch", methods=["POST"])
@admin_required
def api_admin_resources_batch():
    """批量操作资源: delete/export/update_quality/update_type"""
    data = request.get_json() or {}
    action = data.get("action", "")
    ids = data.get("ids", [])
    keyword = data.get("keyword", "")
    
    if not ids and not keyword:
        return jsonify({"error": "请选择资源或指定关键词"}), 400

    db = get_db()
    try:
        cur = db.cursor()
        
        if keyword:
            where = "WHERE keyword = %s"
            params = [keyword]
        else:
            placeholders = ",".join(["%s"] * len(ids))
            where = f"WHERE id IN ({placeholders})"
            params = ids

        if action == "delete":
            cur.execute(f"DELETE FROM resources {where}", params)
            db.commit()
            _invalidate_resource_cache()
            return jsonify({"ok": True, "affected": cur.rowcount})

        elif action == "export":
            cur.execute(
                f"SELECT id, title, note, source, url, quality, type, password, keyword "
                f"FROM resources {where} ORDER BY created_at DESC LIMIT 5000",
                params
            )
            items = cur.fetchall()
            lines = []
            for it in items:
                title = it.get("title") or it.get("note") or ""
                lines.append(f"{title}	{it.get('source','')}	{it.get('url','')}	{it.get('password','')}")
            return jsonify({"ok": True, "data": "\n".join(lines), "count": len(items)})

        elif action == "update_quality":
            quality = data.get("value", "")
            cur.execute(f"UPDATE resources SET quality = %s {where}", [quality] + params)
            db.commit()
            _invalidate_resource_cache()
            return jsonify({"ok": True, "affected": cur.rowcount})

        elif action == "update_type":
            rtype = data.get("value", "")
            cur.execute(f"UPDATE resources SET type = %s {where}", [rtype] + params)
            db.commit()
            _invalidate_resource_cache()
            return jsonify({"ok": True, "affected": cur.rowcount})

        return jsonify({"error": f"未知操作: {action}"}), 400
    finally:
        db.close()


# ── 资源列表（后台增强版） ──
@app.route("/api/admin/resources")
@admin_required

def api_admin_resources():
    """后台资源列表，支持搜索/排序/分页"""
    page = max(int(request.args.get("page", 1)), 1)
    per_page = min(int(request.args.get("per_page", 50)), 200)
    q = request.args.get("q", "").strip()
    source = request.args.get("source", "")
    rtype = request.args.get("type", "")
    quality = request.args.get("quality", "")
    sort = request.args.get("sort", "created_at")
    order = request.args.get("order", "desc")

    offset = (page - 1) * per_page
    db = get_db()
    try:
        cur = db.cursor()
        conditions, params = [], []
        if q:
            conditions.append("(title LIKE %s OR note LIKE %s OR keyword LIKE %s)")
            params.extend([f"%{q}%"] * 3)
        if source:
            conditions.append("source = %s")
            params.append(source)
        if rtype:
            conditions.append("type = %s")
            params.append(rtype)
        if quality:
            conditions.append("quality = %s")
            params.append(quality)

        link_status = request.args.get("link_status", "").strip()
        if link_status in ("dead", "alive", "unknown"):
            conditions.append("link_status = %s")
            params.append(link_status)
        elif link_status == "unchecked":
            conditions.append("link_status IS NULL AND last_checked IS NULL")

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        allowed_sorts = {"created_at", "id", "title", "source", "quality", "type", "click_count"}
        if sort not in allowed_sorts:
            sort = "created_at"
        order_dir = "DESC" if order == "desc" else "ASC"

        cur.execute(f"SELECT COUNT(*) as total FROM resources {where}", params)
        total = cur.fetchone()["total"]

        cur.execute(
            f"SELECT id, title, note, source, url, quality, type, year, keyword, "
            f"click_count, created_at, link_status, last_checked FROM resources {where} "
            f"ORDER BY CASE WHEN link_status='dead' THEN 1 ELSE 0 END ASC, {sort} {order_dir} LIMIT %s OFFSET %s",
            params + [per_page, offset]
        )
        items = cur.fetchall()
        for i in items:
            i["created_at"] = str(i["created_at"]) if i.get("created_at") else ""

        # 统计信息
        cur.execute("SELECT COUNT(*) as c FROM resources")
        total_all = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(DISTINCT source) as c FROM resources")
        source_count = cur.fetchone()["c"]
        cur.execute("SELECT COUNT(DISTINCT keyword) as c FROM resources")
        kw_count = cur.fetchone()["c"]

        return jsonify({
            "items": items, "total": total, "page": page, "per_page": per_page,
            "total_pages": max(1, (total + per_page - 1) // per_page),
            "stats": {"total_all": total_all, "source_count": source_count, "keyword_count": kw_count}
        })
    finally:
        db.close()


@app.route("/api/admin/resources/<int:rid>", methods=["POST"])
@admin_required
def api_admin_resource_update(rid):
    """单条资源编辑"""
    data = request.get_json() or {}
    fields = []
    params = []
    for col in ("title", "url", "source", "type", "quality", "year"):
        if col in data:
            fields.append(f"{col} = %s")
            params.append(data[col])
    if not fields:
        return jsonify({"error": "无更新字段"}), 400
    params.append(rid)
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(f"UPDATE resources SET {', '.join(fields)} WHERE id = %s", params)
        db.commit()
        _invalidate_resource_cache()
        _log_op(session.get("user_id"), session.get("username"), "resource_update", f"编辑资源 rid={rid}")
        return jsonify({"ok": True, "affected": cur.rowcount})
    finally:
        db.close()


@app.route("/api/admin/duplicates")
@admin_required
def api_admin_duplicates():
    """资源去重：按 URL 或标题分组统计重复（毫秒级高并发子查询优化版）"""
    by = request.args.get("by", "url").strip()
    if by not in ("url", "title", "keyword"):
        by = "url"
    limit = min(int(request.args.get("limit", 50)), 200)
    scan_scope = min(int(request.args.get("scope", 100000)), 300000)
    db = get_db()
    try:
        cur = db.cursor(pymysql.cursors.DictCursor)
        if by == "url":
            cur.execute(
                f"""
                SELECT url as key_val, COUNT(*) as cnt, GROUP_CONCAT(id ORDER BY id DESC) as ids,
                       GROUP_CONCAT(title SEPARATOR ' | ') as titles,
                       GROUP_CONCAT(source SEPARATOR ',') as sources
                FROM (
                    SELECT id, url, title, source FROM resources WHERE url IS NOT NULL AND url != '' ORDER BY id DESC LIMIT %s
                ) sub
                GROUP BY url HAVING cnt > 1 ORDER BY cnt DESC LIMIT %s
                """,
                (scan_scope, limit)
            )
        elif by == "title":
            cur.execute(
                f"""
                SELECT title as key_val, COUNT(*) as cnt, GROUP_CONCAT(id ORDER BY id DESC) as ids,
                       GROUP_CONCAT(url SEPARATOR ' | ') as urls,
                       GROUP_CONCAT(source SEPARATOR ',') as sources
                FROM (
                    SELECT id, title, url, source FROM resources WHERE title IS NOT NULL AND title != '' ORDER BY id DESC LIMIT %s
                ) sub
                GROUP BY title HAVING cnt > 1 ORDER BY cnt DESC LIMIT %s
                """,
                (scan_scope, limit)
            )
        else:
            cur.execute(
                f"""
                SELECT keyword as key_val, COUNT(*) as cnt, GROUP_CONCAT(id ORDER BY id DESC) as ids,
                       GROUP_CONCAT(title SEPARATOR ' | ') as titles,
                       GROUP_CONCAT(source SEPARATOR ',') as sources
                FROM (
                    SELECT id, keyword, title, source FROM resources WHERE keyword IS NOT NULL AND keyword != '' ORDER BY id DESC LIMIT %s
                ) sub
                GROUP BY keyword HAVING cnt > 1 ORDER BY cnt DESC LIMIT %s
                """,
                (scan_scope, limit)
            )
        items = cur.fetchall() or []
        return jsonify({"items": items, "by": by, "total": len(items)})
    finally:
        db.close()


@app.route("/api/admin/duplicates/clean", methods=["POST"])
@admin_required
def api_admin_duplicates_clean():
    """执行真实资源库物理去重：彻底删除多余记录，极速安全版"""
    data = request.get_json() or {}
    by = data.get("by", "url")
    keep = data.get("keep", "newest")
    group_key = data.get("key")

    import pymysql
    conn = pymysql.connect(
        host=DB_CONFIG["host"],
        port=DB_CONFIG["port"],
        user=DB_CONFIG["user"],
        password=DB_CONFIG["password"],
        database=DB_CONFIG["database"],
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        read_timeout=60,
        write_timeout=60,
    )
    try:
        cur = conn.cursor()
        deleted_count = 0
        
        if group_key:
            field = "url" if by == "url" else ("title" if by == "title" else "keyword")
            cur.execute(f"SELECT id FROM resources WHERE {field} = %s ORDER BY id {'DESC' if keep == 'newest' else 'ASC'}", (group_key,))
            rows = cur.fetchall()
            if len(rows) > 1:
                del_ids = [r["id"] for r in rows[1:]]
                for i in range(0, len(del_ids), 200):
                    batch = del_ids[i:i+200]
                    fmt = ','.join(['%s'] * len(batch))
                    cur.execute(f"DELETE FROM resources WHERE id IN ({fmt})", tuple(batch))
                    deleted_count += cur.rowcount
        else:
            order_clause = "ORDER BY id DESC" if keep == "newest" else "ORDER BY id ASC"
            partition_field = "url" if by == "url" else ("title" if by == "title" else "keyword")
            
            cur.execute(f"""
                SELECT r.id 
                FROM (
                    SELECT id, {partition_field},
                           ROW_NUMBER() OVER(PARTITION BY {partition_field} {order_clause}) as rn
                    FROM resources
                    WHERE {partition_field} IS NOT NULL AND {partition_field} != ''
                ) r
                WHERE r.rn > 1
            """)
            rows = cur.fetchall() or []
            del_ids = [row["id"] for row in rows]
            
            if del_ids:
                for i in range(0, len(del_ids), 200):
                    batch = del_ids[i:i+200]
                    fmt = ','.join(['%s'] * len(batch))
                    cur.execute(f"DELETE FROM resources WHERE id IN ({fmt})", tuple(batch))
                    deleted_count += cur.rowcount

        conn.commit()
        _invalidate_resource_cache()
        return jsonify({"ok": True, "deleted_count": deleted_count})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


# ── 自动导入队列 ──
@app.route("/api/admin/import_queue")
@admin_required
def api_admin_import_queue():
    """获取自动导入队列"""
    status = request.args.get("status", "")
    db = get_db()
    try:
        cur = db.cursor()
        if status:
            cur.execute(
                "SELECT * FROM import_queue WHERE status = %s ORDER BY created_at DESC LIMIT 100",
                (status,)
            )
        else:
            cur.execute("SELECT * FROM import_queue ORDER BY created_at DESC LIMIT 100")
        items = cur.fetchall()
        for i in items:
            i["created_at"] = str(i["created_at"]) if i.get("created_at") else ""
            i["updated_at"] = str(i["updated_at"]) if i.get("updated_at") else ""
        return jsonify({"items": items, "total": len(items)})
    finally:
        db.close()


@app.route("/api/admin/import_queue/retry", methods=["POST"])
@admin_required
def api_admin_import_retry():
    """重试失败的导入任务"""
    data = request.get_json() or {}
    ids = data.get("ids", [])
    if not ids:
        return jsonify({"error": "请选择任务"}), 400
    db = get_db()
    try:
        cur = db.cursor()
        placeholders = ",".join(["%s"] * len(ids))
        cur.execute(
            f"UPDATE import_queue SET status='pending', error_msg=NULL WHERE id IN ({placeholders}) AND status='failed'",
            ids
        )
        db.commit()
        return jsonify({"ok": True, "reset": cur.rowcount})
    finally:
        db.close()


# ── 自动导入逻辑（搜索0结果时自动触发并处理） ──
def _auto_import_trigger(keyword):
    """搜索时自动加入队列并立即后台处理。返回值: True=导入中, 'exhausted'=已尝试过无结果, False=不触发"""
    try:
        db = get_db()
        cur = db.cursor()
        # 检查是否已在队列中（正在处理）
        cur.execute(
            "SELECT id, status FROM import_queue WHERE keyword = %s AND status IN ('pending','processing')",
            (keyword,)
        )
        if cur.fetchone():
            db.close()
            return True  # 正在处理中
        # 检查最近是否已经成功导入过（1小时内有结果的不重复导入）
        cur.execute(
            "SELECT id FROM import_queue WHERE keyword = %s AND status = 'done' AND result_count > 0 AND updated_at > DATE_SUB(NOW(), INTERVAL 1 HOUR) LIMIT 1",
            (keyword,)
        )
        if cur.fetchone():
            db.close()
            return False  # 最近已成功导入，跳过
        # 检查自动导入是否开启
        cur.execute("SELECT value FROM settings WHERE `key`='auto_import_enabled'")
        row = cur.fetchone()
        if not row or row["value"] != "1":
            db.close()
            return False
        # 加入队列
        cur.execute(
            "INSERT INTO import_queue (keyword, status) VALUES (%s, 'processing')",
            (keyword,)
        )
        qid = cur.lastrowid
        db.commit()
        db.close()
        # 后台线程立即处理
        import threading
        t = threading.Thread(target=_process_import, args=(keyword, qid), daemon=True)
        t.start()
        return True
    except Exception:
        return False


# ── 自动检测新导入链接有效性 ──
def _auto_check_links_bg(items):
    """后台线程池并发：批量检测新导入资源的链接有效性"""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    def _worker(items):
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
                db = get_db()
                try:
                    cur = db.cursor()
                    cur.execute("UPDATE resources SET last_checked=NOW(), link_status=%s WHERE id=%s", (status, rid))
                    db.commit()
                finally:
                    db.close()
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=10) as pool:
            pool.map(_check_and_update, items)
        _invalidate_resource_cache()

    t = threading.Thread(target=_worker, args=(items,), daemon=True)
    t.start()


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


def _fetch_api(api_url, keyword, limit):
    """从单个API搜索资源"""
    import requests as http_requests
    try:
        resp = http_requests.post(api_url, json={"kw": keyword, "limit": limit}, timeout=60)
        data = resp.json()
        if data.get("code") != 0:
            return []
        merged = data.get("data", {}).get("merged_by_type", {})
        results = []
        for source, items in merged.items():
            for item in items:
                results.append({"source": source, "item": item})
        return results
    except Exception:
        return []


def _process_import(keyword, queue_id):
    """后台处理单个导入任务（支持多API并发）"""
    import threading
    try:
        db = get_db()
        cur = db.cursor()
        # 获取API配置（支持多个，换行分隔）
        cur.execute("SELECT value FROM settings WHERE `key`='import_api_url'")
        row = cur.fetchone()
        api_urls_raw = row["value"] if row else "https://pansou.42078207.qzz.io/api/search\nhttps://pansou.42078207.xyz/api/search"
        api_urls = [u.strip() for u in api_urls_raw.split("\n") if u.strip()]
        if not api_urls:
            api_urls = [api_urls_raw]

        cur.execute("SELECT value FROM settings WHERE `key`='import_api_limit'")
        row = cur.fetchone()
        limit = int(row["value"]) if row else 30
        db.close()

        # 并发请求所有API
        all_results = []
        if len(api_urls) == 1:
            all_results = _fetch_api(api_urls[0], keyword, limit)
        else:
            threads = []
            results_map = {}
            def fetch_one(url, idx):
                results_map[idx] = _fetch_api(url, keyword, limit)
            for i, url in enumerate(api_urls):
                t = threading.Thread(target=fetch_one, args=(url, i))
                threads.append(t)
                t.start()
            for t in threads:
                t.join(timeout=90)
            for i in range(len(api_urls)):
                all_results.extend(results_map.get(i, []))

        # 去重（按URL）
        seen_urls = set()
        unique_results = []
        for r in all_results:
            url = r["item"].get("url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                unique_results.append(r)

        # 写入数据库
        db = get_db()
        try:
            cur = db.cursor()
            imported = 0
            for r in unique_results:
                item = r["item"]
                source = r["source"]
                cur.execute("""INSERT IGNORE INTO resources
                    (keyword, source, url, title, note, password, datetime, quality, type, year, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                    (keyword, source, item.get("url", ""), item.get("note", "") or item.get("title", ""),
                     item.get("note", ""), item.get("password", ""), item.get("datetime", ""), "", "", 0))
                imported += 1

            cur.execute("UPDATE import_queue SET status='done', result_count=%s WHERE id=%s",
                       (imported, queue_id))
            cur.execute("UPDATE search_logs SET is_imported=1 WHERE keyword=%s", (keyword,))
            db.commit()
        finally:
            db.close()

        # 自动检测新导入资源的链接有效性
        if imported > 0:
            _auto_scan_unchecked_bg(min(imported, 50))
    except Exception as e:
        try:
            db = get_db()
            try:
                cur = db.cursor()
                cur.execute("UPDATE import_queue SET status='failed', error_msg=%s WHERE id=%s",
                           (str(e)[:200], queue_id))
                db.commit()
            finally:
                db.close()
        except:
            pass


# ── 用户端：检查导入状态 ──



@app.route("/api/admin/import_queue/<int:qid>", methods=["DELETE"])
@admin_required
def api_admin_import_queue_delete(qid):
    """删除单条队列记录"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM import_queue WHERE id = %s", (qid,))
        db.commit()
        return jsonify({"ok": True, "deleted": cur.rowcount})
    finally:
        db.close()

@app.route("/api/admin/import_queue/clear", methods=["POST"])
@admin_required
def api_admin_import_queue_clear():
    """一键清空所有导入队列"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT COUNT(*) as cnt FROM import_queue")
        cnt = cur.fetchone()["cnt"]
        cur.execute("DELETE FROM import_queue")
        db.commit()
        return jsonify({"ok": True, "deleted": cnt})
    finally:
        db.close()

# ── 后台：手动触发导入队列处理 ──
@app.route("/api/admin/process_queue", methods=["POST"])
@admin_required

def api_admin_process_queue():
    """手动触发处理导入队列"""
    import requests as http_requests
    API_URL = None
    db = get_db()
    try:
        cur = db.cursor()
        # 获取API地址
        cur.execute("SELECT value FROM settings WHERE `key`='import_api_url'")
        row = cur.fetchone()
        API_URL = row["value"] if row else "https://pansou.42078207.qzz.io/api/search"
        
        cur.execute("SELECT value FROM settings WHERE `key`='import_api_limit'")
        row = cur.fetchone()
        limit = int(row["value"]) if row else 30

        # 获取待处理任务
        cur.execute("SELECT * FROM import_queue WHERE status = 'pending' ORDER BY created_at LIMIT 10")
        tasks = cur.fetchall()
        
        processed = 0
        for task in tasks:
            kw = task["keyword"]
            try:
                cur.execute("UPDATE import_queue SET status='processing' WHERE id=%s", (task["id"],))
                db.commit()
                
                resp = http_requests.post(API_URL, json={"kw": kw, "limit": limit}, timeout=60)
                api_data = resp.json()
                if api_data.get("code") != 0:
                    cur.execute("UPDATE import_queue SET status='failed', error_msg=%s WHERE id=%s",
                               (api_data.get("msg", "API错误"), task["id"]))
                    db.commit()
                    continue

                merged = api_data["data"].get("merged_by_type", {})
                imported = 0
                for source, items in merged.items():
                    for item in items:
                        cur.execute("""INSERT IGNORE INTO resources
                            (keyword, source, url, title, note, password, datetime, quality, type, year, created_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                            (kw, source, item.get("url", ""), item.get("note", "") or item.get("title", ""),
                             item.get("note", ""), item.get("password", ""), item.get("datetime", ""), "", "", 0))
                        imported += 1
                
                cur.execute("UPDATE import_queue SET status='done', result_count=%s WHERE id=%s",
                           (imported, task["id"]))
                # 同时标记search_logs
                cur.execute("UPDATE search_logs SET is_imported=1 WHERE keyword=%s", (kw,))
                db.commit()
                processed += 1
            except Exception as e:
                cur.execute("UPDATE import_queue SET status='failed', error_msg=%s WHERE id=%s",
                           (str(e)[:200], task["id"]))
                db.commit()
        
        # 清除缓存
        for k in list(_cache.keys()):
            if "/api/" in k:
                del _cache[k]

        # 导入完成后自动检测新导入资源的链接有效性
        _auto_scan_unchecked_bg(50)

        return jsonify({"ok": True, "processed": processed, "total_pending": len(tasks)})
    finally:
        db.close()




@app.route("/api/admin/logs/clear", methods=["POST"])
@admin_required
def api_admin_logs_clear():
    """清空操作日志"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM operation_logs")
        db.commit()
        return jsonify({"ok": True, "deleted": cur.rowcount})
    finally:
        db.close()

# ==================== API 测试工具 ====================
@app.route("/api/admin/test_apis")
@admin_required
def api_admin_test_apis():
    """测试所有API端点是否正常"""
    import time as _time
    results = []
    db = get_db()
    try:
        cur = db.cursor()
        
        # Test each API
        tests = [
            ("GET", "/api/stats", lambda: cur.execute("SELECT COUNT(*) as c FROM resources")),
            ("GET", "/api/sources", lambda: cur.execute("SELECT DISTINCT source FROM resources LIMIT 1")),
            ("GET", "/api/admin/settings", lambda: cur.execute("SELECT COUNT(*) as c FROM settings")),
            ("GET", "/api/admin/import_queue", lambda: cur.execute("SELECT COUNT(*) as c FROM import_queue")),
            ("GET", "/api/admin/stats/dashboard", lambda: cur.execute("SELECT COUNT(*) as c FROM resources")),
            ("GET", "/api/admin/resources", lambda: cur.execute("SELECT COUNT(*) as c FROM resources")),
            ("GET", "/api/admin/pending_imports", lambda: cur.execute("SELECT COUNT(*) as c FROM search_logs WHERE is_imported=0")),
            ("GET", "/api/admin/logs", lambda: cur.execute("SELECT COUNT(*) as c FROM operation_logs")),
            ("GET", "/api/admin/filter_words", lambda: cur.execute("SELECT COUNT(*) as c FROM filter_words")),
            ("GET", "/api/tmdb/trending", lambda: None),  # External API
            ("GET", "/api/hot_searches", lambda: cur.execute("SELECT keyword FROM search_logs LIMIT 1")),
            ("GET", "/api/autocomplete?q=test", lambda: cur.execute("SELECT 1")),
            ("GET", "/api/docs", lambda: None),
        ]
        
        for method, path, db_check in tests:
            start = _time.time()
            try:
                db_check()
                elapsed = round((_time.time() - start) * 1000, 1)
                results.append({"method": method, "path": path, "status": "ok", "ms": elapsed})
            except Exception as e:
                elapsed = round((_time.time() - start) * 1000, 1)
                results.append({"method": method, "path": path, "status": "error", "error": str(e)[:100], "ms": elapsed})
        
        # DB connection test
        start = _time.time()
        cur.execute("SELECT 1")
        db_ms = round((_time.time() - start) * 1000, 1)
        
        # Table stats
        tables = {}
        for table in ["resources", "users", "search_logs", "favorites", "filter_words", "settings", "import_queue", "operation_logs"]:
            try:
                cur.execute(f"SELECT COUNT(*) as c FROM {table}")
                tables[table] = cur.fetchone()["c"]
            except:
                tables[table] = -1
        
        return jsonify({
            "results": results,
            "db_latency_ms": db_ms,
            "tables": tables,
            "total_ok": sum(1 for r in results if r["status"] == "ok"),
            "total_error": sum(1 for r in results if r["status"] == "error"),
        })
    finally:
        db.close()



# ==================== 失效链接检测 ====================


def _extract_id(url, source):
    """从URL提取分享ID"""
    u = (url or "").lower()
    if "quark" in u or "pan.quark.cn" in u:
        m = re.search(r'/s/([a-zA-Z0-9]+)', url)
        return m.group(1) if m else None
    elif "baidu" in u or "pan.baidu.com" in u:
        m = re.search(r'/s/([a-zA-Z0-9_-]+)', url)
        return m.group(1) if m else None
    elif "aliyun" in u or "alipan" in u or "aliyundrive" in u:
        m = re.search(r'/s/([a-zA-Z0-9]+)', url)
        return m.group(1) if m else None
    elif "xunlei" in u or "pan.xunlei.com" in u:
        m = re.search(r'/s/([a-zA-Z0-9_-]+)', url)
        return m.group(1) if m else None
    elif "115" in u or "115.com" in u:
        m = re.search(r'/s/([a-zA-Z0-9]+)', url)
        return m.group(1) if m else None
    elif "pikpak" in u or "mypikpak" in u:
        m = re.search(r'/s/([a-zA-Z0-9]+)', url)
        return m.group(1) if m else None
    return None
















# ==================== API Docs Page ====================

@app.route("/api-docs")
@app.route("/api-docs.html")
def api_docs_page():
    return send_from_directory(".", "api-docs.html")


# ==================== TMDB Crawler ====================

_tmdb_crawler_status = {"running": False, "progress": 0, "total": 0, "imported": 0, "log": []}

@app.route("/api/admin/tmdb/crawl", methods=["POST"])
@admin_required
def api_tmdb_crawl():
    """启动 TMDB 爬虫（subprocess）"""
    if _tmdb_crawler_status["running"]:
        return jsonify({"ok": False, "error": "爬虫正在运行中"})
    _tmdb_crawler_status.update({"running": True, "progress": 0, "total": 0, "imported": 0, "log": []})
    import subprocess
    subprocess.Popen(
        ["python3", "/app/tmdb_crawler_web.py"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True
    )
    return jsonify({"ok": True, "message": "爬虫已启动"})


@app.route("/api/admin/tmdb/status")
@admin_required
def api_tmdb_status():
    """获取 TMDB 爬虫状态（从 JSON 文件读取）"""
    try:
        with open("/app/data/tmdb_status.json", "r") as f:
            return jsonify(json.load(f))
    except:
        return jsonify(_tmdb_crawler_status)


def _tmdb_crawler_worker():
    """TMDB 爬虫后台工作线程"""
    import socket as _sock
    import ssl as _ssl
    import requests as _req
    import json as _json

    TMDB_KEY = API_KEY = _get_tmdb_api_key()
    SEARCH_URL = _get_import_api_urls()[0]
    endpoints = {
        "趋势(日)": "trending/all/day",
        "趋势(周)": "trending/all/week",
        "电影-热门": "movie/popular",
        "电影-影院": "movie/now_playing",
        "电影-即将": "movie/upcoming",
        "剧集-热门": "tv/popular",
        "剧集-今日播出": "tv/airing_today",
        "剧集-正在播出": "tv/on_the_air",
    }

    def log(m):
        ts = datetime.now().strftime("%H:%M:%S")
        _tmdb_crawler_status["log"].append(f"[{ts}] {m}")

    def tmdb_get(ep, p=1):
        try:
            ip = _sock.getaddrinfo("www.themoviedb.org", 443, _sock.AF_INET)[0][4][0]
            path = f"/3/{ep}?api_key={TMDB_KEY}&language=zh-CN&page={p}"
            s = _sock.create_connection((ip, 443), 10)
            ss = _ssl.create_default_context().wrap_socket(s, server_hostname="api.themoviedb.org")
            ss.sendall(f"GET {path} HTTP/1.1\r\nHost: api.themoviedb.org\r\nAccept: application/json\r\nConnection: close\r\n\r\n".encode())
            r = b""
            while True:
                c = ss.recv(65536)
                if not c: break
                r += c
            ss.close()
            h = r.find(b"\r\n\r\n")
            if h < 0: return None
            body = r[h+4:]
            if b"chunked" in r[:h]:
                lines = body.split(b"\r\n")
                decoded = b""
                for line in lines:
                    if line and not all(c in b"0123456789abcdefABCDEF" for c in line[:8]):
                        decoded += line
                body = decoded
            return _json.loads(body.decode())
        except:
            return None

    try:
        # Phase 1: Fetch TMDB titles
        log("📡 Phase 1: 获取 TMDB 热门标题...")
        titles = []
        seen = set()
        for label, ep in endpoints.items():
            log(f"  [{label}] ...")
            data = tmdb_get(ep)
            if not data:
                log(f"  ✗ 获取失败")
                continue
            count = 0
            for item in data.get("results", []):
                t = (item.get("title") or item.get("name", "")).strip()
                k = t.lower()
                if t and k not in seen:
                    seen.add(k)
                    titles.append(t)
                    count += 1
            log(f"  +{count} (共{len(seen)})")
            time.sleep(0.3)

        _tmdb_crawler_status["total"] = len(titles)
        log(f"📊 共{len(titles)}个标题\n")

        # Phase 2: Search and import
        log("🔍 Phase 2: 搜索网盘资源并导入...")
        db = get_db()
        cur = db.cursor()
        imported = 0

        for i, title in enumerate(titles, 1):
            _tmdb_crawler_status["progress"] = i
            log(f"[{i}/{len(titles)}] 🔍 {title}")
            try:
                resp = _req.post(SEARCH_URL, json={"kw": title, "limit": 30}, timeout=60)
                result = resp.json()
                if result.get("code") != 0:
                    continue
                merged = result.get("data", {}).get("merged_by_type", {})
                items = []
                for src, its in merged.items():
                    items.extend(its)
                if not items:
                    log("  ℹ️ 无结果")
                    continue

                added = 0
                nw = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for it in items:
                    url = it.get("url", "")
                    if not url:
                        continue
                    cur.execute("SELECT 1 FROM resources WHERE url=%s", (url,))
                    if cur.fetchone():
                        continue
                    title_text = it.get("note") or it.get("title") or title
                    src = (it.get("source") or "other").lower()
                    cur.execute(
                        "INSERT INTO resources(url,title,keyword,password,source,datetime,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                        (url, title_text, title, it.get("password", ""), src, nw, nw)
                    )
                    added += 1
                db.commit()
                imported += added
                _tmdb_crawler_status["imported"] = imported
                log(f"  ✅ +{added}" if added else "  ℹ️ 已存在")
            except Exception as e:
                log(f"  ✗ 错误: {str(e)[:60]}")
            time.sleep(0.3)

        cur.close()
        db.close()
        log(f"\n🎉 完成！共{len(titles)}个标题，新增{imported}条资源")
    except Exception as e:
        log(f"\n❌ 爬虫异常: {e}")
    finally:
        _tmdb_crawler_status["running"] = False


# ==================== Multi-Source Crawler ====================

_multi_crawler_status = {"running": False, "phase": "", "progress": 0, "total": 0, "imported": 0, "log": []}

@app.route("/api/admin/multi-crawl", methods=["POST"])
@admin_required
def api_multi_crawl():
    """启动多源爬虫（TVmaze + Trakt + 豆瓣 + TMDB）"""
    if _multi_crawler_status["running"]:
        return jsonify({"ok": False, "error": "多源爬虫正在运行中"})
    _multi_crawler_status.update({"running": True, "phase": "启动中", "progress": 0, "total": 0, "imported": 0, "log": []})
    with open("/app/data/multi_source_status.json", "w") as f:
        json.dump(_multi_crawler_status, f)
    import subprocess
    subprocess.Popen(
        ["python3", "-u", "/app/multi_source_crawler_web.py"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True
    )
    return jsonify({"ok": True, "message": "多源爬虫已启动（TVmaze+Trakt+豆瓣+TMDB）"})


@app.route("/api/admin/multi-crawl/status")
@admin_required
def api_multi_crawl_status():
    """获取多源爬虫状态"""
    try:
        with open("/app/data/multi_source_status.json", "r") as f:
            return jsonify(json.load(f))
    except:
        return jsonify(_multi_crawler_status)


# ==================== OMDb Rating Crawler ====================

_omdb_crawler_status = {"running": False, "progress": 0, "total": 0, "success": 0, "failed": 0, "log": []}

@app.route("/api/admin/omdb/crawl", methods=["POST"])
@admin_required
def api_omdb_crawl():
    """启动OMDb评分爬虫（IMDb+烂番茄+Metacritic）"""
    if _omdb_crawler_status["running"]:
        return jsonify({"ok": False, "error": "评分爬虫正在运行中"})
    _omdb_crawler_status.update({"running": True, "progress": 0, "total": 0, "success": 0, "failed": 0, "log": []})
    with open("/app/data/omdb_status.json", "w") as f:
        json.dump(_omdb_crawler_status, f)
    import subprocess
    subprocess.Popen(
        ["python3", "-u", "/app/omdb_rating_crawler_web.py"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True
    )
    return jsonify({"ok": True, "message": "OMDb评分爬虫已启动（IMDb+烂番茄+Metacritic）"})


@app.route("/api/admin/omdb/status")
@admin_required
def api_omdb_status():
    """获取OMDb评分爬虫状态"""
    try:
        with open("/app/data/omdb_status.json", "r") as f:
            return jsonify(json.load(f))
    except:
        return jsonify(_omdb_crawler_status)


# ==================== 主页增强 API ====================

@app.route("/api/home/posters", methods=["POST"])
@csrf.exempt
def api_home_posters():
    """批量给片名补封面。body: {titles:[...]}"""
    data = request.get_json(silent=True) or {}
    titles = data.get("titles") or []
    if not isinstance(titles, list):
        return jsonify({"items": {}}), 400
    titles = [str(t)[:80] for t in titles if t][:24]
    try:
        from services import tmdb_poster as tp
        items = tp.lookup_posters(titles, get_redis(), _get_tmdb_api_key())
        return jsonify({"items": items})
    except Exception as e:
        app.logger.warning("home posters: %s", e)
        return jsonify({"items": {}, "error": str(e)})


@app.route("/api/home/availability", methods=["POST"])
@csrf.exempt
def api_home_availability():
    """批量片名有源检测。body: {titles:[...]}"""
    data = request.get_json(silent=True) or {}
    titles = data.get("titles") or []
    if not isinstance(titles, list):
        return jsonify({"error": "titles must be list"}), 400
    titles = [str(t)[:80] for t in titles if t][:40]
    db = get_db()
    try:
        from services import home_feed as hf
        cur = db.cursor()
        return jsonify({"items": hf.availability_for_titles(cur, titles)})
    except Exception as e:
        return jsonify({"items": {}, "error": str(e)}), 500
    finally:
        db.close()


@app.route("/api/home/personal")
def api_home_personal():
    """登录用户个性化摘要。"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"login": False, "subscriptions": [], "watchlist_ready": [],
                        "favorites_count": 0, "subscription_new_total": 0})
    db = get_db()
    try:
        from services import home_feed as hf
        cur = db.cursor()
        summary = hf.personal_summary(cur, int(uid))
        summary["login"] = True
        return jsonify(summary)
    except Exception as e:
        return jsonify({"login": True, "error": str(e), "subscriptions": [],
                        "watchlist_ready": [], "favorites_count": 0,
                        "subscription_new_total": 0}), 500
    finally:
        db.close()


@app.route("/api/home/title_detail")
def api_home_title_detail():
    """详情抽屉：按片名聚合本站链接。"""
    title = (request.args.get("title") or "").strip()
    if not title:
        return jsonify({"error": "缺少 title"}), 400
    db = get_db()
    try:
        from services import home_feed as hf
        cur = db.cursor()
        return jsonify(hf.title_detail(cur, title, limit=40))
    except Exception as e:
        return jsonify({"error": str(e), "items": []}), 500
    finally:
        db.close()


# ==================== 数据清洗与分类归一化 ====================

@app.route("/api/admin/cleaner/preview")
@admin_required
def api_admin_cleaner_preview():
    limit = request.args.get("limit", 20, type=int)
    db = get_db()
    try:
        from services import cleaner
        cur = db.cursor()
        preview = cleaner.preview_clean_batch(cur, limit=limit)
        return jsonify(preview)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@app.route("/api/admin/cleaner/run", methods=["POST"])
@admin_required
@csrf.exempt
def api_admin_cleaner_run():
    data = request.get_json(silent=True) or {}
    batch_size = int(data.get("batch_size") or 1000)
    db = get_db()
    try:
        from services import cleaner
        cur = db.cursor()
        result = cleaner.run_clean_batch(cur, batch_size=batch_size)
        db.commit()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        db.close()


# ==================== 去重 / 自动清理 / 订阅推送 ====================

@app.route("/api/admin/dedup/rebuild", methods=["POST"])
@admin_required
@csrf.exempt
def api_admin_dedup_rebuild():
    data = request.get_json(silent=True) or {}
    only_multi = data.get("only_multi", True)
    max_groups = int(data.get("max_groups") or 5000)
    db = get_db()
    try:
        from services import dedup as dedup_svc
        cur = db.cursor()
        result = dedup_svc.rebuild_aggregate(cur, only_multi=bool(only_multi), max_groups=max_groups)
        db.commit()
        try:
            cur.execute(
                "INSERT INTO operation_logs (action, detail) VALUES (%s, %s)",
                ("dedup_rebuild", json.dumps(result, ensure_ascii=False)[:500]),
            )
            db.commit()
        except Exception:
            pass
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        db.close()








@app.route("/api/admin/sub_push/check", methods=["POST"])
@admin_required
@csrf.exempt
def api_admin_sub_push_check():
    data = request.get_json(silent=True) or {}
    dry_run = bool(data.get("dry_run"))
    since_hours = data.get("since_hours")
    since_hours = int(since_hours) if since_hours is not None else None
    db = get_db()
    try:
        from services import sub_push as sp
        cur = db.cursor()
        hits = sp.find_new_for_subscriptions(cur, since_hours=since_hours)
        if dry_run:
            return jsonify({
                "ok": True,
                "dry_run": True,
                "hits": len(hits),
                "preview": [
                    {
                        "user_id": h["user_id"],
                        "keyword": h["keyword"],
                        "telegram_id": h.get("telegram_id"),
                        "count": len(h["resources"]),
                    }
                    for h in hits
                ],
            })

        def _send_tg(chat_id, text):
            _telegram_api("sendMessage", {"chat_id": chat_id, "text": text})

        def _mk_ann(title, content):
            cur.execute(
                "INSERT INTO announcements (title, content, type, active) VALUES (%s,%s,%s,1)",
                (title[:200], content[:2000], "info"),
            )

        result = sp.push_hits(hits, send_telegram=_send_tg, create_announcement=_mk_ann)
        db.commit()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        db.close()


@app.route("/api/subscriptions/new_count")
def api_subscriptions_new_count():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"login": False, "total": 0, "items": []})
    db = get_db()
    try:
        from services import home_feed as hf
        cur = db.cursor()
        summary = hf.personal_summary(cur, int(uid))
        return jsonify({
            "login": True,
            "total": summary.get("subscription_new_total") or 0,
            "items": summary.get("subscriptions") or [],
        })
    except Exception as e:
        return jsonify({"login": True, "total": 0, "items": [], "error": str(e)}), 500
    finally:
        db.close()


# ==================== Static Files ====================

@app.route("/site-settings.js")
def site_settings_js():
    return send_from_directory(".", "site-settings.js")


@app.route("/static/<path:filename>")
def static_files(filename):
    return send_from_directory("static", filename)


@app.route("/manifest.webmanifest")
def web_manifest():
    return send_from_directory(".", "manifest.webmanifest",
                               mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    resp = send_from_directory(".", "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/favicon.ico")
@app.route("/favicon.svg")
def favicon():
    """返回 VaultDrive 自定义 SVG favicon（金色渐变 + 闪电 ⚡）"""
    return send_from_directory(".", "favicon.svg", mimetype="image/svg+xml")


# ==================== SEO: robots + sitemap ====================
@app.route("/robots.txt")
def robots_txt():
    """搜索引擎爬虫规则：允许收录首页，屏蔽后台/API/登录等私有路径。"""
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /api/\n"
        "Disallow: /login\n"
        "Disallow: /profile\n"
        "Sitemap: https://vault.aaaaaaaa.host/sitemap.xml\n"
    )
    return body, 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/sitemap.xml")
def sitemap_xml():
    """站点地图。当前为 SPA，无独立资源详情页，仅收录首页与公开静态页。"""
    base = "https://vault.aaaaaaaa.host"
    lastmod = datetime.now().strftime("%Y-%m-%d")
    urls = [
        ("/", "1.0", "daily"),
        ("/api-docs.html", "0.3", "monthly"),
    ]
    items = "\n".join(
        f"  <url><loc>{base}{p}</loc><lastmod>{lastmod}</lastmod>"
        f"<changefreq>{freq}</changefreq><priority>{pri}</priority></url>"
        for p, pri, freq in urls
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{items}\n"
        "</urlset>\n"
    )
    return xml, 200, {"Content-Type": "application/xml; charset=utf-8"}


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)


# ──────────────── 全局后台死链巡检控制器 ────────────────
import threading
from concurrent.futures import ThreadPoolExecutor







@app.route("/api/admin/resources/<int:rid>/check", methods=["POST"])
@admin_required
def api_admin_resource_check_one(rid):
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id, url, source FROM resources WHERE id=%s", (rid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"ok": False, "error": "资源不存在"}), 404
        status, code, msg = _check_single_link(row["url"], (row.get("source") or "").lower())
        cur.execute("UPDATE resources SET link_status=%s, last_checked=NOW() WHERE id=%s", (status, rid))
        db.commit()
        _invalidate_resource_cache()
        return jsonify({"ok": True, "id": rid, "link_status": status, "code": code, "msg": msg})
    finally:
        db.close()

@app.route("/api/admin/system/flush_cache", methods=["POST"])
@admin_required
def api_admin_system_flush_cache():
    """清空应用缓存。

    修复历史 bug：原实现引用了未定义的 `redis_client`（全局变量实际名为
    `_redis_client`），该分支永远抛 NameError，被外层 except 吞掉后返回泛化错误，
    功能实际从未生效。同时原来的 `flushdb()` 会清空整个 Redis db0 —— 而 db0 与
    Celery broker 共用，flushdb 会连任务队列一起清掉，掀翻死链流水线。

    现改为：只按前缀精确删除本应用的缓存键，绝不触碰 Celery / 访问统计等其他键。
    """
    _APP_CACHE_PREFIXES = (
        "res_web:resources:",
        "res_web:rcount:",
        "res_web:stats:",
        "res_web:keywords:",
        "res_web:hot_searches:",
        "res_web:img:",
        "res_web:ip_geo:",
    )
    try:
        _invalidate_resource_cache()
        removed = 0
        r = get_redis()
        if r is not None:
            for prefix in _APP_CACHE_PREFIXES:
                for key in r.scan_iter(match=prefix + "*", count=500):
                    r.delete(key)
                    removed += 1
        return jsonify({
            "ok": True,
            "msg": f"应用缓存已清空（{removed} 个 Redis 键）",
            "removed": removed,
            "note": "仅清理本应用缓存前缀，Celery 队列与访问统计未受影响",
        })
    except Exception as e:
        app.logger.exception("flush_cache failed")
        return jsonify({"ok": False, "error": str(e)}), 500


# ==================== 插件装配（二期模块化） ====================
from modules import register_modules as _register_modules
_register_modules(app)
