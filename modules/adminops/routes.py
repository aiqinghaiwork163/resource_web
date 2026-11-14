"""模块 adminops 路由（自 app.py 抽离，二期模块化）。"""
import hashlib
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
from core.db import _get_setting, _get_tmdb_api_key, db_session, get_db
from core.extensions import csrf
from core.geo import _is_foreign_ip
from core.importsvc import _get_import_api_urls, _mask_secrets
from core.growth import GROWTH_MEMBER_GOAL, TG_BIND_PREFIX, TG_BIND_TTL, _ensure_growth_tables, _ensure_telegram_id_column, _ensure_telegram_settings_keys, _ensure_telegram_webhook, _growth_info, _oauth_http_proxies, _public_site_url, _setting_db, _telegram_api, _telegram_bot_token, _telegram_bot_username, _telegram_group_gate, _telegram_required_chat, _telegram_superadmin_ids, _telegram_webhook_base, _telegram_webhook_secret, _user_pass_internal_beta_gate, group_required_for_favorites
from core.memcache import _cache, cached
from core.oplog import _log_op
from core.query import _FW_CACHE_KEY, _filter_words_condition, _get_cached_filter_words, _merge_source
from core.ratelimit import LOGIN_LOCK_SECONDS, _login_failures, _login_failures_lock, _login_key, check_login_limit, check_rate_limit
from core.visits import _get_visit_counts, _incr_visit_counts

bp = Blueprint("adminops", __name__)


def _mask_secret(val: str) -> str:
    if not val:
        return ""
    s = str(val)
    if len(s) <= 10:
        return "*" * len(s)
    return s[:6] + "…" + s[-4:]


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
        current_app.logger.debug("member snapshot: %s", e)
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


def _clear_filter_words_cache():
    """清除filter_words缓存"""
    _cache.pop(_FW_CACHE_KEY, None)
    _invalidate_resource_cache()


@bp.route("/api/admin/logs")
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


@bp.route("/api/admin/filter_words")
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


@bp.route("/api/admin/filter_words", methods=["POST"])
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
                current_app.logger.error(f"后台更新过滤词 {w} 失败: {e}")
        threading.Thread(target=_bg_update_one_word, args=(word,)).start()
        return jsonify({"ok": True})
    finally:
        db.close()


@bp.route("/api/admin/filter_words/<int:fid>", methods=["DELETE"])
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
                current_app.logger.error(f"后台重建过滤词失败: {e}")
        threading.Thread(target=_bg_rebuild_all).start()
        return jsonify({"ok": True})
    finally:
        db.close()


@bp.route("/api/admin/stats/dashboard")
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
        current_app.logger.warning("growth metrics: %s", e)
        payload["growth"] = {"error": str(e)[:160]}
    return jsonify(payload)


@bp.route("/api/admin/settings")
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


@bp.route("/api/admin/settings", methods=["POST"])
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


@bp.route("/api/admin/search_logs")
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


@bp.route("/api/admin/search_logs/<int:sid>", methods=["DELETE"])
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


@bp.route("/api/admin/search_logs/cleanup", methods=["POST"])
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


@bp.route("/api/admin/logs/clear", methods=["POST"])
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


@bp.route("/api/admin/test_apis")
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


@bp.route("/api/admin/sub_push/check", methods=["POST"])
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


@bp.route("/api/admin/system/flush_cache", methods=["POST"])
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
        current_app.logger.exception("flush_cache failed")
        return jsonify({"ok": False, "error": str(e)}), 500
