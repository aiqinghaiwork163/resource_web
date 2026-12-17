"""模块 sources 路由（自 app.py 抽离，二期模块化）。"""
import hashlib
import json
import os
import re
import time
from datetime import datetime

from flask import Blueprint, current_app, jsonify, redirect, request, session, url_for
from flask_wtf.csrf import generate_csrf

from core.auth import admin_required, login_required
from core.cache import _invalidate_resource_cache, _json_default, _make_cache_key, get_redis
from core.db import _get_setting, _get_tmdb_api_key, db_session, get_db
from core.extensions import csrf
from core.geo import _is_foreign_ip
from core.growth import _growth_info, group_required_for_favorites
from core.query import _filter_words_condition, _merge_source

bp = Blueprint("sources", __name__)


@bp.route("/api/sources")
def api_sources():
    """获取各来源统计,支持 ?q= 搜索词过滤,插件自动归类"""
    query = request.args.get("q", "").strip()
    
    # v20261217 优化: 加缓存,TTL 1800s
    cache_key = _make_cache_key("sources", query)
    try:
        cached = get_redis().get(cache_key)
        if cached:
            return jsonify(json.loads(cached))
    except Exception:
        pass
    
    db = get_db()
    try:
        cur = db.cursor()
        f_sql, f_params = _filter_words_condition(cur)
        f_where = "AND " + f_sql if f_sql else ""

        if query:
            cur.execute(
                "SELECT source, COUNT(*) as count FROM resources "
                "WHERE (title LIKE %s OR note LIKE %s) " + f_where + " "
                "GROUP BY source ORDER BY count DESC",
                [f"%{query}%", f"%{query}%"] + f_params,
            )
        else:
            cur.execute(
                "SELECT source, COUNT(*) as count FROM resources "
                "WHERE 1=1 " + f_where + " "
                "GROUP BY source ORDER BY count DESC",
                f_params,
            )
        rows = cur.fetchall()

        # 合并 plugin:xxx 到主类型
        merged = {}
        for r in rows:
            key = _merge_source(r["source"])
            merged[key] = merged.get(key, 0) + r["count"]

        result = [{"source": k, "count": v} for k, v in sorted(merged.items(), key=lambda x: -x[1])]
        
        # 写入缓存
        try:
            get_redis().setex(cache_key, 1800, json.dumps(result, ensure_ascii=False, default=_json_default))
        except Exception:
            pass
        
        return jsonify(result)
    finally:
        db.close()


@bp.route("/api/admin/sources")
@admin_required
def api_admin_sources():
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id, name, label, color, active, created_at, updated_at FROM sources ORDER BY id ASC")
        items = cur.fetchall()
        for i in items:
            i["created_at"] = str(i["created_at"]) if i.get("created_at") else ""
            i["updated_at"] = str(i["updated_at"]) if i.get("updated_at") else ""
        return jsonify({"items": items})
    finally:
        db.close()


@bp.route("/api/admin/sources", methods=["POST"])
@admin_required
def api_admin_sources_create():
    data = request.get_json() or {}
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "INSERT INTO sources (name, label, color, active) VALUES (%s,%s,%s,%s)",
            (
                data.get("name", ""),
                data.get("label", ""),
                data.get("color", "#58a6ff"),
                1 if data.get("active", True) else 0,
            ),
        )
        db.commit()
        return jsonify({"ok": True, "id": cur.lastrowid})
    finally:
        db.close()


@bp.route("/api/admin/sources/<int:sid>", methods=["POST"])
@admin_required
def api_admin_sources_update(sid):
    data = request.get_json() or {}
    db = get_db()
    try:
        cur = db.cursor()
        sets, vals = [], []
        for k in ("name", "label", "color"):
            if k in data:
                sets.append(f"{k}=%s")
                vals.append(data[k])
        if "active" in data:
            sets.append("active=%s")
            vals.append(1 if data["active"] else 0)
        if not sets:
            return jsonify({"error": "无有效字段"}), 400
        vals.append(sid)
        cur.execute(f"UPDATE sources SET {','.join(sets)} WHERE id=%s", vals)
        db.commit()
        return jsonify({"ok": True, "affected": cur.rowcount})
    finally:
        db.close()


@bp.route("/api/admin/sources/<int:sid>", methods=["DELETE"])
@admin_required
def api_admin_sources_delete(sid):
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM sources WHERE id=%s", (sid,))
        db.commit()
        return jsonify({"ok": True, "affected": cur.rowcount})
    finally:
        db.close()
