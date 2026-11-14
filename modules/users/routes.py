"""模块 users 路由（自 app.py 抽离，二期模块化）。"""
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse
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

bp = Blueprint("users", __name__)


def _admin_peer_guard(target_uid, target_role):
    """普通管理员不能动管理员/超管；超管可管管理员，不能动其他超管。"""
    my_id = session.get("user_id")
    if target_uid == my_id:
        return "不能对自己执行该操作", 403
    if session.get("is_superadmin"):
        if _is_superadmin_role(target_role):
            return "不能操作其他超管", 403
        return None, None
    if _is_staff_role(target_role):
        return "不能操作其他管理员", 403
    return None, None


def _tg_bind_store(code, user_id):
    r = get_redis()
    if r is None:
        raise RuntimeError("Redis 不可用，无法生成绑定码")
    r.setex(TG_BIND_PREFIX + code, TG_BIND_TTL, str(user_id))


@bp.route("/api/user/telegram/bind-code", methods=["POST"])
def api_telegram_bind_code():
    """登录用户生成 Bot 深链绑定码"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "未登录"}), 401
    if not _telegram_bot_token() or not _telegram_bot_username():
        return jsonify({"error": "服务端未配置 Telegram Bot"}), 500

    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT telegram_id FROM users WHERE id=%s", (uid,))
        row = cur.fetchone()
        if row and row.get("telegram_id"):
            return jsonify({"error": "已绑定 Telegram，请先解绑", "telegram_id": row["telegram_id"]}), 400
    finally:
        db.close()

    ok, info = _ensure_telegram_webhook()
    if not ok:
        return jsonify({"error": f"Webhook 未就绪: {info}"}), 503

    code = secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12]
    try:
        _tg_bind_store(code, uid)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    bot = _telegram_bot_username()
    deep_link = f"https://t.me/{bot}?start=bind_{code}"
    return jsonify({
        "ok": True,
        "code": code,
        "deep_link": deep_link,
        "bot_username": bot,
        "expires_in": TG_BIND_TTL,
        "hint": f"打开 Bot 后发送 /start bind_{code}，或点击下方链接一键绑定",
    })


@bp.route("/api/user/telegram/unbind", methods=["POST"])
def api_telegram_unbind():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "未登录"}), 401
    _ensure_telegram_id_column()
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("UPDATE users SET telegram_id=NULL WHERE id=%s", (uid,))
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@bp.route("/api/user/me")
def api_user_me():
    """返回当前登录用户信息（角色以数据库为准，避免升超管后会话过期）。"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"logged_in": False, "in_group": False, "growth": _growth_info()})
    payload = {
        "logged_in": True,
        "user_id": uid,
        "username": session.get("username", ""),
        "is_admin": bool(session.get("is_admin")),
        "is_superadmin": bool(session.get("is_superadmin")),
        "role": session.get("role") or "user",
        "github_id": None,
        "telegram_id": None,
        "in_group": False,
        "growth": _growth_info(),
    }
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT username, role, github_id, telegram_id, status, points, checkin_streak, last_checkin_at, email, nickname FROM users WHERE id=%s",
            (uid,),
        )
        row = cur.fetchone()
        if row:
            if int(row.get("status") or 0) != 1:
                session.clear()
                return jsonify({"logged_in": False, "error": "账号已禁用"})
            role = _norm_role(row.get("role"))
            session["username"] = row.get("username") or session.get("username")
            session["role"] = role
            session["is_admin"] = _is_staff_role(role)
            session["is_superadmin"] = _is_superadmin_role(role)
            payload["username"] = session["username"]
            payload["nickname"] = row.get("nickname") or session["username"]
            payload["email"] = row.get("email") or ""
            payload["role"] = role
            payload["is_admin"] = session["is_admin"]
            payload["is_superadmin"] = session["is_superadmin"]
            payload["github_id"] = row.get("github_id")
            payload["telegram_id"] = row.get("telegram_id")
            payload["points"] = int(row.get("points") or 0)
            payload["checkin_streak"] = int(row.get("checkin_streak") or 0)
            last_dt = row.get("last_checkin_at")
            payload["last_checkin_at"] = str(last_dt) if last_dt else None
            
            # 判断今日是否已签到
            import datetime
            today_str = datetime.date.today().isoformat()
            payload["already_checked"] = bool(last_dt and str(last_dt).startswith(today_str))
            # 统计用户个人的收藏数、追剧单数、订阅数
            cur.execute("SELECT count(*) as c FROM favorites WHERE user_id=%s", (uid,))
            payload["favorites_count"] = cur.fetchone()["c"]
            cur.execute("SELECT count(*) as c FROM watchlist WHERE user_id=%s", (uid,))
            payload["watchlist_count"] = cur.fetchone()["c"]
            cur.execute("SELECT count(*) as c FROM subscriptions WHERE user_id=%s", (uid,))
            payload["subscriptions_count"] = cur.fetchone()["c"]
    except Exception:
        pass
    finally:
        db.close()
    ok, _ = _user_pass_internal_beta_gate(user_id=uid, telegram_id=payload.get("telegram_id"), role=payload.get("role"))
    payload["in_group"] = bool(ok)
    return jsonify(payload)


@bp.route("/api/users")
@admin_required
def api_users():
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    offset = (page - 1) * per_page

    db = get_db()
    try:
        cur = db.cursor(pymysql.cursors.DictCursor)
        # 会话角色与库同步（升超管后无需重登）
        my_id = session.get("user_id")
        if my_id:
            cur.execute("SELECT role, username FROM users WHERE id=%s", (my_id,))
            me_row = cur.fetchone()
            if me_row:
                role = _norm_role(me_row.get("role"))
                session["role"] = role
                session["is_admin"] = _is_staff_role(role)
                session["is_superadmin"] = _is_superadmin_role(role)
                if me_row.get("username"):
                    session["username"] = me_row["username"]

        me_super = bool(session.get("is_superadmin"))
        q = (request.args.get("q") or "").strip()
        role_f = (request.args.get("role") or "").strip()

        conds = []
        params_cnt = []
        if not me_super:
            conds.append("role NOT IN ('superadmin','super','root')")
        if q:
            conds.append("(username LIKE %s OR email LIKE %s OR telegram_id LIKE %s)")
            params_cnt.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
        if role_f:
            conds.append("role = %s")
            params_cnt.append(role_f)

        where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
        cur.execute(f"SELECT COUNT(*) as total FROM users {where_sql}", params_cnt)
        total = cur.fetchone()["total"]

        cur.execute(
            f"""SELECT id, username, email, role, status, points, checkin_streak, last_login, created_at, updated_at, github_id, telegram_id
            FROM users {where_sql} ORDER BY id DESC LIMIT %s OFFSET %s""",
            params_cnt + [per_page, offset],
        )
        items = cur.fetchall()

        for i in items:
            i["last_login"] = str(i["last_login"]) if i["last_login"] else ""
            i["created_at"] = str(i["created_at"]) if i["created_at"] else ""
            i["updated_at"] = str(i["updated_at"]) if i["updated_at"] else ""
            i["role"] = _norm_role(i.get("role"))

        # 用户看板全局统计指标
        cur.execute("""
            SELECT 
                COUNT(*) as total_users,
                SUM(CASE WHEN created_at >= CURDATE() THEN 1 ELSE 0 END) as today_new,
                SUM(CASE WHEN last_login >= CURDATE() THEN 1 ELSE 0 END) as today_active,
                SUM(CASE WHEN telegram_id IS NOT NULL AND telegram_id != '' THEN 1 ELSE 0 END) as tg_bound,
                SUM(CASE WHEN github_id IS NOT NULL AND github_id != '' THEN 1 ELSE 0 END) as gh_bound
            FROM users
        """)
        user_stats_raw = cur.fetchone() or {}
        user_stats = {
            "total_users": int(user_stats_raw.get("total_users") or 0),
            "today_new": int(user_stats_raw.get("today_new") or 0),
            "today_active": int(user_stats_raw.get("today_active") or 0),
            "tg_bound": int(user_stats_raw.get("tg_bound") or 0),
            "gh_bound": int(user_stats_raw.get("gh_bound") or 0),
        }

        return jsonify({
            "items": items,
            "total": total,
            "page": page,
            "stats": user_stats,
            "me": {
                "user_id": session.get("user_id"),
                "is_superadmin": me_super,
                "role": session.get("role") or ("superadmin" if me_super else "admin"),
            },
        })
    finally:
        db.close()


@bp.route("/api/users/<int:uid>", methods=["POST"])
@admin_required
def api_user_update(uid):
    """超管可改管理员含密码；普通管理员不能改管理员/超管。"""
    data = request.get_json()
    if not data:
        return jsonify({"error": "无数据"}), 400
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id, role FROM users WHERE id=%s", (uid,))
        target = cur.fetchone()
        if not target:
            return jsonify({"error": "用户不存在"}), 404
        my_id = session.get("user_id")
        me_super = bool(session.get("is_superadmin"))
        target_role = _norm_role(target.get("role"))

        if uid != my_id:
            err, code = _admin_peer_guard(uid, target_role)
            if err:
                return jsonify({"error": err}), code
        else:
            if "role" in data and _norm_role(data.get("role")) != target_role:
                return jsonify({"error": "不能改自己的角色"}), 403
            if "status" in data and int(data.get("status") or 0) != 1:
                return jsonify({"error": "不能禁用自己"}), 403

        new_role = _norm_role(data["role"]) if "role" in data else None
        if new_role == "superadmin" and not me_super:
            return jsonify({"error": "只有超管能设置超管角色"}), 403
        if target_role == "superadmin" and not me_super:
            return jsonify({"error": "不能修改超管"}), 403

        sets, vals = [], []
        if "username" in data:
            sets.append("username=%s"); vals.append(data["username"])
        if "email" in data:
            sets.append("email=%s"); vals.append(data["email"])
        if "password" in data and data["password"]:
            if not me_super and _is_staff_role(target_role) and uid != my_id:
                return jsonify({"error": "只有超管能改管理员密码"}), 403
            pw = str(data["password"])
            if len(pw) < 6:
                return jsonify({"error": "密码至少6位"}), 400
            sets.append("password=%s"); vals.append(hash_password(pw))
        if new_role:
            sets.append("role=%s"); vals.append(new_role)
        if "status" in data:
            sets.append("status=%s"); vals.append(data["status"])
        if "points" in data and data["points"] is not None:
            try:
                pts = int(data["points"])
                sets.append("points=%s"); vals.append(pts)
            except Exception:
                pass
        if "telegram_id" in data:
            if not me_super:
                return jsonify({"error": "只有超管能改 Telegram ID"}), 403
            tg = str(data.get("telegram_id") or "").strip()
            if tg and not tg.isdigit():
                return jsonify({"error": "Telegram ID 须为数字"}), 400
            sets.append("telegram_id=%s")
            vals.append(tg or None)
        if not sets:
            return jsonify({"error": "无有效字段"}), 400
        sets.append("updated_at=NOW()")
        vals.append(uid)
        cur.execute(f"UPDATE users SET {','.join(sets)} WHERE id=%s", vals)
        db.commit()
        return jsonify({"ok": True, "affected": cur.rowcount})
    except pymysql.err.IntegrityError as e:
        msg = str(e)
        if "telegram" in msg.lower():
            return jsonify({"error": "该 Telegram ID 已被其他账号绑定"}), 409
        return jsonify({"error": "用户名已存在"}), 409
    finally:
        db.close()


@bp.route("/api/users/<int:uid>", methods=["DELETE"])
@admin_required
def api_user_delete(uid):
    """超管可删管理员；不能删超管、不能删自己。普通管理员只能删普通用户。"""
    my_id = session.get("user_id")
    if uid == my_id:
        return jsonify({"error": "不能删除自己"}), 403
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT role FROM users WHERE id=%s", (uid,))
        u = cur.fetchone()
        if not u:
            return jsonify({"error": "用户不存在"}), 404
        err, code = _admin_peer_guard(uid, u.get("role"))
        if err:
            return jsonify({"error": err}), code
        cur.execute("DELETE FROM users WHERE id=%s", (uid,))
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@bp.route("/api/users", methods=["POST"])
@admin_required
def api_user_add():
    data = request.get_json() or {}
    username = data.get("username", "").strip()
    if not username:
        return jsonify({"error": "用户名不能为空"}), 400
    role = _norm_role(data.get("role", "user"))
    me_super = bool(session.get("is_superadmin"))
    if role == "superadmin" and not me_super:
        return jsonify({"error": "只有超管能创建超管"}), 403
    pw = (data.get("password") or "").strip()
    db = get_db()
    try:
        cur = db.cursor()
        if pw:
            if len(pw) < 6:
                return jsonify({"error": "密码至少6位"}), 400
            cur.execute(
                "INSERT INTO users (username, email, role, status, password) VALUES (%s, %s, %s, %s, %s)",
                (username, data.get("email", ""), role, 1, hash_password(pw)),
            )
        else:
            cur.execute(
                "INSERT INTO users (username, email, role, status) VALUES (%s, %s, %s, %s)",
                (username, data.get("email", ""), role, 1),
            )
        db.commit()
        return jsonify({"ok": True, "id": cur.lastrowid})
    except pymysql.err.IntegrityError:
        return jsonify({"error": f'用户名 "{username}" 已存在'}), 409
    finally:
        db.close()


@bp.route("/api/users/<int:uid>/github", methods=["POST"])
@admin_required
def api_user_bind_github(uid):
    """管理员绑定/解绑 GitHub：传 {"github_id": "..."} 或 {"github_id": null}"""
    data = request.get_json() or {}
    github_id = data.get("github_id")
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT role FROM users WHERE id=%s", (uid,))
        u = cur.fetchone()
        if not u:
            return jsonify({"error": "用户不存在"}), 404
        err, code = _admin_peer_guard(uid, u.get("role"))
        if err:
            return jsonify({"error": err}), code
        if github_id:
            cur.execute(
                "UPDATE users SET github_id=%s WHERE id=%s",
                (str(github_id), uid),
            )
        else:
            cur.execute(
                "UPDATE users SET github_id=NULL WHERE id=%s",
                (uid,),
            )
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@bp.route("/api/user/bind_github", methods=["POST"])
@csrf.exempt
def api_user_bind_github_self():
    """当前登录用户解绑 GitHub（绑定请走 /login/github?bind=1 OAuth）"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "未登录"}), 401
    data = request.get_json() or {}
    # 仅允许解绑；绑定必须走 GitHub OAuth，避免手填 ID
    if data.get("github_id") not in (None, "", False):
        return jsonify({"error": "请使用 GitHub 登录完成绑定", "oauth": "/login/github?bind=1&next=/profile"}), 400
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("UPDATE users SET github_id=NULL WHERE id=%s", (uid,))
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@bp.route("/api/user/profile", methods=["POST"])
@csrf.exempt
def api_user_update_profile():
    """更新个人资料（昵称、邮箱）"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "未登录"}), 401
    data = request.get_json() or {}
    nickname = str(data.get("nickname") or "").strip()[:50]
    email = str(data.get("email") or "").strip()[:100]
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("UPDATE users SET nickname=%s, email=%s, updated_at=NOW() WHERE id=%s", (nickname or None, email or None, uid))
        db.commit()
        return jsonify({"ok": True, "message": "个人资料已更新"})
    finally:
        db.close()


@bp.route("/api/user/change-password", methods=["POST"])
@csrf.exempt
def api_user_change_password():
    """用户自行修改密码"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "未登录"}), 401
    data = request.get_json() or {}
    old_pass = str(data.get("old_password") or "").strip()
    new_pass = str(data.get("new_password") or "").strip()
    if not old_pass or not new_pass:
        return jsonify({"error": "请输入旧密码和新密码"}), 400
    if len(new_pass) < 6:
        return jsonify({"error": "新密码至少需要 6 个字符"}), 400
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT password FROM users WHERE id=%s", (uid,))
        row = cur.fetchone()
        if not row or not row.get("password"):
            return jsonify({"error": "用户状态异常"}), 400
        if not verify_password(old_pass, row["password"]):
            return jsonify({"error": "原密码不正确"}), 400
        new_hash = hash_password(new_pass)
        cur.execute("UPDATE users SET password=%s, updated_at=NOW() WHERE id=%s", (new_hash, uid))
        db.commit()
        return jsonify({"ok": True, "message": "密码修改成功"})
    finally:
        db.close()


@bp.route("/api/user/bind-email", methods=["POST"])
@csrf.exempt
def api_user_bind_email():
    """个人中心：绑定 / 换绑邮箱（需验证码）"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"ok": False, "error": "请先登录"}), 401

    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()

    if not email or not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", email):
        return jsonify({"ok": False, "error": "请输入有效的电子邮箱地址"}), 400
    if not code or len(code) != 6:
        return jsonify({"ok": False, "error": "请输入6位有效数字验证码"}), 400

    r = get_redis()
    otp_key = f"res_web:email_otp:{email}:bind"
    cached_code = r.get(otp_key).decode("utf-8") if (r and r.get(otp_key)) else None

    if not cached_code or cached_code != code:
        return jsonify({"ok": False, "error": "验证码错误或已过期，请重新获取"}), 400

    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id FROM users WHERE email=%s AND id!=%s LIMIT 1", (email, uid))
        if cur.fetchone():
            return jsonify({"ok": False, "error": "该邮箱已被其他账号绑定"}), 400

        cur.execute("UPDATE users SET email=%s, updated_at=NOW() WHERE id=%s", (email, uid))
        db.commit()

        if r:
            r.delete(otp_key)

        return jsonify({"ok": True, "message": "邮箱绑定成功！", "email": email})
    finally:
        db.close()


@bp.route("/api/me")
def api_me():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"logged_in": False})
    # 从数据库读取最新角色（避免session过期问题）
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT username, role FROM users WHERE id=%s", (uid,))
        u = cur.fetchone()
    finally:
        db.close()
    if not u:
        return jsonify({"logged_in": False})
    role = _norm_role(u["role"])
    session["is_admin"] = _is_staff_role(role)
    session["is_superadmin"] = _is_superadmin_role(role)
    session["role"] = role
    session["username"] = u["username"]
    return jsonify({
        "logged_in": True,
        "user_id": uid,
        "username": u["username"],
        "role": role,
        "is_admin": _is_staff_role(role),
        "is_superadmin": _is_superadmin_role(role),
    })


@bp.route("/api/change_password", methods=["POST"])

def api_change_password():
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "未登录"}), 401
    data = request.get_json()
    old_pw = data.get("old_password", "")
    new_pw = data.get("new_password", "").strip()
    if not old_pw:
        return jsonify({"error": "请输入旧密码"}), 400
    if not new_pw or len(new_pw) < 6:
        return jsonify({"error": "密码至少6位"}), 400
    # 验证旧密码（兼容旧版 SHA256）
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT password FROM users WHERE id=%s", (uid,))
        user = cur.fetchone()
        if not user:
            return jsonify({"error": "用户不存在"}), 404
        if not verify_password(old_pw, user.get("password", "")):
            return jsonify({"error": "旧密码错误"}), 403
        new_hash = hash_password(new_pw)
        cur.execute("UPDATE users SET password=%s, updated_at=NOW() WHERE id=%s", (new_hash, uid))
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()
