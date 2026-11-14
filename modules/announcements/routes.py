"""公告模块路由（自 app.py 抽离，二期模块化首个蓝图插件）。"""
from flask import Blueprint, current_app, jsonify, request

from core.auth import admin_required
from core.db import get_db
from core.geo import _is_foreign_ip

bp = Blueprint("announcements", __name__)


def _ensure_announcements_table():
    """公告表：历史上漏建 CREATE TABLE，导致首页 /api/announcements 必现 500。

    列名以 app.py 内实际 SELECT/INSERT/UPDATE 用到的为准：
      id, title, content, type, active, start_time, end_time, created_at, updated_at
    幂等（IF NOT EXISTS）；失败只告警不抛，不影响请求。
    """
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS announcements (
              id BIGINT NOT NULL AUTO_INCREMENT,
              title VARCHAR(255) NOT NULL DEFAULT '',
              content MEDIUMTEXT NULL,
              type VARCHAR(32) NOT NULL DEFAULT 'text',
              active TINYINT(1) NOT NULL DEFAULT 1,
              start_time DATETIME NULL DEFAULT NULL,
              end_time DATETIME NULL DEFAULT NULL,
              created_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
              updated_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
              PRIMARY KEY (id),
              KEY idx_active_window (active, start_time, end_time)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        db.commit()
    except Exception as e:
        current_app.logger.warning("ensure announcements table: %s", e)
    finally:
        db.close()


@bp.route("/api/announcements")
def api_announcements():
    """获取当前生效的公告（公开），国内访问自动过滤敏感 TG 提示文案"""
    # 历史遗漏：announcements 表从未建过，导致首页每次加载必现 500（见审计）。
    _ensure_announcements_table()
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    is_foreign = _is_foreign_ip(client_ip)

    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT id, title, content, type FROM announcements WHERE active=1 AND (start_time IS NULL OR start_time <= NOW()) AND (end_time IS NULL OR end_time >= NOW()) ORDER BY id DESC LIMIT 1"
        )
        row = cur.fetchone()
        if not row:
            return jsonify({})

        content = str(row["content"] or "")
        # 国内访问时，自动净化过滤 TG / Bot 敏感提示
        if not is_foreign:
            content = content.replace("先进本群，私聊 @vaultdrive_bot 发片名即可搜，或", "")
            content = content.replace("私聊 @vaultdrive_bot 发片名即可搜，或", "")
            content = content.replace("先进本群，私聊 @vaultdrive_bot 发片名即可搜，", "")
            content = content.replace("私聊 @vaultdrive_bot 发片名即可搜", "")
            content = content.replace("先进本群，", "")
            content = content.strip()

        return jsonify({
            "id": row["id"],
            "title": row["title"],
            "content": content,
            "type": row["type"],
        })
    finally:
        db.close()


@bp.route("/api/admin/announcements")
@admin_required
def api_admin_announcements():
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id, title, content, type, active, start_time, end_time, created_at, updated_at FROM announcements ORDER BY id DESC")
        items = cur.fetchall()
        for i in items:
            i["start_time"] = str(i["start_time"]) if i.get("start_time") else ""
            i["end_time"] = str(i["end_time"]) if i.get("end_time") else ""
            i["created_at"] = str(i["created_at"]) if i.get("created_at") else ""
            i["updated_at"] = str(i["updated_at"]) if i.get("updated_at") else ""
        return jsonify({"items": items})
    finally:
        db.close()


@bp.route("/api/admin/announcements", methods=["POST"])
@admin_required
def api_admin_announcements_create():
    data = request.get_json() or {}
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "INSERT INTO announcements (title, content, type, active, start_time, end_time) VALUES (%s,%s,%s,%s,%s,%s)",
            (
                data.get("title", ""),
                data.get("content", ""),
                data.get("type", "banner"),
                1 if data.get("active", True) else 0,
                data.get("start_time") or None,
                data.get("end_time") or None,
            ),
        )
        db.commit()
        return jsonify({"ok": True, "id": cur.lastrowid})
    finally:
        db.close()


@bp.route("/api/admin/announcements/<int:aid>", methods=["POST"])
@admin_required
def api_admin_announcements_update(aid):
    data = request.get_json() or {}
    db = get_db()
    try:
        cur = db.cursor()
        sets, vals = [], []
        for k in ("title", "content", "type", "start_time", "end_time"):
            if k in data:
                sets.append(f"{k}=%s")
                vals.append(data[k])
        if "active" in data:
            sets.append("active=%s")
            vals.append(1 if data["active"] else 0)
        if not sets:
            return jsonify({"error": "无有效字段"}), 400
        vals.append(aid)
        cur.execute(f"UPDATE announcements SET {','.join(sets)} WHERE id=%s", vals)
        db.commit()
        return jsonify({"ok": True, "affected": cur.rowcount})
    finally:
        db.close()


@bp.route("/api/admin/announcements/<int:aid>", methods=["DELETE"])
@admin_required
def api_admin_announcements_delete(aid):
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM announcements WHERE id=%s", (aid,))
        db.commit()
        return jsonify({"ok": True, "affected": cur.rowcount})
    finally:
        db.close()
