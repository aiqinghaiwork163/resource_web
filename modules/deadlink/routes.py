"""模块 deadlink 路由（自 app.py 抽离，二期模块化）。"""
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
from flask_wtf.csrf import generate_csrf

from core.auth import _is_staff_role, _is_superadmin_role, _norm_role, admin_required, hash_password, login_required, verify_password
from core.cache import _invalidate_resource_cache, _json_default, _make_cache_key, get_redis, redis_cached
from core.db import _get_setting, _get_tmdb_api_key, db_session, get_db
from core.extensions import csrf
from core.geo import _is_foreign_ip
from core.importsvc import _get_import_api_urls, _mask_secrets
from core.growth import TG_BIND_PREFIX, TG_BIND_TTL, _ensure_telegram_id_column, _ensure_telegram_webhook, _growth_info, _telegram_bot_token, _telegram_bot_username, _telegram_webhook_secret, _user_pass_internal_beta_gate, group_required_for_favorites
from core.memcache import _cache, cached
from core.oplog import _log_op
from core.query import _filter_words_condition, _merge_source
from core.ratelimit import check_rate_limit
from core.visits import _get_visit_counts, _incr_visit_counts

bp = Blueprint("deadlink", __name__)


_bg_scan_state = {
    "running": False,
    "total": 0,
    "scanned": 0,
    "alive": 0,
    "dead": 0,
    "start_time": 0,
    "elapsed_s": 0,
    "last_error": "",
    "source_filter": "",
    "rescan_alive": False,
}

_bg_scan_stop_event = threading.Event()


def _check_single_link(url, source=""):
    """委托给 services.link_checker（各盘官方/半官方 API）。"""
    from services.link_checker import check_single_link

    return check_single_link(url, source)


def _bg_scan_worker_thread(source_filter="", batch_size=1000, rescan_alive=False, stale_days=3):
    """进程内兜底巡检（无独立 worker 容器时使用）。"""
    global _bg_scan_state
    _bg_scan_state["running"] = True
    _bg_scan_state["scanned"] = 0
    _bg_scan_state["alive"] = 0
    _bg_scan_state["dead"] = 0
    _bg_scan_state["start_time"] = time.time()
    _bg_scan_state["source_filter"] = source_filter
    _bg_scan_state["rescan_alive"] = rescan_alive
    _bg_scan_stop_event.clear()

    try:
        db = get_db()
        cur = db.cursor()
        exclude_sources = "('magnet', 'ed2k', 'plugin:thepiratebay', 'plugin:nyaa')"
        conds = [f"source NOT IN {exclude_sources} AND url NOT LIKE 'magnet:%' AND url NOT LIKE 'ed2k:%'"]
        params = []
        if source_filter:
            conds.append("source = %s")
            params.append(source_filter)
        if rescan_alive:
            conds.append(
                "(last_checked IS NULL OR link_status IS NULL OR link_status IN ('','unknown','timeout','error','suspect') "
                "OR (link_status='alive' AND (last_checked IS NULL OR last_checked < DATE_SUB(NOW(), INTERVAL %s DAY))))"
            )
            params.append(int(stale_days))
        else:
            conds.append("(last_checked IS NULL OR link_status IS NULL OR link_status = '' OR link_status = 'unknown')")

        where = " AND ".join(conds)
        cur.execute(f"SELECT COUNT(*) as c FROM resources WHERE {where}", params)
        total_links = cur.fetchone()["c"]
        _bg_scan_state["total"] = total_links
        db.close()

        workers = int(os.environ.get("DEADLINK_THREADS", "25"))
        while not _bg_scan_stop_event.is_set():
            db = get_db()
            cur = db.cursor()
            cur.execute(
                f"SELECT id, url, source FROM resources WHERE {where} ORDER BY id DESC LIMIT %s",
                params + [batch_size],
            )
            rows = cur.fetchall()
            db.close()

            if not rows:
                break

            def _check_row(row):
                if _bg_scan_stop_event.is_set():
                    return None
                rid = row["id"]
                url = row["url"]
                src = (row.get("source") or "").lower()
                status, code, msg = _check_single_link(url, src)
                return rid, status

            with ThreadPoolExecutor(max_workers=workers) as executor:
                results = list(executor.map(_check_row, rows))

            db = get_db()
            cur = db.cursor()
            for res in results:
                if not res:
                    continue
                rid, status = res
                cur.execute(
                    "UPDATE resources SET link_status=%s, last_checked=NOW() WHERE id=%s",
                    (status, rid),
                )
                _bg_scan_state["scanned"] += 1
                if status == "dead":
                    _bg_scan_state["dead"] += 1
                elif status == "alive":
                    _bg_scan_state["alive"] += 1

            db.commit()
            db.close()
            _bg_scan_state["elapsed_s"] = int(time.time() - _bg_scan_state["start_time"])
            _invalidate_resource_cache()
            time.sleep(0.5)

    except Exception as e:
        _bg_scan_state["last_error"] = str(e)
    finally:
        _bg_scan_state["running"] = False
        _bg_scan_state["elapsed_s"] = int(time.time() - _bg_scan_state["start_time"])


def _cluster_workers_online() -> int:
    try:
        from services.celery_app import app as celery_app

        insp = celery_app.control.inspect(timeout=1.0)
        pings = insp.ping() if insp else None
        if pings:
            return len(pings)
    except Exception:
        pass
    try:
        from services.deadlink_queue import get_state

        return int(get_state().get("workers") or 0)
    except Exception:
        return 0


@bp.route("/api/resource/<int:rid>/report_dead", methods=["POST"])
@csrf.exempt
def api_report_dead(rid):
    client_ip = request.remote_addr or "unknown"
    r = get_redis()
    limit_key = f"res_web:report_limit:{client_ip}:{rid}"
    try:
        if r and r.get(limit_key):
            return jsonify({"ok": False, "error": "您已反馈过该链接，请勿频繁提交"}), 429
    except Exception:
        pass

    cnt = 1
    try:
        if r:
            r.setex(limit_key, 1800, "1")
            cnt = r.incr(f"res_web:report_cnt:{rid}")
    except Exception:
        pass

    if cnt >= 2:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute(
                "UPDATE resources SET link_status='suspect' WHERE id=%s AND (link_status IS NULL OR link_status != 'dead')",
                (rid,)
            )
            db.commit()
        except Exception:
            pass
        finally:
            db.close()

    return jsonify({"ok": True, "message": "感谢反馈！已记录并加入优先复检队列", "reports": cnt})


@bp.route("/api/admin/deadlinks/scan", methods=["POST"])
@admin_required
def api_admin_deadlinks_scan():
    """扫描失效链接（网盘链接，排除磁力/电驴）- 使用各网盘API精准检测"""
    data = request.get_json() or {}
    source_filter = data.get("source", "")
    limit = min(int(data.get("limit", 50)), 1000)
    page = int(data.get("page", 1))
    skip_checked = data.get("skip_checked", True)  # 默认跳过已检测
    only_unchecked = data.get("only_unchecked", False)  # 只检测未检测的
    rescan_alive = data.get("rescan_alive", False)  # 重新扫描之前正常的

    db = get_db()
    try:
        cur = db.cursor()
        exclude_sources = "('magnet', 'ed2k', 'other')"
        conditions = [f"source NOT IN {exclude_sources} AND url NOT LIKE 'magnet:%' AND url NOT LIKE 'ed2k:%'"]
        params = []

        if source_filter:
            conditions.append("source = %s")
            params.append(source_filter)

        if only_unchecked:
            conditions.append("last_checked IS NULL")
        elif rescan_alive:
            conditions.append("link_status = 'alive' AND last_checked < DATE_SUB(NOW(), INTERVAL 7 DAY)")
        elif skip_checked:
            conditions.append("(last_checked IS NULL OR last_checked < DATE_SUB(NOW(), INTERVAL 7 DAY))")

        where = " AND ".join(conditions)
        offset = (page - 1) * limit

        cur.execute(
            f"SELECT id, title, source, url, password FROM resources "
            f"WHERE {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
            params + [limit, offset]
        )
        items = cur.fetchall()

        cur.execute(f"SELECT COUNT(*) as c FROM resources WHERE {where}", params)
        total = cur.fetchone()["c"]

        results = []
        dead_count = 0
        alive_count = 0
        unknown_count = 0

        # 并发检测：50 个链接串行最坏 500s（每个 10s 超时），gunicorn 30s 就杀请求
        # 用线程池并发，max_workers=20，50 个链接 ~10s 完成
        from concurrent.futures import ThreadPoolExecutor

        def _check_one(item):
            url = item.get("url", "")
            source = (item.get("source") or "").lower()
            if not url:
                return item, "invalid", 0, "空链接"
            elif url.startswith("magnet:") or url.startswith("ed2k:"):
                return item, "skip", 0, ""
            else:
                status, code, msg = _check_single_link(url, source)
                return item, status, code, msg

        checked = []
        with ThreadPoolExecutor(max_workers=20) as pool:
            for item, status, code, msg in pool.map(_check_one, items):
                checked.append((item, status, code, msg))
                if status == "dead":
                    dead_count += 1
                elif status == "alive":
                    alive_count += 1
                elif status not in ("skip",):
                    unknown_count += 1

        for item, status, code, msg in checked:
            url = item.get("url", "")
            results.append({
                "id": item["id"],
                "title": (item.get("title") or "")[:80],
                "source": item.get("source", ""),
                "url": url[:100],
                "password": item.get("password", ""),
                "status": status,
                "status_code": code,
                "msg": msg,
            })

            # 标记已检测
            if status not in ("skip", "invalid"):
                try:
                    cur.execute(
                        "UPDATE resources SET last_checked=NOW(), link_status=%s WHERE id=%s",
                        (status, item["id"])
                    )
                except Exception:
                    pass

        db.commit()  # 提交所有标记更新

        return jsonify({
            "results": results,
            "total": total,
            "page": page,
            "limit": limit,
            "dead_count": dead_count,
            "alive_count": alive_count,
            "unknown_count": unknown_count,
            "scanned": len(items),
        })
    finally:
        db.close()


@bp.route("/api/admin/deadlinks/list")
@admin_required
def api_admin_deadlinks_list():
    """获取所有被标记为失效(dead)或可疑(suspect)的死链明细列表"""
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(max(1, request.args.get("per_page", 20, type=int)), 100)
    source = (request.args.get("source") or "").strip()
    status_filter = (request.args.get("status") or "dead").strip()
    offset = (page - 1) * per_page

    db = get_db()
    try:
        cur = db.cursor(pymysql.cursors.DictCursor)
        conds = []
        params = []
        
        if status_filter == "suspect":
            conds.append("link_status = 'suspect'")
        elif status_filter == "all_dead":
            conds.append("link_status IN ('dead', 'suspect')")
        else:
            conds.append("link_status = 'dead'")

        if source:
            conds.append("source = %s")
            params.append(source)

        where_sql = "WHERE " + " AND ".join(conds) if conds else ""
        cur.execute(f"SELECT COUNT(*) as total FROM resources {where_sql}", params)
        total = cur.fetchone()["total"]

        cur.execute(
            f"""
            SELECT id, title, source, url, quality, type, link_status, last_checked, created_at
            FROM resources {where_sql}
            ORDER BY last_checked DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            params + [per_page, offset],
        )
        items = cur.fetchall() or []
        for i in items:
            i["last_checked"] = str(i["last_checked"]) if i.get("last_checked") else ""
            i["created_at"] = str(i["created_at"]) if i.get("created_at") else ""

        return jsonify({
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": (total + per_page - 1) // per_page,
        })
    finally:
        db.close()


@bp.route("/api/admin/deadlinks/delete", methods=["POST"])
@admin_required
def api_admin_deadlinks_delete():
    """批量删除失效链接

    支持两种模式：
    - {"ids": [1,2,3]}        按指定 id 删除（兼容旧调用）
    - {"all": true, "source": "可选"}  按 link_status='dead' 全删（可叠加来源过滤）
    """
    data = request.get_json() or {}
    ids = data.get("ids", [])
    delete_all = data.get("all", False)
    source = (data.get("source") or "").strip()

    if not ids and not delete_all:
        return jsonify({"error": "请选择要删除的链接"}), 400

    db = get_db()
    try:
        cur = db.cursor()
        if delete_all:
            # 先统计要删多少条，用于二次确认/日志
            if source:
                cur.execute("SELECT COUNT(*) c FROM resources WHERE link_status='dead' AND source=%s", (source,))
            else:
                cur.execute("SELECT COUNT(*) c FROM resources WHERE link_status='dead'")
            count = cur.fetchone()["c"]
            if count == 0:
                return jsonify({"ok": True, "deleted": 0, "total": 0})
            if source:
                cur.execute("DELETE FROM resources WHERE link_status='dead' AND source=%s", (source,))
            else:
                cur.execute("DELETE FROM resources WHERE link_status='dead'")
            deleted = cur.rowcount
            db.commit()
            _invalidate_resource_cache()
            try:
                cur.execute(
                    "INSERT INTO operation_logs (action, detail) VALUES (%s, %s)",
                    ("deadlink_delete", f"批量删除死链 {deleted} 条" + (f"（来源:{source}）" if source else ""))
                )
                db.commit()
            except Exception:
                pass
            return jsonify({"ok": True, "deleted": deleted, "total": count})

        # 按 ids 删除
        placeholders = ",".join(["%s"] * len(ids))
        cur.execute(f"DELETE FROM resources WHERE id IN ({placeholders})", ids)
        deleted = cur.rowcount
        db.commit()
        _invalidate_resource_cache()
        try:
            cur.execute(
                "INSERT INTO operation_logs (action, detail) VALUES (%s, %s)",
                ("deadlink_delete", f"删除死链 {deleted} 条（指定 id）")
            )
            db.commit()
        except Exception:
            pass
        return jsonify({"ok": True, "deleted": deleted})
    finally:
        db.close()


@bp.route("/api/admin/deadlinks/sources")
@admin_required
def api_admin_deadlinks_sources():
    """获取可检测的网盘来源列表"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT source, COUNT(*) as c FROM resources "
            "WHERE source NOT IN ('magnet', 'ed2k', 'other') "
            "GROUP BY source ORDER BY c DESC"
        )
        items = cur.fetchall()
        return jsonify({"items": items})
    finally:
        db.close()


@bp.route("/api/admin/deadlinks/unchecked_count")
@admin_required
def api_admin_deadlinks_unchecked_count():
    """获取未检测链接数量"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT source, COUNT(*) as c FROM resources "
            "WHERE source NOT IN ('magnet', 'ed2k', 'other') AND last_checked IS NULL "
            "GROUP BY source ORDER BY c DESC"
        )
        items = cur.fetchall()
        total = sum(i["c"] for i in items)
        return jsonify({"items": items, "total": total})
    finally:
        db.close()


@bp.route("/api/admin/deadlinks/auto_scan", methods=["POST"])
@admin_required
def api_admin_deadlinks_auto_scan():
    """一键自动检测：批量扫描+标记+删除失效链接"""
    import threading

    data = request.get_json() or {}
    batch_size = min(int(data.get("batch_size", 100)), 500)
    max_batches = min(int(data.get("max_batches", 10)), 500)  # 最多500轮
    auto_delete = data.get("auto_delete", False)  # 自动删除失效链接

    def _auto_scan_worker(batch_size, max_batches, auto_delete):
        total_scanned = 0
        total_dead = 0
        total_alive = 0

        for batch_num in range(max_batches):
            try:
                db = get_db()
                cur = db.cursor()
                # 取未检测的链接
                cur.execute(
                    "SELECT id, title, source, url, password FROM resources "
                    "WHERE source NOT IN ('magnet', 'ed2k', 'other') AND last_checked IS NULL "
                    "ORDER BY id LIMIT %s", (batch_size,)
                )
                items = cur.fetchall()
                db.close()

                if not items:
                    break  # 全部检测完毕

                # 逐条检测
                dead_ids = []
                for item in items:
                    url = item.get("url", "")
                    source = (item.get("source") or "").lower()
                    status, code, msg = _check_single_link(url, source)

                    # 标记
                    try:
                        db = get_db()
                        cur = db.cursor()
                        cur.execute(
                            "UPDATE resources SET last_checked=NOW(), link_status=%s WHERE id=%s",
                            (status, item["id"])
                        )
                        db.commit()
                        db.close()
                    except:
                        pass

                    if status == "dead":
                        total_dead += 1
                        dead_ids.append(item["id"])
                    elif status == "alive":
                        total_alive += 1
                    total_scanned += 1

                # 自动删除失效链接
                if auto_delete and dead_ids:
                    try:
                        db = get_db()
                        cur = db.cursor()
                        placeholders = ",".join(["%s"] * len(dead_ids))
                        cur.execute(f"DELETE FROM resources WHERE id IN ({placeholders})", dead_ids)
                        db.commit()
                        db.close()
                        _invalidate_resource_cache()
                    except:
                        pass

                # 记录日志
                try:
                    db = get_db()
                    cur = db.cursor()
                    cur.execute(
                        "INSERT INTO operation_logs (action, detail) VALUES (%s, %s)",
                        ("auto_scan", f"批次{batch_num+1}: 扫描{len(items)}条, 存活{len(items)-len(dead_ids)}, 失效{len(dead_ids)}")
                    )
                    db.commit()
                    db.close()
                except:
                    pass

            except Exception as e:
                pass

        # 最终日志
        try:
            db = get_db()
            cur = db.cursor()
            cur.execute(
                "INSERT INTO operation_logs (action, detail) VALUES (%s, %s)",
                ("auto_scan_done", f"完成: 共扫描{total_scanned}条, 存活{total_alive}, 失效{total_dead}" + (f", 已删除{total_dead}" if auto_delete else ""))
            )
            db.commit()
            db.close()
        except:
            pass

    # 启动后台线程
    t = threading.Thread(target=_auto_scan_worker, args=(batch_size, max_batches, auto_delete), daemon=True)
    t.start()

    return jsonify({
        "ok": True,
        "message": f"自动检测已启动：每批{batch_size}条, 最多{max_batches}批",
        "auto_delete": auto_delete
    })


@bp.route("/api/admin/deadlinks/auto_clean/preview")
@admin_required
def api_admin_auto_clean_preview():
    days = request.args.get("days", 7, type=int)
    db = get_db()
    try:
        from services import auto_clean as ac
        cur = db.cursor()
        preview = ac.preview_auto_clean(cur, days=days)
        stats = ac.scan_invalid_stats(cur)
        preview["stats"] = stats
        return jsonify(preview)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@bp.route("/api/admin/deadlinks/auto_clean", methods=["POST"])
@admin_required
@csrf.exempt
def api_admin_auto_clean_run():
    data = request.get_json(silent=True) or {}
    days = int(data.get("days") or 7)
    limit = int(data.get("limit") or 5000)
    db = get_db()
    try:
        from services import auto_clean as ac
        cur = db.cursor()
        result = ac.run_auto_clean(cur, days=days, limit=limit)
        db.commit()
        if result.get("deleted"):
            _invalidate_resource_cache()
        try:
            cur.execute(
                "INSERT INTO operation_logs (action, detail) VALUES (%s, %s)",
                ("auto_clean", f"days={days} deleted={result.get('deleted')}"),
            )
            db.commit()
        except Exception:
            pass
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        db.close()


@bp.route("/api/admin/deadlinks/bg_start", methods=["POST"])
@admin_required
def api_admin_deadlinks_bg_start():
    data = request.get_json() or {}
    source_filter = (data.get("source") or "").strip()
    rescan_alive = bool(data.get("rescan_alive", True))
    stale_days = int(data.get("stale_days") or 3)
    force_local = bool(data.get("force_local", False))

    if not force_local:
        try:
            from services.deadlink_worker import start_job
            from services.deadlink_queue import get_state
            st = get_state()
            if st.get("running") and (
                st.get("jobs", 0) > 0
                or st.get("results", 0) > 0
                or st.get("pending", 0) > 0
                or st.get("extracting")
            ):
                return jsonify({"ok": False, "msg": "集群流水线任务已在运行中", "state": st, "mode": "cluster"})
            st = start_job(source_filter=source_filter, rescan_alive=rescan_alive, stale_days=stale_days)
            online = _cluster_workers_online()
            tip = (
                (st.get("msg") or "已投递 Celery 死链任务（Python 消息队列）")
                + f"；worker 登记={online}。"
                + (
                    "请确认 deadlink-celery-extract/check/write 已启动。"
                    if online <= 0
                    else "Celery：extract→check→write。"
                )
            )
            return jsonify({"ok": True, "msg": tip, "state": st, "mode": "celery", "workers_online": online})
        except Exception as e:
            current_app.logger.warning("cluster deadlink start failed, fallback local: %s", e)

    if _bg_scan_state["running"]:
        return jsonify({"ok": False, "msg": "本地巡检任务已在运行中", "state": _bg_scan_state, "mode": "local"})
    t = threading.Thread(
        target=_bg_scan_worker_thread,
        args=(source_filter, 1000, rescan_alive, stale_days),
        daemon=True,
    )
    t.start()
    return jsonify({"ok": True, "msg": "本地线程池巡检已启动（无集群 worker 时的兜底）", "state": _bg_scan_state, "mode": "local"})


@bp.route("/api/admin/deadlinks/bg_stop", methods=["POST"])
@admin_required
def api_admin_deadlinks_bg_stop():
    _bg_scan_stop_event.set()
    _bg_scan_state["running"] = False
    try:
        from services.deadlink_tasks import stop_job
        st = stop_job()
        return jsonify({"ok": True, "msg": "已停止 Celery 死链任务并清空队列", "state": st})
    except Exception:
        try:
            from services.deadlink_queue import request_stop, set_running, get_state
            request_stop()
            set_running(False)
            return jsonify({"ok": True, "msg": "已发送停止信号", "state": get_state()})
        except Exception:
            return jsonify({"ok": True, "msg": "已发送停止巡检信号", "state": _bg_scan_state})


@bp.route("/api/admin/deadlinks/bg_status")
@admin_required
def api_admin_deadlinks_bg_status():
    try:
        from services.deadlink_queue import get_state
        st = get_state()
        if (
            st.get("running")
            or st.get("jobs", 0)
            or st.get("results", 0)
            or st.get("queue_len", 0)
            or st.get("celery_check", 0)
            or st.get("celery_write", 0)
            or st.get("workers", 0)
        ):
            return jsonify({"ok": True, "state": st, "mode": "celery"})
    except Exception:
        pass
    if _bg_scan_state["running"]:
        _bg_scan_state["elapsed_s"] = int(time.time() - _bg_scan_state["start_time"])
    return jsonify({"ok": True, "state": _bg_scan_state, "mode": "local"})
