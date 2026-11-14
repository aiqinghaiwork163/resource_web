"""Telegram / 增长 / 内测门禁子系统（自 app.py 抽离，二期模块化）。

含 TG 配置读取、引流文案 _growth_info、收藏/片单共用的内测群门禁。
依赖仅 core.db / core.cache / core.auth 与 flask、requests。
"""
import json
import os
from functools import wraps
from urllib.parse import urlparse

import hashlib
import re
import time

import requests as http_requests
from flask import current_app, jsonify, session

from core.auth import _is_staff_role, _is_superadmin_role
from core.cache import _json_default, _make_cache_key, get_redis
from core.db import _get_setting, get_db

_DEFAULT_TG_SUPERADMINS = {"1562902842"}


def _oauth_http_proxies():
    """容器直连 github.com 常超时；走本机代理（可用 HTTPS_PROXY / GITHUB_HTTP_PROXY）"""
    proxy = (
        os.environ.get("GITHUB_HTTP_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or ""
    ).strip()
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def _setting_db(key, default=None):
    """只读 settings 表（不读环境变量）"""
    try:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute("SELECT `value` FROM settings WHERE `key`=%s", (key.lower(),))
            row = cur.fetchone()
            if row and row.get("value") is not None and str(row.get("value")).strip() != "":
                return row["value"]
        finally:
            db.close()
    except Exception:
        pass
    return default


def _telegram_bot_token():
    """优先后台 settings，其次环境变量"""
    v = (_setting_db("telegram_bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    return v


def _telegram_superadmin_ids():
    ids = set(_DEFAULT_TG_SUPERADMINS)
    extra = (_setting_db("telegram_superadmin_ids") or os.environ.get("TELEGRAM_SUPERADMIN_IDS") or "").strip()
    if extra:
        for part in re.split(r"[\s,;]+", extra):
            if part:
                ids.add(part.strip())
    return ids


def _telegram_required_chat():
    """必加群：settings > env > 默认矿场群；off/0/false/none/- 关闭"""
    try:
        v = (_setting_db("telegram_required_chat") or os.environ.get("TELEGRAM_REQUIRED_CHAT") or "@heikuangchangshare").strip()
    except Exception:
        v = (os.environ.get("TELEGRAM_REQUIRED_CHAT") or "@heikuangchangshare").strip()
    if v.lower() in ("off", "0", "false", "none", "-", "disable", "disabled"):
        return ""
    if "t.me/" in v:
        v = v.rstrip("/").split("/")[-1]
    if v and not v.startswith("@") and not v.lstrip("-").isdigit():
        v = "@" + v
    return v


def _tme_url(handle: str) -> str:
    h = (handle or "").strip()
    if not h:
        return ""
    if h.startswith("http://") or h.startswith("https://"):
        return h
    return f"https://t.me/{h.lstrip('@')}"


def _telegram_search_bot() -> str:
    try:
        v = (_setting_db("telegram_search_bot") or os.environ.get("TELEGRAM_SEARCH_BOT") or "tg38haokuangchang_bot").strip()
    except Exception:
        v = (os.environ.get("TELEGRAM_SEARCH_BOT") or "tg38haokuangchang_bot").strip()
    return (v or "tg38haokuangchang_bot").lstrip("@")


def _telegram_channel() -> str:
    try:
        v = (_setting_db("telegram_channel") or os.environ.get("TELEGRAM_CHANNEL") or "@heikuangchang").strip()
    except Exception:
        v = (os.environ.get("TELEGRAM_CHANNEL") or "@heikuangchang").strip()
    if not v:
        v = "@heikuangchang"
    if v.startswith("http") or v.startswith("@"):
        return v
    return "@" + v.lstrip("@")


def _growth_info() -> dict:
    """首页/登录/收藏拦截共用的引流文案。"""
    chat = _telegram_required_chat() or "@heikuangchangshare"
    bot = _telegram_search_bot()
    channel = _telegram_channel()
    site = _public_site_url() or "https://vault.aaaaaaaa.host"
    if not site.endswith("/"):
        site = site + "/"
    group_label = chat if (chat.startswith("@") or chat.startswith("http")) else f"@{chat}"
    return {
        "title": "黑矿场资源内测：先进群",
        "group": group_label,
        "group_link": _tme_url(chat),
        "channel": channel if channel.startswith("@") else f"@{channel}",
        "channel_link": _tme_url(channel),
        "search_bot": f"@{bot}",
        "search_bot_link": _tme_url(bot),
        "search_bot_note": "发片名搜片（开发中）",
        "site": site,
        "fav_need_group": True,
        "copy": (
            "黑矿场资源内测：先进群，\n"
            f"私聊 @{bot} 发片名搜片（开发中）。\n"
            f"网站 {site}\n"
            f"频道 {channel if channel.startswith('@') else '@' + channel.lstrip('@')}"
        ),
    }


def _favorites_gate_response():
    """收藏必须登录且在必加群。放行返回 None。"""
    growth = _growth_info()
    uid = session.get("user_id")
    if not uid:
        return jsonify({
            "error": "未进群不能使用收藏，请先加入内测群",
            "join_required": True,
            "login_required": True,
            "growth": growth,
        }), 401
    ok, msg = _user_pass_internal_beta_gate(user_id=uid, role=session.get("role"))
    if not ok:
        return jsonify({
            "error": msg or "未进群不能使用收藏，请先加入内测群",
            "join_required": True,
            "growth": growth,
        }), 403
    return None


def group_required_for_favorites(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        blocked = _favorites_gate_response()
        if blocked is not None:
            return blocked
        return f(*args, **kwargs)
    return decorated


def _telegram_user_in_required_group(telegram_id) -> tuple[bool, str]:
    """校验 TG 用户是否在必加群。未配置必加群时直接放行。
    返回 (ok, detail) detail 为 status 或错误说明。
    """
    chat = _telegram_required_chat()
    if not chat:
        return True, "disabled"
    tg_id = str(telegram_id or "").strip()
    if not tg_id:
        return False, "缺少 Telegram ID"
    # 超管仍建议在群里，但允许兜底以免把自己锁死
    if tg_id in _telegram_superadmin_ids():
        return True, "superadmin"
    if not _telegram_bot_token():
        return False, "未配置 Bot Token，无法校验群成员"
    try:
        member = _telegram_api("getChatMember", {
            "chat_id": chat,
            "user_id": int(tg_id),
        })
    except Exception as e:
        err = str(e)
        current_app.logger.warning("getChatMember failed chat=%s user=%s: %s", chat, tg_id, err)
        low = err.lower()
        if "participant_id_invalid" in low or "user not found" in low:
            return False, "not_member"
        if "chat not found" in low:
            return False, "群不存在或 Bot 未入群"
        return False, f"无法校验群成员（Bot 需为群管理员）: {err}"
    status = (member or {}).get("status") or ""
    # restricted 也可能仍在群内
    if status == "restricted" and member.get("is_member") is False:
        return False, "restricted"
    if status in ("creator", "administrator", "member", "restricted"):
        return True, status
    return False, status or "not_member"


def _telegram_group_gate(telegram_id) -> tuple[bool, str]:
    """统一门禁文案"""
    ok, detail = _telegram_user_in_required_group(telegram_id)
    if ok:
        return True, ""
    chat = _telegram_required_chat() or "@heikuangchangshare"
    link = chat if chat.startswith("http") else f"https://t.me/{chat.lstrip('@')}"
    return False, f"纯内测：仅限群组成员。请先加入 {link} 后再试（当前状态: {detail}）"


def _user_pass_internal_beta_gate(user_id=None, telegram_id=None, role=None) -> tuple[bool, str]:
    """纯内测总闸：开启必加群后，已绑定 Telegram 的账号需在群内；普通邮箱/站内账号允许正常登录。"""
    if not _telegram_required_chat():
        return True, ""
    if _is_staff_role(role) or _is_superadmin_role(role):
        return True, ""
    tg_id = str(telegram_id or "").strip() or None
    has_email_or_local = False
    if user_id:
        db = get_db()
        try:
            cur = db.cursor()
            cur.execute("SELECT telegram_id, role, email, username FROM users WHERE id=%s", (user_id,))
            row = cur.fetchone() or {}
            if not tg_id:
                tg_id = row.get("telegram_id")
            if role is None:
                role = row.get("role")
            if row.get("email") or row.get("username"):
                has_email_or_local = True
        finally:
            db.close()
    if not tg_id:
        if has_email_or_local:
            return True, ""
        chat = _telegram_required_chat()
        link = chat if chat.startswith("http") else f"https://t.me/{chat.lstrip('@')}"
        return False, f"纯内测：请使用 Telegram 登录，并先加入 {link}"
    return _telegram_group_gate(tg_id)


def _telegram_api(method, payload=None, timeout=20):
    """调用 Bot API；优先直连，失败再走代理（api.telegram.org 在部分网络不稳定）"""
    token = _telegram_bot_token()
    if not token:
        raise RuntimeError("未配置 TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/{method}"
    proxies_list = [None]
    p = _oauth_http_proxies()
    if p:
        proxies_list.append(p)
    last_err = None
    for proxies in proxies_list:
        for attempt in range(2):
            try:
                r = http_requests.post(
                    url,
                    json=payload or {},
                    timeout=timeout,
                    proxies=proxies,
                )
                data = r.json() if r.content else {}
                if not data.get("ok"):
                    raise RuntimeError(data.get("description") or f"Telegram API {method} failed: {r.status_code}")
                return data.get("result")
            except Exception as e:
                last_err = e
                time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(str(last_err) if last_err else f"Telegram API {method} failed")


def _telegram_webhook_base():
    """公网基址：优先 TELEGRAM_WEBHOOK_BASE，否则从 GITHUB_REDIRECT_URI 推断"""
    base = (os.environ.get("TELEGRAM_WEBHOOK_BASE") or "").strip().rstrip("/")
    if base:
        return base
    redir = (os.environ.get("GITHUB_REDIRECT_URI") or "").strip()
    if redir:
        from urllib.parse import urlparse
        p = urlparse(redir)
        if p.scheme and p.netloc:
            return f"{p.scheme}://{p.netloc}"
    return ""


def _public_site_url():
    return (_telegram_webhook_base() or "https://vault.aaaaaaaa.host").rstrip("/")


def _ensure_telegram_id_column():
    """幂等：确保 users.telegram_id 存在"""
    db = get_db()
    try:
        cur = db.cursor()
        cur.execute("SHOW COLUMNS FROM users LIKE 'telegram_id'")
        if not cur.fetchone():
            cur.execute(
                "ALTER TABLE users ADD COLUMN telegram_id VARCHAR(64) NULL UNIQUE AFTER github_id"
            )
            db.commit()
    except Exception as e:
        current_app.logger.warning("ensure telegram_id column: %s", e)
    finally:
        db.close()


def _ensure_telegram_webhook():
    """幂等设置 webhook（Redis 标记，避免每次请求打 TG）"""
    base = _telegram_webhook_base()
    if not base or not _telegram_bot_token():
        return False, "未配置公网域名或 Bot Token"
    r = get_redis()
    cache_key = "tg_webhook:ready:v3"
    if r is not None:
        try:
            cached = r.get(cache_key)
            if isinstance(cached, bytes):
                cached = cached.decode()
            if cached == base:
                return True, "cached"
        except Exception:
            pass
    secret = _telegram_webhook_secret()
    hook = f"{base}/api/telegram/bot-webhook/{secret}"
    try:
        _telegram_api("setWebhook", {
            "url": hook,
            "allowed_updates": ["message", "inline_query"],
            "drop_pending_updates": False,
        })
        try:
            _telegram_api("setMyCommands", {
                "commands": [
                    {"command": "s", "description": "搜索资源，例：/s 流浪地球"},
                    {"command": "search", "description": "搜索资源"},
                    {"command": "help", "description": "使用说明"},
                ]
            })
        except Exception as e:
            current_app.logger.debug("setMyCommands: %s", e)
        if r is not None:
            try:
                r.delete("tg_webhook:ready")
                r.setex(cache_key, 86400, base)
            except Exception:
                pass
        current_app.logger.info("Telegram webhook set: %s", hook)
        return True, hook
    except Exception as e:
        current_app.logger.warning("setWebhook failed: %s", e)
        return False, str(e)


def _telegram_bot_username():
    """网站登录 Bot，固定 vaultdrive_bot；搜片引流用 _telegram_search_bot。"""
    v = (_setting_db("telegram_bot_username") or os.environ.get("TELEGRAM_BOT_USERNAME") or "vaultdrive_bot").strip().lstrip("@")
    return v or "vaultdrive_bot"


def _telegram_webhook_secret():
    raw = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()
    if raw:
        return raw
    # 稳定派生，避免明文 token 进 URL
    material = f"{current_app.secret_key or 'vault'}:tg-webhook"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


TG_BIND_TTL = 600  # 绑定码 10 分钟


TG_BIND_PREFIX = "tg_bind:"


def _ensure_growth_tables(cur=None):
    own = cur is None
    db = None
    if own:
        db = get_db()
        cur = db.cursor()
    try:
        cur.execute(
            """CREATE TABLE IF NOT EXISTS group_activity (
                tg_id VARCHAR(32) NOT NULL,
                day DATE NOT NULL,
                PRIMARY KEY (tg_id, day),
                INDEX idx_day (day)
            )"""
        )
        cur.execute(
            """CREATE TABLE IF NOT EXISTS group_member_snapshots (
                id INT AUTO_INCREMENT PRIMARY KEY,
                counted_at DATETIME NOT NULL,
                member_count INT NOT NULL,
                INDEX idx_counted (counted_at)
            )"""
        )
        if own:
            db.commit()
    finally:
        if own and db:
            db.close()


def _ensure_telegram_settings_keys():
    """确保后台可编辑的 TG 登录相关 settings 键存在"""
    defaults = [
        ("telegram_bot_token", "", "Telegram Login 用 Bot API Token"),
        ("telegram_bot_username", "vaultdrive_bot", "网站登录用 Bot 用户名（不含@）；搜片引流另见 telegram_search_bot"),
        ("telegram_superadmin_ids", "1562902842", "Telegram 超管 ID，逗号分隔"),
        ("telegram_required_chat", "@heikuangchangshare", "仅该群成员可登录/注册（@群用户名或 -100 数字 ID；空=不限制）"),
        ("telegram_search_bot", "tg38haokuangchang_bot", "搜片 Bot 用户名（引流展示，开发中）"),
        ("telegram_channel", "@heikuangchang", "官方频道"),
    ]
    db = get_db()
    try:
        cur = db.cursor()
        for k, v, desc in defaults:
            cur.execute("SELECT `key` FROM settings WHERE `key`=%s", (k,))
            if not cur.fetchone():
                cur.execute(
                    "INSERT INTO settings (`key`, value, description) VALUES (%s, %s, %s)",
                    (k, v, desc),
                )
        db.commit()
    except Exception as e:
        current_app.logger.warning("ensure telegram settings: %s", e)
    finally:
        db.close()


GROWTH_MEMBER_GOAL = 10000
