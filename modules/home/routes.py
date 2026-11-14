"""模块 home 路由（自 app.py 抽离，二期模块化）。"""
import hashlib
import json
import os
import re
import time
from datetime import datetime

from flask import Blueprint, current_app, jsonify, make_response, redirect, render_template, render_template_string, request, send_from_directory, session, url_for
from flask_wtf.csrf import generate_csrf

from core.auth import admin_required, login_required
from core.cache import _invalidate_resource_cache, _json_default, _make_cache_key, get_redis, redis_cached
from core.db import _get_setting, _get_tmdb_api_key, db_session, get_db
from core.extensions import csrf
from core.geo import _is_foreign_ip
from core.growth import _growth_info, group_required_for_favorites
from core.query import _filter_words_condition, _merge_source
from core.visits import _get_visit_counts, _incr_visit_counts

bp = Blueprint("home", __name__)


@bp.route("/")
def index():
    resp = send_from_directory(".", "index.html")
    resp.cache_control.max_age = 0
    resp.cache_control.no_cache = True
    resp.cache_control.no_store = True
    resp.cache_control.must_revalidate = True
    return resp


@bp.route("/api/site-settings")
def api_site_settings():
    """获取公开的网站设置（不需要登录）"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT `key`, `value` FROM settings WHERE `key` IN ('site_name', 'site_footer', 'announcement_title', 'announcement_content', 'announcement_type', 'announcement_active')")
        items = cur.fetchall()
        result = {item["key"]: item["value"] for item in items}
        return jsonify(result)
    finally:
        db.close()


@bp.route("/api/stats")
@redis_cached(ttl=300, key_prefix="stats")
def api_stats():
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT COUNT(*) as total FROM resources")
        total = cur.fetchone()["total"]
        cur.execute("SELECT DISTINCT type FROM resources WHERE type != '' ORDER BY type")
        types = [r["type"] for r in cur.fetchall()]
        cur.execute("SELECT DISTINCT quality FROM resources WHERE quality != '' ORDER BY quality")
        qualities = [r["quality"] for r in cur.fetchall()]
        return jsonify({"total": total, "types": types, "qualities": qualities})
    finally:
        db.close()


@bp.route("/api/visit", methods=["POST"])
@csrf.exempt
def api_visit_track():
    """首页访问打点：同浏览器 30 分钟内只计 1 次，防刷新刷量"""
    cookie_name = "vd_visit_dedupe"
    if request.cookies.get(cookie_name):
        total, today = _get_visit_counts()
        return jsonify({"ok": True, "counted": False, "total": total, "today": today})
    total, today = _incr_visit_counts()
    resp = jsonify({"ok": True, "counted": True, "total": total, "today": today})
    resp.set_cookie(
        cookie_name,
        "1",
        max_age=1800,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    return resp


@bp.route("/api/visit")
def api_visit_get():
    """读取累计/今日访问（无需登录）"""
    total, today = _get_visit_counts()
    return jsonify({"total": total, "today": today})


@bp.route("/api/src_tags")
def api_src_tags():
    """获取按关键词搜索结果的网盘来源分布"""
    query = request.args.get("q", "").strip()
    db = get_db()
    try:
        cur = db.cursor()
        if query:
            cur.execute(
                "SELECT source, COUNT(*) as cnt FROM resources "
                "WHERE (title LIKE %s OR keyword LIKE %s OR note LIKE %s) "
                "GROUP BY source ORDER BY cnt DESC",
                (f"%{query}%", f"%{query}%", f"%{query}%"),
            )
        else:
            cur.execute(
                "SELECT source, COUNT(*) as cnt FROM resources "
                "GROUP BY source ORDER BY cnt DESC"
            )
        tags = [{"source": r["source"], "cnt": r["cnt"]} for r in cur.fetchall()]
        return jsonify({"ok": True, "tags": tags})
    finally:
        db.close()


@bp.route("/api/hot_searches")
@redis_cached(ttl=300, key_prefix="hot_searches")
def api_hot_searches():
    """返回 Top 10 热搜词"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT keyword, hit_count as count FROM search_suggestions "
            "ORDER BY hit_count DESC LIMIT 10"
        )
        return jsonify({"items": cur.fetchall()})
    finally:
        db.close()
