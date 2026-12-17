"""模块 resources 路由（自 app.py 抽离，二期模块化）。"""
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
from core.importsvc import _get_import_api_urls, _mask_secrets
from core.growth import _growth_info, group_required_for_favorites
from core.memcache import _cache, cached
from core.oplog import _log_op
from core.query import _filter_words_condition, _merge_source
from core.ratelimit import check_rate_limit
from core.visits import _get_visit_counts, _incr_visit_counts

bp = Blueprint("resources", __name__)


def _parse_online_items(keyword, api_data):
    """解析 pansou API 返回数据为标准 items 列表"""
    merged = api_data.get("data", {}).get("merged_by_type", {})
    items = []
    for src, lst in merged.items():
        for it in lst:
            items.append({
                "id": None,
                "keyword": keyword,
                "source": src,
                "url": it.get("url", ""),
                "title": it.get("note", "") or it.get("title", ""),
                "note": it.get("note", ""),
                "password": it.get("password", ""),
                "quality": it.get("quality", ""),
                "type": it.get("type", ""),
                "year": it.get("year", 0),
                "rating": None,
                "datetime": it.get("datetime", ""),
                "created_at": None,
            })
    return items


def _background_import(keyword, items, return_counts=False):
    """后台自动将在线搜索结果入库，跳过已标记失效的URL
    return_counts=True 时返回 (imported, skipped_dead) 元组，否则返回 None
    """
    try:
        db = get_db()
        cur = db.cursor()
        imported = 0
        skipped_dead = 0
        for it in items:
            url = it.get("url", "")
            if not url:
                continue
            # 检查 URL 是否已标记为失效
            try:
                cur.execute(
                    "SELECT id FROM resources WHERE url = %s AND link_status = 'dead' LIMIT 1",
                    (url,)
                )
                if cur.fetchone():
                    skipped_dead += 1
                    continue
            except Exception:
                pass
            try:
                cur.execute(
                    """INSERT IGNORE INTO resources
                    (keyword, source, url, title, note, password, datetime, quality, type, year, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                    (
                        keyword,
                        it.get("source", ""),
                        url,
                        it.get("title", ""),
                        it.get("note", ""),
                        it.get("password", ""),
                        it.get("datetime", ""),
                        it.get("quality", ""),
                        it.get("type", ""),
                        it.get("year", 0),
                    ),
                )
                if cur.rowcount > 0:
                    imported += 1
            except Exception:
                continue
        db.commit()
        db.close()
        if imported > 0 or skipped_dead > 0:
            msg = f"[auto-import] '{keyword}': imported {imported}"
            if skipped_dead > 0:
                msg += f", skipped {skipped_dead} dead"
            print(msg)
        if return_counts:
            return imported, skipped_dead
    except Exception as e:
        print(f"[auto-import] error for '{keyword}': {e}")
        if return_counts:
            return 0, 0


def _should_run_online_search(keyword, cooldown_seconds=600):
    """v20260807_152427: 是否应触发在线搜索？

    去重逻辑：
    - Redis 中 status='running' → 正在搜，跳过（避免重复启动）
    - Redis 中 status='done' 且在 cooldown_seconds 内 → 刚搜过，跳过（避免刷接口）
    - Redis 中状态 'error' 或不存在 → 可以启动

    这样保证同一个 keyword 在 cooldown 时间内只搜一次，但用户能即时看到上次结果。
    """
    try:
        status_key = f"online_search_status:{keyword}"
        cached = get_redis().get(status_key)
        if not cached:
            return True  # 从未搜过
        data = json.loads(cached)
        status = data.get("status", "")
        if status == "running":
            return False  # 正在搜
        if status == "done":
            # 检查是否在冷却时间内
            started_at = data.get("started_at", 0)
            if time.time() - started_at < cooldown_seconds:
                return False  # 刚搜过，跳过
            return True  # 冷却时间过了，可以重新搜
        # error 或其他状态 → 可以搜
        return True
    except Exception:
        return True  # 出错时允许搜（保守）


def _async_online_search(keyword, limit=20):
    """异步在线搜索：后台调用 pansou，结果直接入库（DB 是唯一真实来源）
    Redis 只用于存状态/进度给前端轮询，不存 items 数据本身。
    """
    status_key = f"online_search_status:{keyword}"
    try:
        # 标记开始
        try:
            get_redis().setex(status_key, 300, json.dumps({
                "status": "running", "started_at": time.time(), "imported": 0
            }))
        except Exception:
            pass

        items = _search_online_sync(keyword, limit=limit)
        if items:
            # 直接入库（DB 是唯一来源）
            imported, skipped_dead = _background_import(keyword, items, return_counts=True)
            # 标记完成
            try:
                get_redis().setex(status_key, 300, json.dumps({
                    "status": "done",
                    "started_at": time.time(),
                    "imported": imported,
                    "skipped_dead": skipped_dead,
                }))
            except Exception:
                pass
        else:
            try:
                get_redis().setex(status_key, 300, json.dumps({
                    "status": "done", "started_at": time.time(),
                    "imported": 0, "skipped_dead": 0,
                }))
            except Exception:
                pass
    except Exception as e:
        try:
            get_redis().setex(status_key, 300, json.dumps({
                "status": "error", "started_at": time.time(), "error": str(e)
            }))
        except Exception:
            pass
        print(f"[async-search] error for '{keyword}': {e}")


def _search_online_sync(keyword, limit=20, timeout=15):
    """同步在线搜索：并发请求所有 import_api_url，合并去重返回。
    用于在线搜索兜底。"""
    import threading as _th
    import requests as _req
    urls = _get_import_api_urls()
    all_items = []
    lock = _th.Lock()

    def _fetch(url):
        try:
            resp = _req.post(url, json={"kw": keyword, "limit": limit}, timeout=timeout)
            data = resp.json()
            if data.get("code") != 0:
                return
            items = _parse_online_items(keyword, data)
            if items:
                with lock:
                    all_items.extend(items)
        except Exception:
            pass

    threads = [_th.Thread(target=_fetch, args=(u,), daemon=True) for u in urls]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout)

    # 去重
    seen = set()
    result = []
    for it in all_items:
        u = it.get("url", "")
        if u and u not in seen:
            seen.add(u)
            result.append(it)
    return result


@bp.route("/api/resources")
def api_resources():
    page = request.args.get("page", 1, type=int)
    per_page = min(request.args.get("per_page", 20, type=int), 100)
    query = request.args.get("q", "").strip()
    filter_type = request.args.get("filter", "all")
    source_filter = request.args.get("source", "all")
    link_status_filter = request.args.get("link_status", "").strip()

    cache_key = _make_cache_key("resources", query, filter_type, source_filter, link_status_filter, page, per_page)
    try:
        cached = get_redis().get(cache_key)
        if cached:
            return jsonify(json.loads(cached))
    except Exception:
        pass

    offset = (page - 1) * per_page
    db = get_db()
    try:
        cur = db.cursor()
        conditions, params = [], []
        use_fulltext = False

        if query:
            # FULLTEXT 命中 title/note（ft_title_note 索引）
            # 不用 OR keyword LIKE —— OR 会让 MySQL 放弃 FULLTEXT 索引走全表扫描
            use_fulltext = True
            conditions.append("MATCH(title, note) AGAINST(%s IN BOOLEAN MODE)")
            params.append(f"+{query}*")

            # 记录搜索日志（异步线程，不阻塞主响应）
            try:
                import threading as _log_thread
                def _write_search_log(q, ip, uid):
                    try:
                        _ldb = get_db()
                        try:
                            _lc = _ldb.cursor()
                            _lc.execute(
                                "INSERT INTO search_logs (keyword, ip, user_id) VALUES (%s, %s, %s)",
                                (q, ip, uid)
                            )
                            _ldb.commit()
                        finally:
                            _ldb.close()
                    except Exception:
                        pass
                _log_thread.Thread(
                    target=_write_search_log,
                    args=(query, request.remote_addr, session.get("user_id")),
                    daemon=True,
                ).start()
            except Exception:
                pass

        if filter_type != "all":
            if filter_type in ["电影", "剧集", "动漫", "综艺"]:
                conditions.append("type = %s")
                params.append(filter_type)
            elif filter_type in ["4K", "1080P", "720P"]:
                conditions.append("quality = %s")
                params.append(filter_type)

        if source_filter != "all":
            conditions.append("source = %s")
            params.append(source_filter)

        # P0 只看活源：link_status=alive 时仅返回存活资源
        if link_status_filter == "alive":
            conditions.append("link_status = 'alive'")

        # 过滤失效链接：link_status='dead' 的不展示
        conditions.append("(link_status IS NULL OR link_status != 'dead')")

        # COUNT 不带过滤词（74 个 NOT LIKE 全表扫 2.7s），过滤词只在列表里用
        # total 会比实际显示略多（含被过滤资源），首页可接受
        count_where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        count_params = list(params)

        # 过滤词：排除含过滤词的资源（仅列表查询用）
        f_sql, f_params = _filter_words_condition(cur)
        if f_sql:
            conditions.append(f_sql)
            params.extend(f_params)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        # COUNT 单独长缓存（10 分钟）—— 首页不强求精确 total
        count_cache_key = _make_cache_key("rcount", query, filter_type, source_filter, link_status_filter)
        total = None
        try:
            cached_total = get_redis().get(count_cache_key)
            if cached_total:
                total = int(cached_total)
        except Exception:
            pass
        if total is None:
            cur.execute(f"SELECT COUNT(*) as total FROM resources {count_where}", count_params)
            total = cur.fetchone()["total"]
            try:
                # v20261217 优化: TTL 从 600s 提升到 1800s
                get_redis().setex(count_cache_key, 1800, str(total))
            except Exception:
                pass
        total_pages = max(1, (total + per_page - 1) // per_page)

        if query:
            like = f"%{query}%"
            cur.execute(
                f"""SELECT id, keyword, source, url, title, note, password,
                       quality, type, year, rating, datetime, created_at, link_status, last_checked
                FROM resources {where}
                ORDER BY
                  CASE
                    WHEN title LIKE %s THEN 0
                    WHEN IFNULL(note,'') LIKE %s THEN 1
                    WHEN keyword LIKE %s THEN 2
                    ELSE 3
                  END,
                  CASE WHEN link_status='suspect' THEN 1 ELSE 0 END,
                  created_at DESC
                LIMIT %s OFFSET %s""",
                params + [like, like, like, per_page, offset],
            )
        else:
            cur.execute(
                f"""SELECT id, keyword, source, url, title, note, password,
                       quality, type, year, rating, datetime, created_at, link_status, last_checked
                FROM resources {where}
                ORDER BY CASE WHEN link_status='suspect' THEN 1 ELSE 0 END, created_at DESC
                LIMIT %s OFFSET %s""",
                params + [per_page, offset],
            )
        # 访客（未登录）剥离网盘提取码；已登录用户不受影响。见审计 P0 REQUIRE_LOGIN=0
        items = _mask_secrets(cur.fetchall())

        payload = {
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "importing": False,
        }
        # v20260807_153309 (Step1 重构): 简化在线搜索触发逻辑
        # 1) 不在 api_resources 副作用里跑 _auto_import_trigger（避免每次搜索都查 import_queue）
        # 2) 仅当 DB 0 条 或 Redis 状态缺失时 才启动在线搜索
        # 3) _should_run_online_search 已经有冷却逻辑（10 分钟内不重复搜）
        if query and total == 0 and _should_run_online_search(query):
            import threading as _t
            _t.Thread(target=_async_online_search, args=(query, per_page), daemon=True).start()
            payload["importing"] = True
        # v20260818: 缓存 30s → 300s,写库时失效;COUNT 单独 10 分钟
        # v20261217 优化: TTL 提升到 1800s (30分钟),减少缓存过期频率
        try:
            get_redis().setex(cache_key, 1800, json.dumps(payload, ensure_ascii=False, default=_json_default))
        except Exception as e:
            current_app.logger.warning("resources 缓存写入失败: %s: %s", type(e).__name__, e)
        return jsonify(payload)
    finally:
        db.close()


@bp.route("/api/resources/aggregate")
def api_resources_aggregate():
    q = (request.args.get("q") or "").strip()
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    db = get_db()
    try:
        from services import dedup as dedup_svc
        cur = db.cursor()
        return jsonify(dedup_svc.list_aggregate(cur, q=q, page=page, per_page=per_page))
    except Exception as e:
        return jsonify({"items": [], "total": 0, "error": str(e)}), 500
    finally:
        db.close()
