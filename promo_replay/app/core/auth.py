"""认证与权限模块：JWT 签发/校验 + 角色权限矩阵（真实可用项目，替代演示身份硬编码）。

角色矩阵（三级，与业务职责对应）：
- operator  经办人：可触发回放、查看结果、发起人工确认申请（不能签核）
- auditor   审核人：可确认审计留痕（manual/confirm）、处理修复队列、查看审计全量
- admin     管理员：以上全部 + 用户管理、系统配置查看

红线：
- 密码只存 PBKDF2-SHA256 哈希（salt 随机），绝不落明文；
- JWT secret 从环境变量读（JWT_SECRET），不落盘不写死；
- 权限校验在服务端执行，前端角色选择不是鉴权（与 DEMO 演示身份本质区别）。
"""
import hashlib
import os
import secrets
import sqlite3
import time
from pathlib import Path

import jwt                                        # PyJWT：签发与校验

from app.core.config import load_config          # 库路径来自配置

_DEFAULT_SECRET_ENV = "JWT_SECRET"                # secret 环境变量名（config 可覆盖）
_TOKEN_TTL_HOURS = 8                               # token 有效期（一个工作班次）
_PBKDF2_ROUNDS = 260_000                          # PBKDF2 迭代轮次（OWASP 2024 建议 ≥210k）

# 角色 → 允许的操作集合（权限矩阵单一事实来源）
ROLE_PERMISSIONS = {
    "operator": {"replay:run", "replay:view", "scenario:run", "chat:use",
                 "audit:view", "queue:view", "confirm:request"},
    "auditor":  {"replay:run", "replay:view", "scenario:run", "chat:use",
                 "audit:view", "queue:view", "confirm:sign", "queue:process"},
    "admin":    {"replay:run", "replay:view", "scenario:run", "chat:use",
                 "audit:view", "queue:view", "confirm:sign", "queue:process",
                 "user:manage", "config:view"},
}

# 角色显示名（界面用）
ROLE_LABELS = {"operator": "经办人", "auditor": "审核人", "admin": "管理员"}


def _db_path() -> str:
    """认证库路径（与回放库同目录，独立文件 auth.db）。

    测试重定向：环境变量 PROMO_TEST_AUTH_DB 存在时直接使用该路径（pytest 临时库隔离用，
    生产环境不设置此变量，行为不变）。
    """
    override = os.environ.get("PROMO_TEST_AUTH_DB", "")
    if override:
        return override
    base = Path(load_config().get("app", {}).get("db_path", "data/replay.db"))
    return str(base.parent / "auth.db")


def _secret() -> bytes:
    """JWT 签名 secret：只读环境变量，缺失时拒绝启动签发（不降级为默认值）。"""
    cfg = load_config().get("auth", {}) or {}
    env_name = cfg.get("secret_env", _DEFAULT_SECRET_ENV)
    secret = os.environ.get(env_name, "")
    if not secret:
        raise RuntimeError(
            f"缺少 JWT secret：请设置环境变量 {env_name}（至少 32 字符，"
            f"生成示例：python -c \"import secrets;print(secrets.token_hex(32))\"）")
    if len(secret) < 32:
        raise RuntimeError(f"JWT secret 过短（{len(secret)} 字符），至少 32 字符")
    return secret.encode()


def init_auth_db() -> str:
    """初始化认证库与用户表（幂等）。

    出参：实际库路径。
    失败行为：目录不可写或 SQLite 报错时异常上抛。
    """
    p = Path(_db_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT NOT NULL UNIQUE,          -- 登录名
          pw_hash TEXT NOT NULL,                  -- PBKDF2 哈希（hex，含盐前缀）
          role TEXT NOT NULL,                    -- operator/auditor/admin
          active INTEGER DEFAULT 1,              -- 1 启用 0 停用
          created_at TEXT DEFAULT (datetime('now','localtime'))
        );
        CREATE TABLE IF NOT EXISTS login_logs (  -- 登录审计（谁何时登录/失败）
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username TEXT NOT NULL,
          success INTEGER NOT NULL,
          created_at TEXT DEFAULT (datetime('now','localtime'))
        );
        """)
        conn.commit()
    finally:
        conn.close()
    return str(p)


def _hash_password(password: str, salt: str | None = None) -> str:
    """PBKDF2-SHA256 哈希密码，返回 'salt$hexhash' 格式。

    入参：password——明文（仅调用栈内瞬时存在）；salt——随机盐，缺省自动生成。
    出参：'salt$hexhash' 字符串。
    """
    if salt is None:
        salt = secrets.token_hex(16)             # 16 字节随机盐
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(),
                             _PBKDF2_ROUNDS)
    return f"{salt}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    """恒定时间比较验证密码（防时序攻击）。"""
    try:
        salt, hexhash = stored.split("$", 1)
    except ValueError:
        return False                              # 存储格式损坏一律拒绝
    candidate = _hash_password(password, salt)
    return secrets.compare_digest(candidate, stored)


def create_user(username: str, password: str, role: str) -> dict:
    """创建用户（密码哈希落库）。

    入参：username——登录名；password——明文（≥8 字符）；role——三级角色之一。
    出参：{"ok": True, "username", "role"} 或 {"ok": False, "error"}。
    失败行为：重名/弱密码/非法角色返回错误结构，不抛异常。
    """
    if role not in ROLE_PERMISSIONS:
        return {"ok": False, "error": f"非法角色: {role}（可选 {list(ROLE_PERMISSIONS)}）"}
    if len(password or "") < 8:
        return {"ok": False, "error": "密码至少 8 字符"}
    if not (username or "").strip():
        return {"ok": False, "error": "用户名不能为空"}
    init_auth_db()
    conn = sqlite3.connect(_db_path())
    try:
        conn.execute("INSERT INTO users (username, pw_hash, role) VALUES (?, ?, ?)",
                     (username.strip(), _hash_password(password), role))
        conn.commit()
    except sqlite3.IntegrityError:
        return {"ok": False, "error": f"用户名已存在: {username}"}
    finally:
        conn.close()
    return {"ok": True, "username": username.strip(), "role": role,
            "role_label": ROLE_LABELS[role]}


def authenticate(username: str, password: str) -> dict:
    """验证用户密码并签发 JWT。

    入参：username/password——登录凭据。
    出参：{"ok": True, "token", "username", "role", "permissions", "expires_in_hours"}
          或 {"ok": False, "error"}（用户名不存在/密码错/已停用统一提示，不泄露存在性）。
    失败行为：登录成败均写 login_logs 审计；secret 缺失抛 RuntimeError（不静默降级）。
    """
    init_auth_db()
    conn = sqlite3.connect(_db_path())
    try:
        row = conn.execute("SELECT username, pw_hash, role, active FROM users WHERE username = ?",
                           (username.strip(),)).fetchone()
        if row is None:
            conn.execute("INSERT INTO login_logs (username, success) VALUES (?, 0)", (username,))
            conn.commit()
            return {"ok": False, "error": "用户名或密码错误"}
        uname, pw_hash, role, active = row
        if not active:
            conn.execute("INSERT INTO login_logs (username, success) VALUES (?, 0)", (username,))
            conn.commit()
            return {"ok": False, "error": "账号已停用，请联系管理员"}
        if not _verify_password(password, pw_hash):
            conn.execute("INSERT INTO login_logs (username, success) VALUES (?, 0)", (username,))
            conn.commit()
            return {"ok": False, "error": "用户名或密码错误"}
        token = issue_token(uname, role)
        conn.execute("INSERT INTO login_logs (username, success) VALUES (?, 1)", (username,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "token": token, "username": uname, "role": role,
            "role_label": ROLE_LABELS[role], "permissions": sorted(ROLE_PERMISSIONS[role]),
            "expires_in_hours": _TOKEN_TTL_HOURS}


def issue_token(username: str, role: str) -> str:
    """签发 JWT（含角色与权限快照，过期时间 _TOKEN_TTL_HOURS）。"""
    now = int(time.time())
    payload = {"sub": username, "role": role, "perms": sorted(ROLE_PERMISSIONS.get(role, [])),
               "iat": now, "exp": now + _TOKEN_TTL_HOURS * 3600}
    token = jwt.encode(payload, _secret(), algorithm="HS256")
    return str(token)                        # PyJWT 2.x 返回 PyJWT 对象（set 子类），强制转 str 供 JSON 序列化


def verify_token(token: str) -> dict:
    """校验 JWT 并返回载荷（含权限）。

    入参：token——Authorization: Bearer 后的字符串。
    出参：{"ok": True, "username", "role", "perms"} 或 {"ok": False, "error"}。
    失败行为：过期/签名错/格式错统一返回错误，不区分具体原因（防探测）。
    """
    try:
        payload = jwt.decode(token, _secret(), algorithms=["HS256"])
        role = payload.get("role", "")
        if role not in ROLE_PERMISSIONS:
            return {"ok": False, "error": "令牌角色无效"}
        return {"ok": True, "username": payload.get("sub", ""), "role": role,
                "perms": payload.get("perms", ROLE_PERMISSIONS[role])}
    except jwt.ExpiredSignatureError:
        return {"ok": False, "error": "令牌已过期，请重新登录"}
    except jwt.InvalidTokenError:
        return {"ok": False, "error": "令牌无效"}


def require_permission(token: str, permission: str) -> dict:
    """校验 token 且具备指定权限（API 依赖注入用）。

    入参：token——JWT；permission——所需权限（如 confirm:sign）。
    出参：{"ok": True, "username", "role"} 或 {"ok": False, "error", "code"}。
    失败行为：无 token/过期/权限不足均返回 401/403 语义的错误结构。
    """
    v = verify_token(token)
    if not v["ok"]:
        return {"ok": False, "error": v["error"], "code": 401}
    if permission not in v["perms"]:
        return {"ok": False,
                "error": f"角色 {ROLE_LABELS.get(v['role'], v['role'])} 无权限执行此操作（需 {permission}）",
                "code": 403}
    return {"ok": True, "username": v["username"], "role": v["role"]}


def list_users() -> list[dict]:
    """列出全部用户（admin 界面用；不含密码哈希）。"""
    init_auth_db()
    conn = sqlite3.connect(_db_path())
    try:
        rows = conn.execute("SELECT username, role, active, created_at FROM users ORDER BY id").fetchall()
    finally:
        conn.close()
    return [{"username": r[0], "role": r[1], "role_label": ROLE_LABELS.get(r[1], r[1]),
             "active": bool(r[2]), "created_at": r[3]}
            for r in rows]


def login_history(limit: int = 50) -> list[dict]:
    """登录审计查询（谁何时登录/失败；admin 审计用）。

    入参：limit——返回条数上限（默认 50，防刷屏）。
    出参：[{"username","success","created_at"}]，新的在前。
    """
    init_auth_db()
    conn = sqlite3.connect(_db_path())
    try:
        rows = conn.execute(
            "SELECT username, success, created_at FROM login_logs ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
    finally:
        conn.close()
    return [{"username": r[0], "success": bool(r[1]), "created_at": r[2]} for r in rows]


def bootstrap_admin(username: str, password: str) -> dict:
    """初始化管理员账号（仅当用户表为空时生效，防重复初始化）。

    入参：username/password——管理员凭据（密码 ≥8 字符）。
    出参：{"ok": True, ...} 或 {"ok": False, "error"}（表非空时拒绝）。
    """
    init_auth_db()
    conn = sqlite3.connect(_db_path())
    try:
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count > 0:
            return {"ok": False, "error": f"用户表已有 {count} 个用户，bootstrap 仅首次初始化可用"}
    finally:
        conn.close()
    return create_user(username, password, "admin")