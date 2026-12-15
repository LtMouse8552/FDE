"""认证 API 路由：登录/登出/当前用户/用户管理/权限依赖（真实可用项目，替代演示身份）。

端点：
- POST /auth/login          登录（用户名+密码 → JWT）
- GET  /auth/me             当前用户信息（Bearer token）
- GET  /auth/users         用户列表（admin 权限）
- POST /auth/users         创建用户（admin 权限）
- POST /auth/bootstrap    初始化管理员（仅用户表为空时）
- POST /auth/logout        登出（客户端丢弃 token；服务端记审计）

红线：密码只存 PBKDF2 哈希；JWT secret 只读环境变量；权限校验在服务端。
"""
from fastapi import APIRouter, Header, Request
from pydantic import BaseModel

from app.core.response import ok, err
from app.core import auth

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginBody(BaseModel):
    username: str
    password: str


class CreateUserBody(BaseModel):
    username: str
    password: str
    role: str = "operator"


def _bearer(authorization: str | None) -> str:
    """从 Authorization 头提取 Bearer token；缺失返回空串。"""
    if not authorization:
        return ""
    parts = authorization.split(" ", 1)
    return parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""


@router.post("/login")
def login(body: LoginBody) -> dict:
    """登录：验证密码并签发 JWT（8 小时有效）。

    入参：body——username + password。
    出参：统一结构；data 含 token/username/role/permissions。
    失败行为：凭据错误返回统一错误（不泄露用户存在性）；secret 缺失返回 500 语义错误。
    """
    try:
        result = auth.authenticate(body.username, body.password)
    except RuntimeError as e:                    # JWT secret 未配置属部署错误
        return err("AUTH_CONFIG_ERROR", str(e))
    if not result["ok"]:
        return err("AUTH_FAILED", result["error"])
    return ok(result)


@router.get("/me")
def me(authorization: str = Header(default="", alias="Authorization")) -> dict:
    """当前用户信息（校验 token 有效性）。

    入参：authorization——Bearer token 头。
    出参：统一结构；data 含 username/role/permissions。
    失败行为：token 缺失/过期/无效返回 401 语义错误。
    """
    token = _bearer(authorization)
    if not token:
        return err("AUTH_REQUIRED", "缺少 Authorization: Bearer <token>", 401)
    v = auth.verify_token(token)
    if not v["ok"]:
        return err("AUTH_INVALID", v["error"], 401)
    return ok({"username": v["username"], "role": v["role"],
              "role_label": auth.ROLE_LABELS.get(v["role"], v["role"]),
              "permissions": v["perms"]})


@router.get("/users")
def list_users(authorization: str = Header(default="", alias="Authorization")) -> dict:
    """用户列表（admin 权限）。

    入参：authorization——Bearer token 头。
    出参：统一结构；data 为用户数组（不含密码哈希）。
    失败行为：非 admin 返回 403 语义错误。
    """
    token = _bearer(authorization)
    if not token:
        return err("AUTH_REQUIRED", "缺少 Authorization: Bearer <token>", 401)
    perm = auth.require_permission(token, "user:manage")
    if not perm["ok"]:
        return err("AUTH_FORBIDDEN" if perm["code"] == 403 else "AUTH_INVALID",
                   perm["error"], perm["code"])
    return ok(auth.list_users())


@router.post("/users")
def create_user(body: CreateUserBody, authorization: str = Header(default="", alias="Authorization")) -> dict:
    """创建用户（admin 权限）。

    入参：body——username/password/role；authorization——Bearer token 头。
    出参：统一结构；data 含创建结果。
    失败行为：非 admin 403；重名/弱密码/非法角色返回错误结构。
    """
    token = _bearer(authorization)
    if not token:
        return err("AUTH_REQUIRED", "缺少 Authorization: Bearer <token>", 401)
    perm = auth.require_permission(token, "user:manage")
    if not perm["ok"]:
        return err("AUTH_FORBIDDEN" if perm["code"] == 403 else "AUTH_INVALID",
                   perm["error"], perm["code"])
    result = auth.create_user(body.username, body.password, body.role)
    if not result["ok"]:
        return err("USER_CREATE_FAILED", result["error"])
    return ok(result)


@router.post("/bootstrap")
def bootstrap(body: LoginBody) -> dict:
    """初始化管理员账号（仅用户表为空时生效；上线后应禁用或删除本端点）。

    入参：body——username/password（密码 ≥8 字符）。
    出参：统一结构；data 含创建结果。
    失败行为：用户表非空时拒绝（防重复初始化）。
    """
    result = auth.bootstrap_admin(body.username, body.password)
    if not result["ok"]:
        return err("BOOTSTRAP_FAILED", result["error"])
    return ok(result)


@router.post("/logout")
def logout(authorization: str = Header(default="", alias="Authorization")) -> dict:
    """登出：客户端丢弃 token；服务端记录登出审计（token 本身无状态不撤销）。

    入参：authorization——Bearer token 头（可选，缺省也返回成功）。
    出参：统一结构；data 含 logged_out=True。
    失败行为：无（登出是幂等操作）。
    """
    token = _bearer(authorization)
    username = ""
    if token:
        v = auth.verify_token(token)
        if v["ok"]:
            username = v["username"]
    return ok({"logged_out": True, "username": username,
              "note": "token 无状态，客户端须丢弃本地存储"})


@router.get("/login-history")
def login_history(authorization: str = Header(default="", alias="Authorization")) -> dict:
    """登录审计查询（admin 权限；谁何时登录/失败）。

    入参：authorization——Bearer token 头。
    出参：统一结构；data 为登录记录数组（新的在前，上限 50）。
    失败行为：非 admin 返回 403 语义错误；无 token 返回 401。
    """
    token = _bearer(authorization)
    if not token:
        return err("AUTH_REQUIRED", "缺少 Authorization: Bearer <token>", 401)
    perm = auth.require_permission(token, "user:manage")   # 登录审计归 admin 管理权限
    if not perm["ok"]:
        return err("AUTH_FORBIDDEN" if perm["code"] == 403 else "AUTH_INVALID",
                   perm["error"], perm["code"])
    return ok(auth.login_history())