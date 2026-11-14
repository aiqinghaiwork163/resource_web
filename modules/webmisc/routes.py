"""模块 webmisc 路由（自 app.py 抽离，二期模块化）。"""
import hashlib
from collections import OrderedDict
import html as html_mod
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pymysql
import pymysql.cursors
import requests
import requests as http_requests

from flask import Blueprint, current_app, jsonify, make_response, redirect, render_template, render_template_string, request, send_from_directory, session, url_for
from requests_oauthlib import OAuth2Session
from flask_wtf.csrf import generate_csrf

from core.auth import GITHUB_API_URL, GITHUB_AUTHORIZATION_BASE_URL, GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, GITHUB_TOKEN_URL, _build_oauth_redirect_uri, _grant_session, _is_staff_role, _is_superadmin_role, _norm_role, _safe_next_url, admin_required, hash_password, login_required, verify_password
from core.cache import _invalidate_resource_cache, _json_default, _make_cache_key, get_redis, redis_cached
from core.db import DB_CONFIG, _get_setting, _get_tmdb_api_key, db_session, get_db
from core.extensions import csrf
from core.geo import _is_foreign_ip
from core.importsvc import _get_import_api_urls, _mask_secrets
from core.growth import GROWTH_MEMBER_GOAL, TG_BIND_PREFIX, TG_BIND_TTL, _ensure_growth_tables, _ensure_telegram_id_column, _ensure_telegram_settings_keys, _ensure_telegram_webhook, _growth_info, _oauth_http_proxies, _public_site_url, _setting_db, _telegram_api, _telegram_bot_token, _telegram_bot_username, _telegram_group_gate, _telegram_required_chat, _telegram_superadmin_ids, _telegram_webhook_base, _telegram_webhook_secret, _user_pass_internal_beta_gate, group_required_for_favorites
from core.memcache import _cache, cached
from core.oplog import _log_op
from core.query import _FW_CACHE_KEY, _filter_words_condition, _get_cached_filter_words, _merge_source
from core.ratelimit import LOGIN_LOCK_SECONDS, _login_failures, _login_failures_lock, _login_key, check_login_limit, check_rate_limit
from core.visits import _auto_scan_unchecked_bg, _check_single_link, _get_visit_counts, _incr_visit_counts

bp = Blueprint("webmisc", __name__)


_img_cache = OrderedDict()  # url -> (data, content_type, expire)

_IMG_CACHE_MAX = 200  # 单进程内存缓存条目数（Redis 才是主缓存，这里只做热点快取）

_IMG_TTL = 604800  # 7 天

_img_cache_lock = threading.Lock()  # gunicorn 每 worker 2 线程，OrderedDict 需要保护

_IMG_ALLOWED_HOSTS = ("tmdb.org", "doubanio.com")


def _img_cache_evict():
    """淘汰最早的缓存条目，保持 _img_cache 不超过 _IMG_CACHE_MAX"""
    while len(_img_cache) > _IMG_CACHE_MAX:
        _img_cache.popitem(last=False)  # 删除最早插入的条目


def _img_redis_key(url):
    return "res_web:img:" + hashlib.md5(url.encode()).hexdigest()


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


@bp.route("/api/img_proxy")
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
        current_app.logger.warning("img_proxy 拒绝非白名单 URL (reason=%s): %.200s", reason, url)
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
        current_app.logger.warning("img_proxy Redis 读取失败: %s: %s", type(e).__name__, e)

    # L3: 回源 TMDB
    # 禁止重定向：白名单域名仍可能 302 到内网/第三方，跟随等于绕过上面的 SSRF 校验
    try:
        import requests as _req
        r = _req.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"},
                     allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            current_app.logger.warning("img_proxy 回源重定向被拒 %s -> %.200s",
                               url, r.headers.get("Location", ""))
            return "", 400
        if r.status_code == 200:
            ct = r.headers.get("Content-Type", "image/jpeg")
            if not ct.lower().startswith("image/"):
                # 防止把 HTML/脚本等内容以图片名义代理回来
                current_app.logger.warning("img_proxy 回源非图片内容 (%s): %.200s", ct, url)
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
                current_app.logger.warning("img_proxy Redis 写入失败: %s: %s", type(e).__name__, e)
            return _respond(r.content, ct)
    except Exception as e:
        current_app.logger.warning("img_proxy 回源失败 %s: %s: %s", url, type(e).__name__, e)
    return "", 404


@bp.route("/api/growth")
def api_growth():
    """公开引流信息：进群 / 搜片 Bot / 频道 / 网站。"""
    _ensure_telegram_settings_keys()
    return jsonify(_growth_info())


@bp.route("/api/csrf-token")
def api_csrf_token():
    """返回 CSRF token 给前端"""
    return jsonify({"csrf_token": generate_csrf()})


@bp.route("/api/health")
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


@bp.route("/admin")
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


@bp.route("/terms")
@bp.route("/disclaimer")
def page_terms():
    """使用条款与免责声明页面"""
    return send_from_directory(current_app.root_path, "terms.html")


@bp.route("/api/search_history")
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


@bp.route("/api/search_history", methods=["POST"])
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


@bp.route("/api/search_history", methods=["DELETE"])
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


@bp.route("/api/docs")
def api_docs():
    """自动生成 API 文档"""
    docs = []
    for rule in current_app.url_map.iter_rules():
        if rule.endpoint == "static":
            continue
        func = current_app.view_functions.get(rule.endpoint)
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


@bp.route("/api-docs")
@bp.route("/api-docs.html")
def api_docs_page():
    return send_from_directory(".", "api-docs.html")


@bp.route("/site-settings.js")
def site_settings_js():
    return send_from_directory(".", "site-settings.js")


@bp.route("/static/<path:filename>")
def static_files(filename):
    return send_from_directory("static", filename)


@bp.route("/manifest.webmanifest")
def web_manifest():
    return send_from_directory(".", "manifest.webmanifest",
                               mimetype="application/manifest+json")


@bp.route("/sw.js")
def service_worker():
    resp = send_from_directory(".", "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@bp.route("/favicon.ico")
@bp.route("/favicon.svg")
def favicon():
    """返回 VaultDrive 自定义 SVG favicon（金色渐变 + 闪电 ⚡）"""
    return send_from_directory(".", "favicon.svg", mimetype="image/svg+xml")


@bp.route("/robots.txt")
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


@bp.route("/sitemap.xml")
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
