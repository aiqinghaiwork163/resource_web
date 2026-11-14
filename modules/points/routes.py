"""模块 points 路由（自 app.py 抽离，二期模块化）。"""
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
from core.oplog import _log_op
from core.query import _filter_words_condition, _merge_source
from core.visits import _get_visit_counts, _incr_visit_counts

bp = Blueprint("points", __name__)


def add_user_points(cur, user_id: int, action: str, amount: int, remark: str = "") -> int:
    """原子化变动用户积分并记入流水日志，返回变动后积分"""
    cur.execute("SELECT points FROM users WHERE id=%s FOR UPDATE", (user_id,))
    row = cur.fetchone()
    if not row:
        return 0
    curr = int(row.get("points") or 0)
    new_bal = max(0, curr + amount)
    cur.execute("UPDATE users SET points=%s, updated_at=NOW() WHERE id=%s", (new_bal, user_id))
    cur.execute(
        "INSERT INTO point_logs (user_id, action, change_amount, balance_after, remark, created_at) "
        "VALUES (%s, %s, %s, %s, %s, NOW())",
        (user_id, action, amount, new_bal, remark),
    )
    return new_bal


@bp.route("/api/admin/points/adjust", methods=["POST"])
@csrf.exempt
@admin_required
def api_admin_points_adjust():
    """管理员手动给指定用户增减积分"""
    data = request.get_json() or {}
    user_id = data.get("user_id")
    amount = int(data.get("amount") or 0)
    remark = str(data.get("remark") or "管理员调整").strip()

    if not user_id or amount == 0:
        return jsonify({"ok": False, "error": "参数无效：需要 user_id 和非 0 的 amount"}), 400

    db = get_db()
    try:
        cur = db.cursor()
        new_bal = add_user_points(cur, int(user_id), "admin_adjust", amount, remark)
        db.commit()
        _log_op(session.get("user_id"), session.get("username"), "points_adjust", f"调整用户 uid={user_id} 积分 {amount:+d}，结余={new_bal}")
        return jsonify({"ok": True, "user_id": user_id, "amount": amount, "balance_after": new_bal})
    finally:
        db.close()


@bp.route("/api/admin/points/logs")
@admin_required
def api_admin_points_logs():
    """管理员查看全站积分变动流水记录"""
    page = request.args.get("page", 1, type=int)
    per_page = min(request.args.get("per_page", 20, type=int), 100)
    user_id = request.args.get("user_id", type=int)
    action = request.args.get("action", "").strip()

    db = get_db()
    try:
        cur = db.cursor()
        conditions = []
        params = []
        if user_id:
            conditions.append("p.user_id = %s")
            params.append(user_id)
        if action:
            conditions.append("p.action = %s")
            params.append(action)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        cur.execute(f"SELECT COUNT(*) as c FROM point_logs p {where}", params)
        total = cur.fetchone()["c"]

        offset = (page - 1) * per_page
        cur.execute(
            f"""
            SELECT p.id, p.user_id, u.username, u.nickname, p.action, p.change_amount, p.balance_after, p.remark, p.created_at
            FROM point_logs p
            LEFT JOIN users u ON p.user_id = u.id
            {where}
            ORDER BY p.id DESC LIMIT %s OFFSET %s
            """,
            params + [per_page, offset],
        )
        items = cur.fetchall()
        for it in items:
            it["created_at"] = str(it["created_at"]) if it.get("created_at") else ""
        return jsonify({
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": max(1, (total + per_page - 1) // per_page),
        })
    finally:
        db.close()


@bp.route("/api/user/checkin/status")
def api_user_checkin_status():
    """获取当前用户的签到状态与连续签到统计"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"logged_in": False, "already_checked": False, "points": 0, "streak": 0})
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT points, checkin_streak, last_checkin_at FROM users WHERE id=%s", (uid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"logged_in": False, "already_checked": False, "points": 0, "streak": 0})
        import datetime
        today = datetime.date.today()
        last_checkin = row.get("last_checkin_at")
        already_checked = (last_checkin == today)
        streak = int(row.get("checkin_streak") or 0)
        # 计算今日若签到可得积分
        next_reward = min(10 + streak * 5, 50) if already_checked else min(10 + (streak if last_checkin == today - datetime.timedelta(days=1) else 0) * 5, 50)
        return jsonify({
            "logged_in": True,
            "already_checked": already_checked,
            "points": int(row.get("points") or 0),
            "streak": streak,
            "next_reward": next_reward,
            "last_checkin_at": str(last_checkin) if last_checkin else None,
        })
    finally:
        db.close()


@bp.route("/api/user/points/logs")
def api_user_point_logs():
    """获取用户个人积分变动明细列表"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"items": [], "total": 0})
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT id, action, change_amount, balance_after, remark, created_at "
            "FROM point_logs WHERE user_id=%s ORDER BY id DESC LIMIT 50",
            (uid,),
        )
        logs = cur.fetchall()
        for l in logs:
            l["created_at"] = str(l["created_at"]) if l.get("created_at") else ""
        return jsonify({"items": logs, "total": len(logs)})
    finally:
        db.close()


@bp.route("/api/user/checkin", methods=["POST"])
@csrf.exempt
def api_user_checkin():
    """每日签到领积分（防重入、阶梯奖励、流水记录）"""
    uid = session.get("user_id")
    if not uid:
        return jsonify({"error": "未登录"}), 401
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT points, checkin_streak, last_checkin_at FROM users WHERE id=%s FOR UPDATE", (uid,))
        row = cur.fetchone()
        if not row:
            return jsonify({"error": "用户不存在"}), 404
        import datetime
        today = datetime.date.today()
        last_checkin = row.get("last_checkin_at")
        if last_checkin == today:
            return jsonify({
                "error": "今天已经签过到啦，明天再来吧！",
                "points": row.get("points", 0),
                "streak": row.get("checkin_streak", 0),
                "already_checked": True,
            }), 400
        streak = int(row.get("checkin_streak") or 0)
        yesterday = today - datetime.timedelta(days=1)
        if last_checkin == yesterday:
            streak += 1
        else:
            streak = 1
        # 基础 10 积分 + 连续签到递增（每多1天+5分，上限 50 分）
        reward = min(10 + (streak - 1) * 5, 50)
        curr = int(row.get("points") or 0)
        new_bal = curr + reward
        cur.execute(
            "UPDATE users SET points=%s, checkin_streak=%s, last_checkin_at=%s, updated_at=NOW() WHERE id=%s",
            (new_bal, streak, today, uid),
        )
        cur.execute(
            "INSERT INTO point_logs (user_id, action, change_amount, balance_after, remark, created_at) "
            "VALUES (%s, 'checkin', %s, %s, %s, NOW())",
            (uid, reward, new_bal, f"每日签到 (连续第 {streak} 天)"),
        )
        db.commit()
        return jsonify({
            "ok": True,
            "message": f"签到成功！获得 +{reward} 积分，已连续签到 {streak} 天！",
            "reward": reward,
            "points": new_bal,
            "streak": streak,
            "already_checked": True,
        })
    finally:
        db.close()
