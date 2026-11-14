"""通用鉴权层（自 app.py 抽离，二期模块化）：角色判定、会话授予、admin/login 装饰器。

只依赖 flask 与 core.db；业务门禁（如收藏的内测群校验）不放这里，随所属模块走。
"""
import hashlib
import os

import bcrypt
from functools import wraps

from flask import jsonify, redirect, request, session

from core.db import get_db


REQUIRE_LOGIN = os.environ.get("REQUIRE_LOGIN", "0").strip().lower() not in (
    "0", "false", "no", "off",
)

def _norm_role(role) -> str:
    r = str(role or "").strip().lower()
    if r in ("superadmin", "super", "root"):
        return "superadmin"
    if r == "admin":
        return "admin"
    return "user"

def _is_superadmin_role(role) -> bool:
    return _norm_role(role) == "superadmin"

def _is_staff_role(role) -> bool:
    """能进后台：管理员 + 超管"""
    return _norm_role(role) in ("admin", "superadmin")

def _is_admin_role(role) -> bool:
    """普通管理员（不含超管）"""
    return _norm_role(role) == "admin"

def _grant_session(user, touch_login=True):
    role = _norm_role(user.get("role"))
    session["user_id"] = user["id"]
    session["username"] = user.get("username")
    session["role"] = role
    session["is_admin"] = _is_staff_role(role)
    session["is_superadmin"] = _is_superadmin_role(role)
    session.permanent = True
    session.modified = True
    if touch_login:
        try:
            db2 = get_db()
            try:
                db2.cursor().execute("UPDATE users SET last_login=NOW() WHERE id=%s", (user["id"],))
                db2.commit()
            finally:
                db2.close()
        except Exception:
            pass

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("is_admin"):
            if request.is_json or request.path.startswith("/api/"):
                return jsonify({"error": "未登录，请先登录后台"}), 401
            return redirect("/login")
        return f(*args, **kwargs)

    return decorated

def _safe_next_url(raw: str) -> str:
    """只允许站内相对路径，防开放重定向。"""
    u = (raw or "").strip()
    if not u.startswith("/") or u.startswith("//") or "\\" in u:
        return "/"
    if u.startswith("/login"):
        return "/"
    return u[:500]

def login_required(f):
    """路由级登录校验（可选，全局 before_request 已覆盖大部分）。"""
    @wraps(f)
    def decorated(*args, **kwargs):
        if not REQUIRE_LOGIN or session.get("user_id"):
            return f(*args, **kwargs)
        if request.is_json or request.path.startswith("/api/"):
            return jsonify({"error": "请先登录", "login_required": True}), 401
        return redirect(f"/login?next={_safe_next_url(request.path)}")
    return decorated


def hash_password(password: str) -> str:
    """使用 bcrypt 对密码进行哈希"""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


def verify_password(password: str, stored_hash: str) -> bool:
    """验证密码，兼容旧版 SHA256 哈希（迁移期）"""
    if not stored_hash:
        return False
    # 新格式：bcrypt 哈希以 $2b$ 开头
    if stored_hash.startswith('$2b$') or stored_hash.startswith('$2a$'):
        return bcrypt.checkpw(password.encode('utf-8'), stored_hash.encode('utf-8'))
    # 旧格式：SHA256 hex（64位十六进制字符串）
    if len(stored_hash) == 64 and all(c in '0123456789abcdef' for c in stored_hash.lower()):
        old_hash = hashlib.sha256(password.encode()).hexdigest()
        if old_hash == stored_hash:
            # 验证成功，自动迁移到 bcrypt
            return True
        return False
    return False


GITHUB_CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "")


GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "")


GITHUB_AUTHORIZATION_BASE_URL = "https://github.com/login/oauth/authorize"


GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"


GITHUB_API_URL = "https://api.github.com/user"


def _build_oauth_redirect_uri():
    """动态构建重定向 URI，优先环境变量，否则用当前请求 Host"""
    env_uri = os.environ.get("GITHUB_REDIRECT_URI", "")
    if env_uri:
        return env_uri
    scheme = request.scheme
    host = request.host
    return f"{scheme}://{host}/login/github/callback"
