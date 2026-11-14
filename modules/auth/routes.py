"""模块 auth 路由（自 app.py 抽离，二期模块化）。"""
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

from requests_oauthlib import OAuth2Session
from flask import Blueprint, current_app, jsonify, make_response, redirect, render_template, render_template_string, request, send_from_directory, session, url_for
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

bp = Blueprint("auth", __name__)


TELEGRAM_AUTH_MAX_AGE = int(os.environ.get("TELEGRAM_AUTH_MAX_AGE", "86400"))

TG_LOGIN_TTL = 600

TG_LOGIN_PREFIX = "tg_login:"


def record_login_failure(ip):
    """记录一次登录失败"""
    try:
        r = get_redis()
        k = _login_key(ip)
        cnt = r.incr(k)
        # 每次失败都刷新锁定窗口，持续攻击会一直被锁住
        r.expire(k, LOGIN_LOCK_SECONDS)
        return
    except Exception:
        pass

    now = time.time()
    with _login_failures_lock:
        if ip in _login_failures:
            count, _ = _login_failures[ip]
            _login_failures[ip] = [count + 1, now]
        else:
            _login_failures[ip] = [1, now]


def reset_login_failures(ip):
    """登录成功后重置失败计数"""
    try:
        get_redis().delete(_login_key(ip))
    except Exception:
        pass
    with _login_failures_lock:
        _login_failures.pop(ip, None)


def _oauth_serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(current_app.secret_key, salt="github-oauth-v1")


def _pack_oauth_state(next_url="/", bind=False, uid=None):
    """把 bind/next/uid 打进 state，避免内网开绑 → 公网回调丢 session"""
    return _oauth_serializer().dumps({
        "n": secrets.token_urlsafe(12),
        "next": next_url or "/",
        "bind": bool(bind),
        "uid": uid,
    })


def _unpack_oauth_state(state, max_age=600):
    from itsdangerous import BadSignature, SignatureExpired
    if not state:
        return None
    try:
        return _oauth_serializer().loads(state, max_age=max_age)
    except (BadSignature, SignatureExpired, Exception):
        return None


def _find_or_create_oauth_user(github_id, username, email):
    """通过 github_id 查找用户，找不到则自动创建并返回角色"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT id, username, role, status FROM users WHERE github_id=%s",
            (str(github_id),),
        )
        user = cur.fetchone()
        if user:
            if user.get("status") != 1:
                return None, "账号已被禁用"
            # 已有 GitHub 账号也必须过群门禁
            ok_gate, gate_msg = _user_pass_internal_beta_gate(user_id=user["id"], role=user.get("role"))
            if not ok_gate:
                return None, gate_msg
            return user, None

        # 开启必加群后，禁止仅用 GitHub 自动注册（须 Telegram 入群登录）
        if _telegram_required_chat():
            return None, "纯内测：请使用 Telegram 登录（需加入指定群组后自动开户）"

        display_name = username or f"github_{github_id}"
        safe_email = (email or "").strip() or None
        cur.execute(
            "INSERT INTO users (username, email, role, status, github_id) VALUES (%s, %s, %s, %s, %s)",
            (display_name, safe_email, "user", 1, str(github_id)),
        )
        db.commit()
        cur.execute(
            "SELECT id, username, role, status FROM users WHERE github_id=%s",
            (str(github_id),),
        )
        new_user = cur.fetchone()
        return new_user, None
    finally:
        db.close()


def _is_required_group_chat(chat: dict) -> bool:
    req = _telegram_required_chat()
    if not req or not chat:
        return False
    ctype = (chat.get("type") or "").lower()
    if ctype not in ("group", "supergroup"):
        return False
    uname = (chat.get("username") or "").lstrip("@").lower()
    cid = str(chat.get("id") or "")
    raw = req.lstrip("@")
    if raw.lstrip("-").isdigit():
        return cid == raw or cid == str(req)
    return uname == raw.lower()


def _record_group_chat_activity(chat: dict, from_user: dict):
    """记录必加群内发言（按人/天去重），用于 7 日活跃。"""
    if not from_user or from_user.get("is_bot"):
        return
    if not _is_required_group_chat(chat):
        return
    tg_id = str(from_user.get("id") or "").strip()
    if not tg_id:
        return
    db = get_db()
    try:
        cur = db.cursor()
        _ensure_growth_tables(cur)
        cur.execute(
            "INSERT IGNORE INTO group_activity (tg_id, day) VALUES (%s, CURDATE())",
            (tg_id,),
        )
        db.commit()
    except Exception as e:
        current_app.logger.debug("group_activity: %s", e)
    finally:
        db.close()


def _verify_telegram_login(data: dict) -> tuple[bool, str]:
    """校验 Telegram Login Widget 返回的 hash。
    文档: https://core.telegram.org/widgets/login#checking-authorization
    """
    token = _telegram_bot_token()
    if not token:
        return False, "服务端未配置 Telegram Bot Token（请在后台系统设置添加）"
    recv_hash = (data.get("hash") or "").strip()
    if not recv_hash:
        return False, "缺少 hash"
    try:
        auth_date = int(data.get("auth_date") or 0)
    except (TypeError, ValueError):
        return False, "auth_date 无效"
    if not auth_date:
        return False, "缺少 auth_date"
    if TELEGRAM_AUTH_MAX_AGE > 0 and (time.time() - auth_date) > TELEGRAM_AUTH_MAX_AGE:
        return False, "登录信息已过期，请重试"

    check_fields = []
    for key in sorted(k for k in data.keys() if k != "hash"):
        val = data.get(key)
        if val is None or val == "":
            continue
        check_fields.append(f"{key}={val}")
    data_check_string = "\n".join(check_fields)
    secret_key = hashlib.sha256(token.encode("utf-8")).digest()
    import hmac as _hmac

    calc = _hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not _hmac.compare_digest(calc, recv_hash):
        return False, "Telegram 签名校验失败"
    return True, ""


def _promote_telegram_superadmin(cur, user, telegram_id):
    """超管 TG ID 强制 role=superadmin"""
    if str(telegram_id) not in _telegram_superadmin_ids():
        return user
    if _norm_role(user.get("role")) != "superadmin":
        cur.execute("UPDATE users SET role='superadmin' WHERE id=%s", (user["id"],))
        user = dict(user)
        user["role"] = "superadmin"
    return user


def _find_or_create_telegram_user(telegram_id, username, first_name, last_name):
    """通过 telegram_id 查找或自动创建用户；超管名单自动升为 admin；需通过必加群门禁"""
    tg_id = str(telegram_id)
    ok_gate, gate_msg = _telegram_group_gate(tg_id)
    if not ok_gate:
        return None, gate_msg
    is_super = tg_id in _telegram_superadmin_ids()
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT id, username, role, status FROM users WHERE telegram_id=%s",
            (tg_id,),
        )
        user = cur.fetchone()
        if not user:
            # 兼容：老账号 username 直接等于 TG 数字 ID
            cur.execute(
                "SELECT id, username, role, status, telegram_id FROM users WHERE username=%s",
                (tg_id,),
            )
            legacy = cur.fetchone()
            if legacy:
                if not legacy.get("telegram_id"):
                    cur.execute(
                        "UPDATE users SET telegram_id=%s WHERE id=%s",
                        (tg_id, legacy["id"]),
                    )
                user = {
                    "id": legacy["id"],
                    "username": legacy["username"],
                    "role": legacy["role"],
                    "status": legacy["status"],
                }

        if user:
            if user.get("status") != 1:
                return None, "账号已被禁用"
            user = _promote_telegram_superadmin(cur, user, tg_id)
            db.commit()
            return user, None

        display = (username or "").strip()
        if not display:
            parts = [p for p in [(first_name or "").strip(), (last_name or "").strip()] if p]
            display = " ".join(parts) or f"tg_{tg_id}"
        base = display[:80]
        candidate = base
        n = 1
        while True:
            cur.execute("SELECT id FROM users WHERE username=%s", (candidate,))
            if not cur.fetchone():
                break
            n += 1
            candidate = f"{base}_{n}"[:100]

        role = "superadmin" if is_super else "user"
        cur.execute(
            """INSERT INTO users (username, email, role, status, telegram_id, points, created_at, updated_at) 
            VALUES (%s, %s, %s, 1, %s, 100, NOW(), NOW())""",
            (candidate, None, role, tg_id),
        )
        new_uid = cur.lastrowid
        cur.execute(
            """INSERT INTO point_logs (user_id, action, change_amount, balance_after, remark, created_at) 
            VALUES (%s, 'register', 100, 100, 'Telegram 注册赠送初始积分', NOW())""",
            (new_uid,),
        )
        db.commit()
        cur.execute(
            "SELECT id, username, role, status FROM users WHERE telegram_id=%s",
            (tg_id,),
        )
        return cur.fetchone(), None
    except pymysql.err.IntegrityError as e:
        return None, f"创建用户失败: {e}"
    finally:
        db.close()


def _session_login_user(user):
    _grant_session(user, touch_login=True)


def _tg_help_text():
    """对外引流文案：搜片 Bot 固定为 @tg38haokuangchang_bot。"""
    return _growth_info()["copy"]


def _sanitize_ft_query(q: str):
    q = re.sub(r"[+\-<>()~*\"'@]", " ", (q or "").strip())[:80]
    parts = [p for p in re.split(r"\s+", q) if p][:5]
    if not parts:
        return "", ""
    display = " ".join(parts)
    return display, " ".join(f"+{p}*" for p in parts)


def _tg_search_rate_ok(tg_id) -> bool:
    try:
        r = get_redis()
        if not r:
            return True
        key = f"tg_search:{tg_id}:{int(time.time()) // 60}"
        n = int(r.incr(key))
        if n == 1:
            r.expire(key, 70)
        return n <= 12
    except Exception:
        return True


def _bot_search_resources(query, limit=8):
    """站内 FULLTEXT 搜索，供 TG Bot 使用。"""
    display, ft = _sanitize_ft_query(query)
    if not display:
        return [], display
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute(
            """SELECT id, title, url, source, quality, type, year, password, note, keyword
               FROM resources
               WHERE MATCH(title, note) AGAINST(%s IN BOOLEAN MODE)
                 AND (link_status IS NULL OR link_status != 'dead')
               ORDER BY created_at DESC
               LIMIT 24""",
            (ft,),
        )
        blocked = [w.lower() for w in _get_cached_filter_words() if w and len(w) >= 2]
        qlow = display.lower()
        if any(w == qlow or w in qlow for w in blocked):
            return [], display
        items = []
        for row in cur.fetchall() or []:
            blob = f"{row.get('title') or ''} {row.get('note') or ''} {row.get('keyword') or ''}".lower()
            if any(w in blob for w in blocked):
                continue
            items.append(row)
            if len(items) >= limit:
                break
        return items, display
    finally:
        db.close()


def _format_tg_search_results(items, query):
    from urllib.parse import quote
    site = _public_site_url()
    qurl = f"{site}/?q={quote(query)}"
    if not items:
        return f"没找到「{query}」。\n到网站再搜：{qurl}"
    lines = [f"🔍 {query} · {len(items)} 条\n"]
    for i, it in enumerate(items, 1):
        title = (it.get("title") or it.get("keyword") or "未命名").strip()[:64]
        meta = " · ".join(
            str(x) for x in (it.get("year"), it.get("source"), it.get("quality")) if x
        )
        url = (it.get("url") or "").strip()
        pwd = (it.get("password") or "").strip()
        lines.append(f"{i}. {title}" + (f"\n{meta}" if meta else ""))
        if url:
            lines.append(url)
        if pwd:
            lines.append(f"提取码: {pwd}")
        lines.append("")
    lines.append(f"更多：{qurl}")
    return "\n".join(lines).strip()[:3900]


def _tg_log_search(query, tg_id):
    try:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute(
                "INSERT INTO search_logs (keyword, ip, user_id) VALUES (%s, %s, %s)",
                (query[:190], f"tg:{tg_id}", None),
            )
            db.commit()
        finally:
            db.close()
    except Exception:
        pass


def _tg_handle_search(from_user, reply_fn, keyword):
    tg_id = from_user.get("id") if from_user else None
    if not tg_id:
        reply_fn("无法读取你的 Telegram ID。")
        return
    ok_gate, gate_msg = _telegram_group_gate(tg_id)
    if not ok_gate:
        reply_fn(gate_msg)
        return
    kw = (keyword or "").strip()
    if len(kw) < 2:
        reply_fn("用法：直接发片名，或 /s 流浪地球")
        return
    if not _tg_search_rate_ok(tg_id):
        reply_fn("搜得太快了，稍等一会儿再试。")
        return
    try:
        items, display = _bot_search_resources(kw, limit=8)
    except Exception as e:
        current_app.logger.warning("tg search failed: %s", e)
        reply_fn("搜索暂时不可用，请稍后再试或打开网站。")
        return
    _tg_log_search(display or kw, tg_id)
    reply_fn(_format_tg_search_results(items, display or kw))


def _tg_handle_inline_query(iq: dict):
    qid = iq.get("id")
    if not qid:
        return
    from_user = iq.get("from") or {}
    tg_id = from_user.get("id")
    query = (iq.get("query") or "").strip()
    payload = {
        "inline_query_id": qid,
        "results": [],
        "cache_time": 10,
        "is_personal": True,
    }
    if not tg_id:
        _telegram_api("answerInlineQuery", payload)
        return
    ok_gate, _gate = _telegram_group_gate(tg_id)
    if not ok_gate:
        payload["switch_pm_text"] = "请先加群再搜索"
        payload["switch_pm_parameter"] = "join"
        payload["cache_time"] = 5
        _telegram_api("answerInlineQuery", payload)
        return
    if len(query) < 2:
        bot = _telegram_bot_username() or "vaultdrive_bot"
        payload["switch_pm_text"] = "私聊发片名搜索"
        payload["switch_pm_parameter"] = "search"
        _telegram_api("answerInlineQuery", payload)
        return
    if not _tg_search_rate_ok(tg_id):
        _telegram_api("answerInlineQuery", payload)
        return
    items, display = _bot_search_resources(query, limit=10)
    _tg_log_search(display or query, tg_id)
    results = []
    for it in items:
        title = (it.get("title") or it.get("keyword") or "资源").strip()[:64]
        meta = " · ".join(
            str(x) for x in (it.get("year"), it.get("source"), it.get("quality")) if x
        )
        url = (it.get("url") or "").strip()
        pwd = (it.get("password") or "").strip()
        body = title
        if meta:
            body += f"\n{meta}"
        if url:
            body += f"\n{url}"
        if pwd:
            body += f"\n提取码: {pwd}"
        results.append({
            "type": "article",
            "id": str(it.get("id"))[:64],
            "title": title,
            "description": (meta or url or "打开查看链接")[:120],
            "input_message_content": {
                "message_text": body[:4096],
                "disable_web_page_preview": False,
            },
        })
    payload["results"] = results
    payload["cache_time"] = 20
    _telegram_api("answerInlineQuery", payload)


def _tg_bind_pop(code):
    r = get_redis()
    if r is None:
        return None
    key = TG_BIND_PREFIX + code
    uid = r.get(key)
    if uid is not None:
        r.delete(key)
        if isinstance(uid, bytes):
            uid = uid.decode()
        try:
            return int(uid)
        except (TypeError, ValueError):
            return None
    return None


def _bind_telegram_to_user(user_id, telegram_id):
    """把 telegram_id 绑到指定用户；冲突返回 (False, msg)"""
    _ensure_telegram_id_column()
    tg_id = str(telegram_id)
    ok_gate, gate_msg = _telegram_group_gate(tg_id)
    if not ok_gate:
        return False, gate_msg
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id, username, role, status, telegram_id FROM users WHERE id=%s", (user_id,))
        user = cur.fetchone()
        if not user:
            return False, "用户不存在"
        if user.get("status") != 1:
            return False, "账号已被禁用"
        if user.get("telegram_id") and str(user.get("telegram_id")) != tg_id:
            return False, "该账号已绑定其他 Telegram"
        if user.get("telegram_id") and str(user.get("telegram_id")) == tg_id:
            return True, "already"
        cur.execute(
            "SELECT id, username FROM users WHERE telegram_id=%s AND id<>%s",
            (tg_id, user_id),
        )
        taken = cur.fetchone()
        if taken:
            return False, "该 Telegram 已绑定其他账号"
        cur.execute("UPDATE users SET telegram_id=%s WHERE id=%s", (tg_id, user_id))
        user = _promote_telegram_superadmin(cur, user, tg_id)
        db.commit()
        return True, "bound"
    finally:
        db.close()


def _tg_login_store_pending(code):
    r = get_redis()
    if r is None:
        raise RuntimeError("Redis 不可用")
    r.setex(TG_LOGIN_PREFIX + code, TG_LOGIN_TTL, json.dumps({"status": "pending"}))


def _tg_login_mark_ready(code, tg_user):
    r = get_redis()
    if r is None:
        return False
    key = TG_LOGIN_PREFIX + code
    if not r.exists(key):
        return False
    r.setex(key, TG_LOGIN_TTL, json.dumps({
        "status": "ready",
        "tg_id": str(tg_user.get("id") or ""),
        "username": tg_user.get("username") or "",
        "first_name": tg_user.get("first_name") or "",
        "last_name": tg_user.get("last_name") or "",
    }, ensure_ascii=False))
    return True


def _tg_login_get(code):
    r = get_redis()
    if r is None:
        return None
    raw = r.get(TG_LOGIN_PREFIX + code)
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    try:
        return json.loads(raw)
    except Exception:
        return None


def _tg_login_consume(code):
    r = get_redis()
    if r is None:
        return None
    key = TG_LOGIN_PREFIX + code
    raw = r.get(key)
    if not raw:
        return None
    r.delete(key)
    if isinstance(raw, bytes):
        raw = raw.decode()
    try:
        return json.loads(raw)
    except Exception:
        return None


@bp.route("/login", methods=["GET", "POST"])
def login_page():
    if request.method == "POST":
        data = request.get_json() or request.form
        username = data.get("username", "").strip()
        password = data.get("password", "")
        client_ip = request.remote_addr
        # 检查登录限流
        allowed, remaining = check_login_limit(client_ip)
        if not allowed:
            return jsonify({"ok": False, "error": f"登录尝试过多，请{remaining}秒后再试"}), 429
        if not username or not password:
            return jsonify({"ok": False, "error": "请输入用户名和密码"}), 401
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute("SELECT id, username, role, status, password, telegram_id FROM users WHERE username=%s OR email=%s LIMIT 1", (username, username.lower()))
            user = cur.fetchone()
        finally:
            db.close()
        if not user:
            record_login_failure(client_ip)
            return jsonify({"ok": False, "error": "用户名或密码错误"}), 401
        if user["status"] != 1:
            return jsonify({"ok": False, "error": "账号已被禁用"}), 401
        # 验证密码（兼容旧版 SHA256，验证成功后自动迁移到 bcrypt）
        stored_pw = user.get("password", "")
        if not verify_password(password, stored_pw):
            record_login_failure(client_ip)
            return jsonify({"ok": False, "error": "用户名或密码错误"}), 401
        # 密码验证成功。若仍是旧 SHA256 格式，此时才迁移到 bcrypt。
        # 注意: 迁移必须放在验证成功分支。此前误放在 `if not verify_password(...)`
        # 分支内，导致密码【错误】时用攻击者输入的密码覆写数据库，
        # 攻击者两次请求即可接管任意 SHA256 账号。
        if stored_pw and not stored_pw.startswith('$2b$') and not stored_pw.startswith('$2a$'):
            new_hash = hash_password(password)
            db2 = get_db()
            try:
                db2.cursor().execute("UPDATE users SET password=%s WHERE id=%s", (new_hash, user["id"]))
                db2.commit()
            except Exception as e:
                current_app.logger.warning("bcrypt 迁移失败 user_id=%s: %s", user["id"], e)
            finally:
                db2.close()
        # TG 超管名单对上则升为 superadmin（密码登录也会生效）
        if user.get("telegram_id"):
            db3 = get_db()
            try:
                cur3 = db3.cursor()
                user = _promote_telegram_superadmin(cur3, user, user.get("telegram_id"))
                db3.commit()
            finally:
                db3.close()
        # 纯内测：不在必加群一律不能登录（含管理员密码；超管 TG 可兜底）
        if _telegram_required_chat():
            ok_gate, gate_msg = _user_pass_internal_beta_gate(user_id=user["id"], role=user.get("role"))
            if not ok_gate:
                return jsonify({"ok": False, "error": gate_msg}), 403
        session["is_admin"] = _is_staff_role(user.get("role"))
        session["is_superadmin"] = _is_superadmin_role(user.get("role"))
        session["role"] = _norm_role(user.get("role"))
        session["user_id"] = user["id"]
        session["username"] = user["username"]
        session.permanent = True
        # 重新生成 session ID，防止会话固定攻击
        session.modified = True
        reset_login_failures(client_ip)
        # 更新最后登录时间
        db2 = get_db()
        try:
            db2.cursor().execute("UPDATE users SET last_login=NOW() WHERE id=%s", (user["id"],))
            db2.commit()
        finally:
            db2.close()
        if request.is_json:
            next_url = _safe_next_url(
                (data.get("next") if isinstance(data, dict) else None)
                or request.args.get("next")
                or "/"
            )
            if _is_staff_role(user.get("role")) and next_url in ("/", ""):
                next_url = "/admin"
            return jsonify({"ok": True, "role": _norm_role(user.get("role")), "redirect": next_url})
        next_url = _safe_next_url(request.args.get("next") or "/")
        if _is_staff_role(user.get("role")) and next_url in ("/", ""):
            return redirect("/admin")
        return redirect(next_url)
    resp = send_from_directory(".", "login.html")
    resp.cache_control.max_age = 0
    resp.cache_control.no_cache = True
    resp.cache_control.no_store = True
    resp.cache_control.must_revalidate = True
    return resp


@bp.route("/api/telegram/login-config")
def api_telegram_login_config():
    """前端拉 Bot 用户名及第三方登录开关与 IP 限制"""
    _ensure_telegram_settings_keys()
    token = _telegram_bot_token()
    bot_username = _telegram_bot_username()
    
    tg_switch = _setting_db("enable_telegram_login")
    if tg_switch is None:
        tg_switch = "1"
    tg_enabled = bool(token and bot_username and str(tg_switch).strip() in ("1", "true", "on"))

    gh_switch = _setting_db("enable_github_login")
    if gh_switch is None:
        gh_switch = "1"
    gh_enabled = bool(GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET and str(gh_switch).strip() in ("1", "true", "on"))

    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    is_foreign = _is_foreign_ip(client_ip)

    chat = _telegram_required_chat()
    chat_link = ""
    if chat:
        chat_link = chat if chat.startswith("http") else f"https://t.me/{chat.lstrip('@')}"
    return jsonify({
        "enabled": tg_enabled,
        "github_enabled": gh_enabled,
        "is_foreign": is_foreign,
        "bot_username": bot_username or "vaultdrive_bot",
        "login_bot": bot_username or "vaultdrive_bot",
        "required_chat": chat,
        "required_chat_link": chat_link,
        "growth": _growth_info(),
        "hint": "" if tg_enabled else "Telegram 登录已关闭或未配置",
    })


@bp.route("/login/telegram", methods=["POST"])
def login_telegram():
    """Telegram Login Widget → JSON POST 登录"""
    _ensure_telegram_id_column()
    _ensure_telegram_settings_keys()
    if not _telegram_bot_token():
        return jsonify({"ok": False, "error": "服务端未配置 Telegram 登录"}), 500

    data = request.get_json(silent=True) or {}
    payload = {
        "id": data.get("id"),
        "first_name": data.get("first_name"),
        "last_name": data.get("last_name"),
        "username": data.get("username"),
        "photo_url": data.get("photo_url"),
        "auth_date": data.get("auth_date"),
        "hash": data.get("hash"),
    }
    payload = {k: v for k, v in payload.items() if v is not None and v != ""}

    ok, err = _verify_telegram_login(payload)
    if not ok:
        return jsonify({"ok": False, "error": err}), 401

    tg_id = payload.get("id")
    if not tg_id:
        return jsonify({"ok": False, "error": "缺少 Telegram id"}), 400

    ok_gate, gate_msg = _telegram_group_gate(tg_id)
    if not ok_gate:
        return jsonify({"ok": False, "error": gate_msg}), 403

    current_uid = session.get("user_id")
    if current_uid:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute(
                "SELECT id, username, role, status, telegram_id FROM users WHERE id=%s",
                (current_uid,),
            )
            current_user = cur.fetchone()
            if current_user and not current_user.get("telegram_id"):
                cur.execute(
                    "SELECT id FROM users WHERE telegram_id=%s AND id!=%s",
                    (str(tg_id), current_uid),
                )
                if cur.fetchone():
                    return jsonify({"ok": False, "error": "该 Telegram 已绑定其他账号"}), 409
                cur.execute(
                    "UPDATE users SET telegram_id=%s WHERE id=%s",
                    (str(tg_id), current_uid),
                )
                current_user = _promote_telegram_superadmin(cur, current_user, tg_id)
                db.commit()
                _session_login_user(current_user)
                return jsonify({"ok": True, "role": current_user["role"], "bound": True})
        finally:
            db.close()

    user, error = _find_or_create_telegram_user(
        tg_id,
        payload.get("username"),
        payload.get("first_name"),
        payload.get("last_name"),
    )
    if error:
        return jsonify({"ok": False, "error": error}), 403 if "禁用" in error else 400
    if not user:
        return jsonify({"ok": False, "error": "登录失败"}), 500

    _session_login_user(user)
    return jsonify({"ok": True, "role": user["role"], "username": user["username"]})


@bp.route("/login/telegram/callback")
@csrf.exempt
def login_telegram_callback():
    """data-auth-url 回调（query 参数）；校验后写 session 并跳转"""
    _ensure_telegram_id_column()
    payload = {k: request.args.get(k) for k in (
        "id", "first_name", "last_name", "username", "photo_url", "auth_date", "hash"
    ) if request.args.get(k) is not None}
    ok, err = _verify_telegram_login(payload)
    if not ok:
        return redirect(f"/login?error=tg_{err}")
    user, error = _find_or_create_telegram_user(
        payload.get("id"),
        payload.get("username"),
        payload.get("first_name"),
        payload.get("last_name"),
    )
    if error or not user:
        return redirect(f"/login?error=tg_{error or 'fail'}")
    _session_login_user(user)
    return redirect("/admin" if _is_staff_role(user.get("role")) else "/")


@bp.route("/api/auth/telegram/login-code", methods=["POST"])
def api_telegram_login_code():
    """未登录：生成 Bot 深链登录码（打开 Bot 确认后网页轮询完成登录）"""
    if session.get("user_id"):
        return jsonify({"ok": True, "already": True, "redirect": "/"}), 200
    if not _telegram_bot_token() or not _telegram_bot_username():
        return jsonify({"error": "服务端未配置 Telegram Bot"}), 500
    ok, info = _ensure_telegram_webhook()
    if not ok:
        return jsonify({"error": f"Webhook 未就绪: {info}"}), 503
    code = secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12]
    try:
        _tg_login_store_pending(code)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    bot = _telegram_bot_username()
    return jsonify({
        "ok": True,
        "code": code,
        "deep_link": f"https://t.me/{bot}?start=login_{code}",
        "bot_username": bot,
        "expires_in": TG_LOGIN_TTL,
    })


@bp.route("/api/auth/telegram/login-poll")
def api_telegram_login_poll():
    code = re.sub(r"[^A-Za-z0-9]", "", (request.args.get("code") or ""))
    if not code:
        return jsonify({"status": "invalid"}), 400
    data = _tg_login_get(code)
    if not data:
        return jsonify({"status": "expired"})
    return jsonify({"status": data.get("status") or "pending"})


@bp.route("/api/auth/telegram/login-complete", methods=["POST"])
def api_telegram_login_complete():
    """轮询到 ready 后调用，写入 session"""
    body = request.get_json(silent=True) or {}
    code = re.sub(r"[^A-Za-z0-9]", "", str(body.get("code") or ""))
    if not code:
        return jsonify({"ok": False, "error": "缺少 code"}), 400
    data = _tg_login_consume(code)
    if not data or data.get("status") != "ready" or not data.get("tg_id"):
        return jsonify({"ok": False, "error": "登录码无效或未确认"}), 400
    user, error = _find_or_create_telegram_user(
        data.get("tg_id"),
        data.get("username"),
        data.get("first_name"),
        data.get("last_name"),
    )
    if error or not user:
        return jsonify({"ok": False, "error": error or "登录失败"}), 403 if error and "禁用" in str(error) else 400
    _session_login_user(user)
    return jsonify({"ok": True, "role": user["role"], "username": user["username"]})


@bp.route("/api/telegram/bot-webhook/<secret>", methods=["POST"])
@csrf.exempt
def api_telegram_bot_webhook(secret):
    """Bot 更新：登录/绑定 + 资源搜索（私聊片名、/s、inline）"""
    if secret != _telegram_webhook_secret():
        return jsonify({"ok": False}), 403
    update = request.get_json(silent=True) or {}

    iq = update.get("inline_query")
    if iq:
        try:
            _tg_handle_inline_query(iq)
        except Exception as e:
            current_app.logger.warning("inline_query failed: %s", e)
        return jsonify({"ok": True})

    msg = update.get("message") or update.get("edited_message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    text = (msg.get("text") or "").strip()
    try:
        _record_group_chat_activity(chat, from_user)
    except Exception:
        pass
    if not chat_id or not text:
        return jsonify({"ok": True})

    action = None  # bind | login
    code = None
    lower = text.lower()
    if lower.startswith("/start"):
        parts = text.split(maxsplit=1)
        payload = parts[1].strip() if len(parts) > 1 else ""
        pl = payload.lower()
        if pl.startswith("bind_"):
            action, code = "bind", payload[5:].strip()
        elif pl.startswith("bind"):
            action, code = "bind", payload[4:].lstrip("_").strip()
        elif pl.startswith("login_"):
            action, code = "login", payload[6:].strip()
        elif pl.startswith("login"):
            action, code = "login", payload[5:].lstrip("_").strip()
    elif lower.startswith("/bind"):
        parts = text.split(maxsplit=1)
        action, code = "bind", (parts[1].strip() if len(parts) > 1 else "")
    elif lower.startswith("/login"):
        parts = text.split(maxsplit=1)
        action, code = "login", (parts[1].strip() if len(parts) > 1 else "")

    def _reply(body):
        try:
            _telegram_api("sendMessage", {
                "chat_id": chat_id,
                "text": body,
                "disable_web_page_preview": True,
            })
        except Exception as e:
            current_app.logger.warning("TG sendMessage failed: %s", e)

    if action and code:
        code = re.sub(r"[^A-Za-z0-9]", "", code)
        if not code:
            _reply("码无效，请回网站重新操作。")
            return jsonify({"ok": True})

        tg_id = from_user.get("id")
        if not tg_id:
            _reply("无法读取你的 Telegram ID。")
            return jsonify({"ok": True})

        if action == "login":
            ok_gate, gate_msg = _telegram_group_gate(tg_id)
            if not ok_gate:
                _reply(gate_msg)
                return jsonify({"ok": True})
            if not _tg_login_mark_ready(code, from_user):
                _reply("登录码无效或已过期，请回网站重新点击登录。")
                return jsonify({"ok": True})
            uname = from_user.get("username") or from_user.get("first_name") or ""
            _reply(
                "登录确认成功 ✅\n"
                f"Telegram ID: {tg_id}"
                + (f"\n@{uname}" if from_user.get("username") else "")
                + "\n\n请回到网页，会自动完成登录。"
            )
            return jsonify({"ok": True})

        uid = _tg_bind_pop(code)
        if not uid:
            _reply("绑定码无效或已过期，请回网站重新生成后重试。")
            return jsonify({"ok": True})

        ok, status = _bind_telegram_to_user(uid, tg_id)
        if not ok:
            _reply(f"绑定失败：{status}")
            return jsonify({"ok": True})

        uname = from_user.get("username") or from_user.get("first_name") or ""
        if status == "already":
            _reply(f"已经绑定过了 ✅\nTelegram ID: {tg_id}" + (f"\n@{uname}" if uname else ""))
        else:
            _reply(
                f"绑定成功 ✅\n"
                f"Telegram ID: {tg_id}"
                + (f"\n@{uname}" if from_user.get("username") else "")
                + "\n\n可回网站「我的收藏」查看。"
            )
        return jsonify({"ok": True})

    if lower.startswith("/start") or lower.startswith("/help") or lower in ("help", "/help@vaultdrive_bot"):
        _reply(_tg_help_text())
        return jsonify({"ok": True})

    search_kw = None
    m = re.match(r"^/(s|search|so)(?:@\w+)?(?:\s+(.*))?$", text, re.I)
    if m:
        search_kw = (m.group(2) or "").strip()
    elif (chat.get("type") or "") == "private" and not text.startswith("/"):
        search_kw = text

    if search_kw is not None:
        _tg_handle_search(from_user, _reply, search_kw)
        return jsonify({"ok": True})

    return jsonify({"ok": True})


@bp.route("/api/admin/telegram/webhook", methods=["POST"])
@admin_required
def api_admin_telegram_webhook():
    """管理员手动刷新 webhook"""
    r = get_redis()
    if r is not None:
        try:
            r.delete("tg_webhook:ready")
            r.delete("tg_webhook:ready:v3")
        except Exception:
            pass
    ok, info = _ensure_telegram_webhook()
    return jsonify({"ok": ok, "info": info, "base": _telegram_webhook_base()})


@bp.route("/login/github")
def github_login():
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return jsonify({"error": "服务端未配置 GitHub OAuth"}), 500
    # next=/profile 等站内路径；bind=1 表示给当前登录用户绑定，不要切号
    next_url = (request.args.get("next") or "").strip()
    if not (next_url.startswith("/") and not next_url.startswith("//")):
        next_url = "/"
    oauth_bind = request.args.get("bind") in ("1", "true", "yes")
    session["oauth_next"] = next_url
    if oauth_bind:
        session["oauth_bind"] = True
    # state 自带 bind/uid/next，公网回调即使丢 cookie 也能绑定
    state = _pack_oauth_state(
        next_url=next_url,
        bind=oauth_bind,
        uid=session.get("user_id"),
    )
    session["oauth_state"] = state
    redirect_uri = _build_oauth_redirect_uri()
    github = OAuth2Session(
        GITHUB_CLIENT_ID,
        redirect_uri=redirect_uri,
        scope=["user:email"],
    )
    authorization_url, _ = github.authorization_url(
        GITHUB_AUTHORIZATION_BASE_URL,
        state=state,
    )
    return redirect(authorization_url)


@bp.route("/login/github/callback")
def github_callback():
    if not GITHUB_CLIENT_ID or not GITHUB_CLIENT_SECRET:
        return redirect("/login")
    raw_state = request.args.get("state")
    meta = _unpack_oauth_state(raw_state) or {}
    # 优先用签名 state；同域时再回退 flask session
    oauth_next = meta.get("next") or session.pop("oauth_next", None) or "/"
    oauth_bind = bool(meta.get("bind") if "bind" in meta else session.pop("oauth_bind", None))
    session.pop("oauth_state", None)
    if not (isinstance(oauth_next, str) and oauth_next.startswith("/") and not oauth_next.startswith("//")):
        oauth_next = "/"
    redirect_uri = _build_oauth_redirect_uri()
    github = OAuth2Session(
        GITHUB_CLIENT_ID,
        redirect_uri=redirect_uri,
        scope=["user:email"],
    )
    proxies = _oauth_http_proxies()
    try:
        github.fetch_token(
            GITHUB_TOKEN_URL,
            client_id=GITHUB_CLIENT_ID,
            client_secret=GITHUB_CLIENT_SECRET,
            code=request.args.get("code"),
            timeout=20,
            proxies=proxies,
        )
    except Exception as e:
        current_app.logger.warning("GitHub OAuth token 获取失败: %s", e)
        dest = "/profile" if oauth_bind else "/login"
        return redirect(f"{dest}?error=oauth_failed")
    try:
        user_resp = github.get(GITHUB_API_URL, timeout=20, proxies=proxies)
        user_data = user_resp.json()
    except Exception as e:
        current_app.logger.warning("GitHub API 请求失败: %s", e)
        dest = "/profile" if oauth_bind else "/login"
        return redirect(f"{dest}?error=oauth_api_failed")

    github_id = user_data.get("id")
    username = user_data.get("login")
    email = user_data.get("email")
    if not github_id:
        return redirect("/login?error=oauth_no_id")

    # 如果当前已登录（或 state 里带了 uid），尝试绑定到该账号
    current_uid = session.get("user_id") or meta.get("uid")
    if current_uid:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute(
                "SELECT id, username, role, status, github_id FROM users WHERE id=%s",
                (current_uid,),
            )
            current_user = cur.fetchone()
            if not current_user:
                pass
            elif current_user.get("github_id"):
                # 已绑定：回到 next，不切号
                return redirect(oauth_next if oauth_bind or oauth_next != "/" else (
                    "/admin" if _is_staff_role(current_user.get("role")) else "/"
                ))
            else:
                cur.execute(
                    "SELECT id FROM users WHERE github_id=%s AND id<>%s",
                    (str(github_id), current_uid),
                )
                if cur.fetchone():
                    dest = "/profile" if (oauth_bind or oauth_next.startswith("/profile")) else oauth_next
                    sep = "&" if "?" in dest else "?"
                    return redirect(f"{dest}{sep}error=github_taken")
                cur.execute(
                    "UPDATE users SET github_id=%s WHERE id=%s",
                    (str(github_id), current_uid),
                )
                db.commit()
                current_app.logger.info("用户 %s 绑定 GitHub ID %s (@%s)", current_uid, github_id, username)
                _grant_session(current_user, touch_login=False)
                dest = oauth_next if oauth_bind or oauth_next != "/" else (
                    "/admin" if _is_staff_role(current_user.get("role")) else "/"
                )
                if dest.startswith("/profile"):
                    sep = "&" if "?" in dest else "?"
                    return redirect(f"{dest}{sep}bound=github")
                return redirect(dest)
        except Exception as e:
            current_app.logger.warning("GitHub 绑定失败: %s", e)
            if oauth_bind:
                return redirect("/profile?error=bind_failed")
        finally:
            db.close()
        if oauth_bind:
            return redirect("/profile?error=bind_failed")

    user, error = _find_or_create_oauth_user(github_id, username, email)
    if error:
        return redirect(f"/login?error={error}")

    _grant_session(user, touch_login=True)
    if oauth_next and oauth_next not in ("/", "/login"):
        return redirect(oauth_next)
    return redirect("/admin" if _is_staff_role(user.get("role")) else "/")


@bp.route("/logout")
def logout():
    session.clear()
    next_url = (request.args.get("next") or "").strip()
    if next_url.startswith("/") and not next_url.startswith("//"):
        return redirect(next_url)
    return redirect("/login")


@bp.route("/api/auth/email/send-code", methods=["POST"])
@csrf.exempt
def api_email_send_code():
    """发送 6 位邮箱验证码（防刷：60秒CD，10分钟有效）"""
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    action = str(data.get("action") or "register").strip().lower()

    if not email or not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", email):
        return jsonify({"ok": False, "error": "请输入有效的电子邮箱地址"}), 400

    r = get_redis()
    cd_key = f"res_web:email_cd:{email}:{action}"
    if r and r.get(cd_key):
        ttl = r.ttl(cd_key)
        return jsonify({"ok": False, "error": f"发送太频繁，请在 {ttl} 秒后再试"}), 429

    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id FROM users WHERE email=%s LIMIT 1", (email,))
        existing_user = cur.fetchone()
        if action == "register" and existing_user:
            return jsonify({"ok": False, "error": "该邮箱已被注册，请直接登录"}), 400
        elif action in ("login", "reset") and not existing_user:
            return jsonify({"ok": False, "error": "该邮箱尚未注册，请先注册"}), 400
        elif action == "bind":
            my_uid = session.get("user_id")
            if not my_uid:
                return jsonify({"ok": False, "error": "请先登录后再绑定邮箱"}), 401
            if existing_user and existing_user["id"] != my_uid:
                return jsonify({"ok": False, "error": "该邮箱已被其他账号绑定"}), 400
    finally:
        db.close()

    import random
    code = f"{random.randint(100000, 999999)}"

    # 发送邮件
    try:
        from services import mailer
        ok, msg = mailer.send_otp_email(to_email=email, code=code, action=action)
        if not ok:
            return jsonify({"ok": False, "error": f"邮件发送失败: {msg}"}), 500
    except Exception as e:
        return jsonify({"ok": False, "error": f"发信服务异常: {str(e)}"}), 500

    # 写入 Redis 缓存验证码 (10分钟有效，60秒限制)
    if r:
        r.setex(f"res_web:email_otp:{email}:{action}", 600, code)
        r.setex(cd_key, 60, "1")

    return jsonify({"ok": True, "message": "验证码已发送至您的邮箱，10分钟内有效"})


@bp.route("/api/auth/email/reset-password", methods=["POST"])
@csrf.exempt
def api_email_reset_password():
    """邮箱验证码重置密码（忘记密码）"""
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()
    new_password = str(data.get("password") or "").strip()

    if not email or not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", email):
        return jsonify({"ok": False, "error": "请输入有效的电子邮箱地址"}), 400
    if not code or len(code) != 6:
        return jsonify({"ok": False, "error": "请输入6位有效数字验证码"}), 400
    if not new_password or len(new_password) < 6:
        return jsonify({"ok": False, "error": "新密码长度至少需要 6 个字符"}), 400

    r = get_redis()
    otp_key = f"res_web:email_otp:{email}:reset"
    cached_code = r.get(otp_key).decode("utf-8") if (r and r.get(otp_key)) else None

    if not cached_code or cached_code != code:
        return jsonify({"ok": False, "error": "验证码错误或已过期，请重新获取"}), 400

    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SELECT id, username FROM users WHERE email=%s LIMIT 1", (email,))
        user = cur.fetchone()
        if not user:
            return jsonify({"ok": False, "error": "该邮箱未绑定任何账号"}), 404

        pw_hash = hash_password(new_password)
        cur.execute("UPDATE users SET password=%s, updated_at=NOW() WHERE id=%s", (pw_hash, user["id"]))
        db.commit()

        if r:
            r.delete(otp_key)

        return jsonify({"ok": True, "message": "密码重置成功！请使用新密码登录"})
    finally:
        db.close()


@bp.route("/api/auth/email/register", methods=["POST"])
@csrf.exempt
def api_email_register():
    """邮箱 + 验证码注册新账号"""
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    code = str(data.get("code") or "").strip()
    password = str(data.get("password") or "").strip()
    username = str(data.get("username") or "").strip()

    if not email or not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", email):
        return jsonify({"ok": False, "error": "请输入有效的电子邮箱地址"}), 400
    if not code or len(code) != 6:
        return jsonify({"ok": False, "error": "请输入6位有效数字验证码"}), 400
    if not username or len(username) < 3 or len(username) > 30:
        return jsonify({"ok": False, "error": "用户名长度需在 3-30 个字符之间"}), 400
    if not password or len(password) < 6:
        return jsonify({"ok": False, "error": "密码长度至少需要 6 个字符"}), 400

    r = get_redis()
    otp_key = f"res_web:email_otp:{email}:register"
    cached_code = r.get(otp_key).decode("utf-8") if (r and r.get(otp_key)) else None

    # 若未命中缓存或不一致
    if not cached_code or cached_code != code:
        return jsonify({"ok": False, "error": "验证码错误或已过期，请重新获取"}), 400

    db = get_db()
    try:
        cur = db.cursor()
        # 检查邮箱和用户名
        cur.execute("SELECT id FROM users WHERE email=%s LIMIT 1", (email,))
        if cur.fetchone():
            return jsonify({"ok": False, "error": "该邮箱已被注册，请直接登录"}), 400

        cur.execute("SELECT id FROM users WHERE username=%s LIMIT 1", (username,))
        if cur.fetchone():
            return jsonify({"ok": False, "error": "该用户名已被占用，请换一个"}), 400

        pw_hash = hash_password(password)
        cur.execute(
            """
            INSERT INTO users (username, email, password, role, status, points, created_at, updated_at)
            VALUES (%s, %s, %s, 'user', 1, 100, NOW(), NOW())
            """,
            (username, email, pw_hash),
        )
        new_uid = cur.lastrowid
        cur.execute(
            """
            INSERT INTO point_logs (user_id, action, change_amount, balance_after, remark, created_at)
            VALUES (%s, 'welcome', 100, 100, '新用户邮箱注册奖励', NOW())
            """,
            (new_uid,),
        )
        db.commit()

        # 消费掉验证码
        if r:
            r.delete(otp_key)

        # 建立 session 自动登录
        session["user_id"] = new_uid
        session["username"] = username
        session["role"] = "user"
        session["is_admin"] = False
        session["is_superadmin"] = False
        session.permanent = True
        session.modified = True

        next_url = _safe_next_url(data.get("next") or request.args.get("next") or "/profile")
        return jsonify({
            "ok": True,
            "message": "注册成功并已自动登录",
            "user_id": new_uid,
            "username": username,
            "role": "user",
            "redirect": next_url,
        })
    finally:
        db.close()


@bp.route("/register", methods=["POST"])
@csrf.exempt
def api_register():
    """新用户注册（支持邀请码或普通注册）"""
    data = request.get_json() or {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "").strip()
    invite_code = str(data.get("invite_code") or "").strip()
    if not username or not password:
        return jsonify({"ok": False, "error": "请输入用户名和密码"}), 400
    if len(username) < 3 or len(username) > 30:
        return jsonify({"ok": False, "error": "用户名长度需在 3-30 字符之间"}), 400
    if len(password) < 6:
        return jsonify({"ok": False, "error": "密码长度至少需要 6 个字符"}), 400

    db = get_db()
    try:
        cur = db.cursor()
        # 检查用户名是否已存在
        cur.execute("SELECT id FROM users WHERE username=%s", (username,))
        if cur.fetchone():
            return jsonify({"ok": False, "error": "该用户名已被注册"}), 400

        # 如果提供了邀请码，校验邀请码
        inv_row = None
        if invite_code:
            cur.execute("SELECT id, used_by, is_active FROM invite_codes WHERE code=%s", (invite_code,))
            inv_row = cur.fetchone()
            if not inv_row or not inv_row.get("is_active") or inv_row.get("used_by"):
                return jsonify({"ok": False, "error": "邀请码无效或已被使用"}), 400

        pw_hash = hash_password(password)
        cur.execute(
            "INSERT INTO users (username, password, role, status, points, created_at, updated_at) VALUES (%s, %s, 'user', 1, 100, NOW(), NOW())",
            (username, pw_hash),
        )
        new_uid = cur.lastrowid

        if inv_row:
            cur.execute("UPDATE invite_codes SET used_by=%s, used_at=NOW(), is_active=0 WHERE id=%s", (new_uid, inv_row["id"]))

        db.commit()

        # 注册成功后自动登录
        session["user_id"] = new_uid
        session["username"] = username
        session["role"] = "user"
        session["is_admin"] = False
        session["is_superadmin"] = False
        session.permanent = True
        session.modified = True

        next_url = _safe_next_url(data.get("next") or request.args.get("next") or "/profile")
        return jsonify({
            "ok": True,
            "message": "注册成功并已自动登录",
            "user_id": new_uid,
            "username": username,
            "role": "user",
            "redirect": next_url
        })
    finally:
        db.close()
