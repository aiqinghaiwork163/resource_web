"""模块 adminres 路由（自 app.py 抽离，二期模块化）。"""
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

bp = Blueprint("adminres", __name__)


@bp.route("/api/admin/pending_imports")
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


@bp.route("/api/admin/confirm_import", methods=["POST"])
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


@bp.route("/api/admin/resources/batch", methods=["POST"])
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


@bp.route("/api/admin/resources")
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


@bp.route("/api/admin/resources/<int:rid>", methods=["POST"])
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


@bp.route("/api/admin/duplicates")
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


@bp.route("/api/admin/duplicates/clean", methods=["POST"])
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


@bp.route("/api/admin/import_queue")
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


@bp.route("/api/admin/import_queue/retry", methods=["POST"])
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


@bp.route("/api/admin/import_queue/<int:qid>", methods=["DELETE"])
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


@bp.route("/api/admin/import_queue/clear", methods=["POST"])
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


@bp.route("/api/admin/process_queue", methods=["POST"])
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


@bp.route("/api/admin/cleaner/preview")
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


@bp.route("/api/admin/cleaner/run", methods=["POST"])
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


@bp.route("/api/admin/dedup/rebuild", methods=["POST"])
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


@bp.route("/api/admin/resources/<int:rid>/check", methods=["POST"])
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
