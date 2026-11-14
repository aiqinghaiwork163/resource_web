"""模块 importer 路由（自 app.py 抽离，二期模块化）。"""
import hashlib
import json
import os
import re
import time
import urllib.parse
from datetime import datetime

import requests
import requests as http_requests

from flask import Blueprint, current_app, jsonify, make_response, redirect, render_template, render_template_string, request, send_from_directory, session, url_for
from flask_wtf.csrf import generate_csrf

from core.auth import admin_required, login_required
from core.cache import _invalidate_resource_cache, _json_default, _make_cache_key, get_redis, redis_cached
from core.db import _get_setting, _get_tmdb_api_key, db_session, get_db
from core.extensions import csrf
from core.geo import _is_foreign_ip
from core.growth import _growth_info, group_required_for_favorites
from core.memcache import _cache, cached
from core.oplog import _log_op
from core.query import _filter_words_condition, _merge_source
from core.ratelimit import check_rate_limit
from core.visits import _get_visit_counts, _incr_visit_counts

bp = Blueprint("importer", __name__)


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


@bp.route("/api/online_status")
def api_online_status():
    """查询在线搜索进度（前端轮询用）。
    返回 status: pending(尚未启动) | running | done | error
    """
    keyword = request.args.get("q", "").strip()
    if not keyword:
        return jsonify({"status": "pending", "imported": 0})
    try:
        cache_key = f"online_search_status:{keyword}"
        cached = get_redis().get(cache_key)
        if cached:
            data = json.loads(cached)
            return jsonify(data)
    except Exception:
        pass
    return jsonify({"status": "pending", "imported": 0})


@bp.route("/api/online_results")
def api_online_results():
    """前端兼容接口：返回 DB 里在线搜索的结果（按 created_at DESC 取最近 N 条匹配 keyword 的）。
    不再从 Redis 缓存取原始 items，避免 UI 滑入逻辑走旁路。
    """
    keyword = request.args.get("q", "").strip()
    if not keyword:
        return jsonify({"items": [], "total": 0, "ready": False})
    # 同时返回状态
    status = {"status": "pending", "imported": 0}
    try:
        cache_key = f"online_search_status:{keyword}"
        cached = get_redis().get(cache_key)
        if cached:
            status = json.loads(cached)
    except Exception:
        pass
    # 从 DB 查这次搜索匹配 keyword 的总数
    db = get_db()
    try:
        cur = db.cursor()
        # 在线搜索的记录 = created_at 在最近 60 秒内 + keyword 匹配
        cur.execute(
            """SELECT COUNT(*) AS c FROM resources
               WHERE keyword = %s AND created_at >= DATE_SUB(NOW(), INTERVAL 60 SECOND)""",
            (keyword,)
        )
        total = cur.fetchone()["c"]
        # 取前 50 条展示
        cur.execute(
            """SELECT id, keyword, source, url, title, note, password,
                   quality, type, year, rating, datetime, created_at
            FROM resources
            WHERE keyword = %s AND created_at >= DATE_SUB(NOW(), INTERVAL 60 SECOND)
            ORDER BY created_at DESC LIMIT 50""",
            (keyword,)
        )
        # 访客剥离提取码；见审计 P0 REQUIRE_LOGIN=0
        items = _mask_secrets(cur.fetchall())
        return jsonify({
            "items": items,
            "total": total,
            "ready": status.get("status") in ("done",),
            "status": status.get("status", "pending"),
            "imported": status.get("imported", 0),
        })
    finally:
        db.close()


@bp.route("/api/import", methods=["POST"])
@admin_required
def api_import():
    client_ip = request.remote_addr
    if not check_rate_limit(f"import:{client_ip}"):
        return jsonify({"error": "请求太频繁，请1分钟后再试"}), 429

    data = request.get_json()
    keywords = data.get("keywords", [])
    search_limit = min(data.get("limit", 20), 50)

    if not keywords:
        return jsonify({"error": "请提供keywords参数"}), 400

    API_URL = _get_import_api_urls()[0]
    results = {"total_imported": 0, "details": [], "errors": []}

    db = get_db()
    try:
        with db.cursor() as cur:
            for kw in keywords:
                try:
                    resp = http_requests.post(
                        API_URL, json={"kw": kw, "limit": search_limit}, timeout=60
                    )
                    api_data = resp.json()
                    if api_data.get("code") != 0:
                        results["errors"].append(
                            {"keyword": kw, "error": api_data.get("message", "API错误")}
                        )
                        continue

                    total = api_data["data"]["total"]
                    merged = api_data["data"].get("merged_by_type", {})
                    imported = 0
                    for source, items in merged.items():
                        for item in items:
                            cur.execute(
                                """INSERT IGNORE INTO resources
                                (keyword, source, url, title, note, password, datetime, quality, type, year, created_at)
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                                (
                                    kw,
                                    source,
                                    item.get("url", ""),
                                    item.get("note", "") or item.get("title", ""),
                                    item.get("note", ""),
                                    item.get("password", ""),
                                    item.get("datetime", ""),
                                    "",
                                    "",
                                    0,
                                ),
                            )
                            imported += 1

                    db.commit()
                    results["total_imported"] += imported
                    results["details"].append(
                        {"keyword": kw, "api_total": total, "imported": imported}
                    )
                    time.sleep(1)

                except Exception as e:
                    results["errors"].append({"keyword": kw, "error": str(e)})
                    continue

            cur.execute("SELECT COUNT(*) as total FROM resources")
            results["db_total"] = cur.fetchone()["total"]

    finally:
        db.close()

    return jsonify(results)


@bp.route("/api/tmdb/discover")
def api_tmdb_discover():
    """TMDB Discover API - 按类型/年代等筛选（socket直连）"""
    import socket, ssl as _ssl, json as _json, urllib.parse
    API_KEY = _get_tmdb_api_key()
    media_type = request.args.get("type", "movie")
    genre = request.args.get("genre", "").strip()
    page = request.args.get("page", "1")
    sort = request.args.get("sort", "popularity.desc").strip() or "popularity.desc"
    vote = request.args.get("vote", "").strip()
    orig_lang = request.args.get("with_original_language", "").strip()

    cache_key = f"tmdb_discover:{media_type}:{genre}:{page}:{sort}:{vote}:{orig_lang}"
    now = time.time()
    if cache_key in _cache:
        cached_data, expire = _cache[cache_key]
        if now < expire:
            return jsonify(cached_data)

    params = f"api_key={API_KEY}&language=zh-CN&sort_by={sort}&page={page}"
    if vote:
        params += f"&vote_count.gte={vote}"
    else:
        params += "&vote_count.gte=50"
    if genre:
        params += f"&with_genres={genre}"
    if orig_lang:
        params += f"&with_original_language={orig_lang}"
    path = f"/3/discover/{media_type}?{params}"

    try:
        ip = socket.getaddrinfo("www.themoviedb.org", 443, socket.AF_INET)[0][4][0]
        s = socket.create_connection((str(ip), 443), timeout=5)
        s.settimeout(5)
        ss = _ssl.create_default_context().wrap_socket(s, server_hostname="api.themoviedb.org")
        ss.settimeout(5)
        ss.sendall(
            f"GET {path} HTTP/1.1\r\nHost: api.themoviedb.org\r\n"
            f"Accept: application/json\r\nConnection: close\r\n\r\n".encode()
        )
        r = b""
        while True:
            c = ss.recv(65536)
            if not c:
                break
            r += c
        ss.close()
        h = r.find(b"\r\n\r\n")
        if h < 0:
            if cache_key in _cache:
                return jsonify(_cache[cache_key][0])
            return jsonify({"items": [], "error": "no response"})
        body = r[h + 4:]
        if b"chunked" in r[:h]:
            r2 = body; body = b""
            while r2:
                e = r2.find(b"\r\n")
                if e < 0:
                    break
                try:
                    sz = int(r2[:e], 16)
                except:
                    break
                if sz == 0:
                    break
                body += r2[e + 2:e + 2 + sz]
                r2 = r2[e + 2 + sz + 2:]
        d = _json.loads(body)
        items = []
        for it in d.get("results", [])[:20]:
            poster_path = it.get("poster_path", "")
            backdrop_path = it.get("backdrop_path", "")
            items.append({
                "tmdb_id": it.get("id"),
                "title": it.get("title") or it.get("name", ""),
                "year": (it.get("release_date") or it.get("first_air_date") or "")[:4],
                "rating": round(it.get("vote_average", 0), 1),
                "overview": it.get("overview", ""),
                "media_type": media_type,
                "poster": "/api/img_proxy?url=" + urllib.parse.quote("https://image.tmdb.org/t/p/w342" + poster_path) if poster_path else "",
                "backdrop": "/api/img_proxy?url=" + urllib.parse.quote("https://image.tmdb.org/t/p/w780" + backdrop_path) if backdrop_path else ""
            })
        result = {"items": items, "total": d.get("total_results", 0)}
        _cache[cache_key] = (result, now + 1800)
        return jsonify(result)
    except Exception as e:
        if cache_key in _cache:
            return jsonify(_cache[cache_key][0])
        return jsonify({"error": str(e), "items": []}), 500


@bp.route("/api/tmdb/trending")
def api_tmdb_trending():
    """TMDB 热门排行（绕GFW直连），带缓存+超时+故障降级"""
    import socket, ssl as _ssl, json as _json, urllib.parse
    # 兼容前端 type 参数：week/day/movie/tv
    req_type = request.args.get("type", "")
    if req_type in ("movie", "tv"):
        media = req_type
        time_window = "week"
    elif req_type in ("day",):
        media = "all"
        time_window = "day"
    else:
        media = request.args.get("media", "all")
        time_window = request.args.get("time", "week")
    page = min(int(request.args.get("page", 1)), 10)
    API_KEY = _get_tmdb_api_key()
    TMDB_TTL = 1800  # 30 minutes cache

    # 生成缓存 key
    cache_key = f"tmdb_trending:{media}:{time_window}:{page}"
    rkey = _make_cache_key("tmdb_trending", media, time_window, page)
    now = time.time()

    # 检查缓存：Redis(跨worker共享) → 进程内 _cache(兜底)
    try:
        cached = get_redis().get(rkey)
        if cached:
            result_data = json.loads(cached)
            # 顺带回填进程内缓存，减少 Redis 往返
            _cache[cache_key] = (result_data, now + TMDB_TTL)
            return jsonify(result_data)
    except Exception:
        pass
    if cache_key in _cache:
        cached_data, expire = _cache[cache_key]
        if now < expire:
            return jsonify(cached_data)

    ep = f"trending/{media}/{time_window}"
    path = f"/3/{ep}?api_key={API_KEY}&language=zh-CN&page={page}"
    try:
        ip = socket.getaddrinfo("www.themoviedb.org", 443, socket.AF_INET)[0][4][0]
        s = socket.create_connection((str(ip), 443), timeout=5)
        s.settimeout(5)  # 读取也限5秒
        ss = _ssl.create_default_context().wrap_socket(s, server_hostname="api.themoviedb.org")
        ss.settimeout(5)
        ss.sendall(
            f"GET {path} HTTP/1.1\r\nHost: api.themoviedb.org\r\n"
            f"Accept: application/json\r\nConnection: close\r\n\r\n".encode()
        )
        r = b""
        while True:
            c = ss.recv(65536)
            if not c:
                break
            r += c
        ss.close()
        h = r.find(b"\r\n\r\n")
        if h < 0:
            # 无响应头，降级返回缓存或空
            if cache_key in _cache:
                return jsonify(_cache[cache_key][0])
            return jsonify({"items": [], "error": "no response"})
        body = r[h + 4:]
        if b"chunked" in r[:h]:
            r2 = body; body = b""
            while r2:
                e = r2.find(b"\r\n")
                if e < 0:
                    break
                try:
                    sz = int(r2[:e], 16)
                except ValueError:
                    break
                if sz == 0:
                    break
                body += r2[e + 2:e + 2 + sz]
                r2 = r2[e + 2 + sz + 2:]
        data = _json.loads(body)
        items = []
        for it in data.get("results", [])[:20]:
            items.append({
                "title": it.get("title") or it.get("name") or "",
                "overview": (it.get("overview") or "")[:280],
                "poster": ("/api/img_proxy?url=" + urllib.parse.quote("https://image.tmdb.org/t/p/w342" + it["poster_path"])) if it.get("poster_path") else "",
                "backdrop": ("/api/img_proxy?url=" + urllib.parse.quote("https://image.tmdb.org/t/p/w780" + it["backdrop_path"])) if it.get("backdrop_path") else "",
                "rating": round(it.get("vote_average", 0), 1),
                "media_type": it.get("media_type", ""),
                "year": (it.get("release_date") or it.get("first_air_date") or "")[:4],
                "tmdb_id": it.get("id"),
                "genre_ids": it.get("genre_ids") or [],
            })
        result_data = {"items": items, "total": data.get("total_results", 0)}
        # 写入缓存（存数据字典，不存response对象，防止gzip中间件重复压缩）
        _cache[cache_key] = (result_data, now + TMDB_TTL)
        try:
            get_redis().setex(rkey, TMDB_TTL, json.dumps(result_data, default=_json_default))
        except Exception:
            pass  # Redis 写入失败不影响响应
        return jsonify(result_data)
    except Exception as e:
        # 外部API故障，返回缓存的旧数据
        try:
            cached = get_redis().get(rkey)
            if cached:
                result_data = json.loads(cached)
                _cache[cache_key] = (result_data, now + TMDB_TTL)
                return jsonify(result_data)
        except Exception:
            pass
        if cache_key in _cache:
            return jsonify(_cache[cache_key][0])
        return jsonify({"items": [], "error": str(e)})


@bp.route("/api/import_status")
def api_import_status():
    """用户搜索后检查是否有自动导入进行中"""
    keyword = request.args.get("q", "").strip()
    if not keyword:
        return jsonify({"importing": False})
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT status, result_count, created_at FROM import_queue "
            "WHERE keyword = %s ORDER BY created_at DESC LIMIT 1",
            (keyword,)
        )
        row = cur.fetchone()
        if not row:
            return jsonify({"importing": False})
        return jsonify({
            "importing": row["status"] in ("pending", "processing"),
            "status": row["status"],
            "result_count": row.get("result_count", 0),
            "created_at": str(row["created_at"]) if row.get("created_at") else ""
        })
    finally:
        db.close()
