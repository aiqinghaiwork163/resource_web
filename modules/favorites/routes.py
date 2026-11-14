"""收藏 + TMDB 片单模块路由（自 app.py 抽离，二期模块化）。

门禁 group_required_for_favorites 在 core.growth（与主页/登录共用增长文案）。
"""
from flask import Blueprint, current_app, jsonify, request, session

from core.db import get_db
from core.extensions import csrf
from core.growth import group_required_for_favorites

bp = Blueprint("favorites", __name__)


def _ensure_watchlist_table():
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS watchlist (
              id BIGINT NOT NULL AUTO_INCREMENT,
              user_id INT NOT NULL,
              tmdb_id BIGINT NOT NULL,
              media_type VARCHAR(16) NOT NULL DEFAULT 'movie',
              title VARCHAR(255) NOT NULL DEFAULT '',
              poster TEXT NULL,
              year VARCHAR(8) NULL,
              rating VARCHAR(16) NULL,
              overview TEXT NULL,
              created_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY (id),
              UNIQUE KEY uk_user_tmdb (user_id, tmdb_id, media_type),
              KEY idx_watchlist_user (user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        db.commit()
    except Exception as e:
        current_app.logger.warning("ensure watchlist table: %s", e)
    finally:
        db.close()


@bp.route("/api/favorites")
@group_required_for_favorites
def api_favorites():
    uid = session.get("user_id")
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT f.id, f.resource_id, f.created_at, r.title, r.source, r.url, r.password, r.type, r.quality FROM favorites f LEFT JOIN resources r ON f.resource_id = r.id WHERE f.user_id = %s ORDER BY f.created_at DESC", (uid,))
        items = cur.fetchall()
        for i in items: i["created_at"] = str(i["created_at"]) if i["created_at"] else ""
        return jsonify({"items": items, "total": len(items)})
    finally: db.close()


@bp.route("/api/favorites", methods=["POST"])
@csrf.exempt
@group_required_for_favorites
def api_fav_add():
    uid = session.get("user_id")
    data = request.get_json()
    rid = data.get("resource_id")
    if not rid: return jsonify({"error": "缺少resource_id"}), 400
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("INSERT IGNORE INTO favorites (user_id, resource_id) VALUES (%s, %s)", (uid, rid))
        db.commit()
        return jsonify({"ok": True})
    finally: db.close()


@bp.route("/api/favorites/<int:rid>", methods=["DELETE"])
@csrf.exempt
@group_required_for_favorites
def api_fav_del(rid):
    uid = session.get("user_id")
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("DELETE FROM favorites WHERE user_id = %s AND resource_id = %s", (uid, rid))
        db.commit()
        return jsonify({"ok": True})
    finally: db.close()


@bp.route("/api/watchlist")
@group_required_for_favorites
def api_watchlist():
    uid = session.get("user_id")
    _ensure_watchlist_table()
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT id, tmdb_id, media_type, title, poster, year, rating, overview, created_at "
            "FROM watchlist WHERE user_id=%s ORDER BY created_at DESC",
            (uid,),
        )
        items = cur.fetchall()
        for i in items:
            i["created_at"] = str(i["created_at"]) if i.get("created_at") else ""
        return jsonify({"items": items, "total": len(items)})
    finally:
        db.close()


@bp.route("/api/watchlist", methods=["POST"])
@csrf.exempt
@group_required_for_favorites
def api_watchlist_add():
    uid = session.get("user_id")
    data = request.get_json() or {}
    tmdb_id = data.get("tmdb_id")
    if not tmdb_id:
        return jsonify({"error": "缺少 tmdb_id"}), 400
    try:
        tmdb_id = int(tmdb_id)
    except (TypeError, ValueError):
        return jsonify({"error": "tmdb_id 无效"}), 400
    media_type = (data.get("media_type") or "movie").strip()[:16] or "movie"
    title = (data.get("title") or "").strip()[:255]
    if not title:
        return jsonify({"error": "缺少标题"}), 400
    poster = (data.get("poster") or "")[:2000]
    year = str(data.get("year") or "")[:8]
    rating = str(data.get("rating") or "")[:16]
    overview = (data.get("overview") or "")[:2000]

    _ensure_watchlist_table()
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            """
            INSERT INTO watchlist (user_id, tmdb_id, media_type, title, poster, year, rating, overview)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
              title=VALUES(title), poster=VALUES(poster), year=VALUES(year),
              rating=VALUES(rating), overview=VALUES(overview)
            """,
            (uid, tmdb_id, media_type, title, poster, year, rating, overview),
        )
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()


@bp.route("/api/watchlist/<int:tmdb_id>", methods=["DELETE"])
@csrf.exempt
@group_required_for_favorites
def api_watchlist_del(tmdb_id):
    uid = session.get("user_id")
    media_type = (request.args.get("media_type") or "movie").strip()[:16] or "movie"
    _ensure_watchlist_table()
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "DELETE FROM watchlist WHERE user_id=%s AND tmdb_id=%s AND media_type=%s",
            (uid, tmdb_id, media_type),
        )
        db.commit()
        return jsonify({"ok": True})
    finally:
        db.close()
