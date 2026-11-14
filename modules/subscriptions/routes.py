"""模块 subscriptions 路由（自 app.py 抽离，二期模块化）。"""
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pymysql
import pymysql.cursors
import requests
import requests as http_requests

from flask import Blueprint, current_app, jsonify, make_response, redirect, render_template, render_template_string, request, send_from_directory, session, url_for
from requests_oauthlib import OAuth2Session
from flask_wtf.csrf import generate_csrf

from core.auth import GITHUB_API_URL, GITHUB_AUTHORIZATION_BASE_URL, GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, GITHUB_TOKEN_URL, _build_oauth_redirect_uri, _grant_session, _is_staff_role, _is_superadmin_role, _norm_role, _safe_next_url, admin_required, hash_password, login_required, verify_password
from core.cache import _invalidate_resource_cache, _json_default, _make_cache_key, get_redis, redis_cached
from core.db import _get_setting, _get_tmdb_api_key, db_session, get_db
from core.extensions import csrf
from core.geo import _is_foreign_ip
from core.importsvc import _get_import_api_urls, _mask_secrets
from core.growth import TG_BIND_PREFIX, TG_BIND_TTL, _ensure_growth_tables, _ensure_telegram_id_column, _ensure_telegram_settings_keys, _ensure_telegram_webhook, _growth_info, _oauth_http_proxies, _public_site_url, _setting_db, _telegram_api, _telegram_bot_token, _telegram_bot_username, _telegram_group_gate, _telegram_required_chat, _telegram_superadmin_ids, _telegram_webhook_base, _telegram_webhook_secret, _user_pass_internal_beta_gate, group_required_for_favorites
from core.memcache import _cache, cached
from core.oplog import _log_op
from core.query import _filter_words_condition, _get_cached_filter_words, _merge_source
from core.ratelimit import LOGIN_LOCK_SECONDS, _login_failures, _login_failures_lock, _login_key, check_login_limit, check_rate_limit
from core.visits import _get_visit_counts, _incr_visit_counts

bp = Blueprint("subscriptions", __name__)


@bp.route("/api/subscriptions")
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


@bp.route("/api/subscriptions", methods=["POST"])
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


@bp.route("/api/subscriptions/<int:sid>", methods=["DELETE"])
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


@bp.route("/api/subscriptions/new_count")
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
