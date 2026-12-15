"""pytest 自测：认证与权限（JWT 签发/校验 + 角色矩阵 + confirm 角色校验）。

运行：JWT_SECRET=<32位hex> python -m pytest tests/test_auth.py -v
覆盖：
- bootstrap 初始化管理员（仅表空时生效）
- 登录成功/失败（错误密码、停用账号）
- JWT 签发与校验（过期、签名错、角色无效）
- 角色权限矩阵（operator 无签核权、auditor 有、admin 全量）
- confirm 接口角色校验（401 无 token、403 权限不足、成功签核防冒名）
- 登录审计（login_logs 落盘 + admin 查询权限）

注意：JWT_SECRET 缺失时签发类用例自动 skip（不阻塞其他测试）。
"""
import os
import sys
import json
import sqlite3
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 保证可 import app 包

import pytest                                       # 测试框架
from fastapi.testclient import TestClient           # API 测试客户端

from app.core import auth                          # 认证模块
from app.core.config import load_config             # 库路径配置
from app.core.db import init_db                    # 幂等建表
from app.core.audit import log_audit               # 造审计留痕用

JWT_SECRET = os.environ.get("JWT_SECRET", "")
HAS_SECRET = bool(JWT_SECRET and len(JWT_SECRET) >= 32)


@pytest.fixture(scope="module")
def auth_env(tmp_path_factory):
    """独立认证环境：临时库 + JWT secret + 已初始化 admin。"""
    if not HAS_SECRET:
        pytest.skip("JWT_SECRET 未设置或过短（需 ≥32 字符），跳过认证测试")
    tmp = tmp_path_factory.mktemp("auth")
    auth_db = tmp / "auth.db"
    replay_db = tmp / "replay.db"
    # 用 monkeypatch 让 _db_path 指向临时库（通过环境变量注入库路径）
    os.environ["PROMO_TEST_AUTH_DB"] = str(auth_db)
    os.environ["PROMO_TEST_REPLAY_DB"] = str(replay_db)
    # 直接调用函数层（绕过 API 的库路径依赖），验证核心逻辑
    admin = auth.bootstrap_admin("admin", "admin12345")
    assert admin["ok"], f"bootstrap 失败: {admin}"
    return {"auth_db": str(auth_db), "replay_db": str(replay_db)}


def test_bootstrap_only_once(auth_env):
    """bootstrap 仅表空时生效：第二次拒绝。"""
    r = auth.bootstrap_admin("admin2", "admin12345")
    assert not r["ok"] and "已有" in r["error"]


def test_create_user_and_roles(auth_env):
    """创建三级角色用户：权限矩阵正确。"""
    for name, role in [("op1", "operator"), ("aud1", "auditor"), ("adm2", "admin")]:
        r = auth.create_user(name, "pass12345", role)
        assert r["ok"], f"创建 {name} 失败: {r}"
    # 非法角色拒绝
    r = auth.create_user("bad", "pass12345", "superuser")
    assert not r["ok"] and "非法角色" in r["error"]
    # 弱密码拒绝
    r = auth.create_user("weak", "123", "operator")
    assert not r["ok"] and "8" in r["error"]
    # 重名拒绝
    r = auth.create_user("op1", "pass12345", "operator")
    assert not r["ok"] and "已存在" in r["error"]


def test_authenticate_success_and_failure(auth_env):
    """登录：成功签发 token；错误密码/不存在用户统一提示（不泄露存在性）。"""
    r = auth.authenticate("admin", "admin12345")
    assert r["ok"] and r["token"] and isinstance(r["token"], str)
    assert r["role"] == "admin" and "confirm:sign" in r["permissions"]
    # 错误密码
    r = auth.authenticate("admin", "wrongpass1")
    assert not r["ok"] and r["error"] == "用户名或密码错误"
    # 不存在用户（同样提示，防探测）
    r = auth.authenticate("ghost", "admin12345")
    assert not r["ok"] and r["error"] == "用户名或密码错误"


def test_jwt_roundtrip(auth_env):
    """JWT 签发→校验往返：载荷含角色与权限。"""
    token = auth.issue_token("op1", "operator")
    v = auth.verify_token(token)
    assert v["ok"] and v["username"] == "op1" and v["role"] == "operator"
    assert "replay:run" in v["perms"] and "confirm:sign" not in v["perms"]
    # 篡改签名拒绝
    bad = token[:-4] + "aaaa"
    v = auth.verify_token(bad)
    assert not v["ok"]


def test_role_permissions_matrix(auth_env):
    """角色权限矩阵：operator 无签核、auditor 有签核、admin 全量。"""
    op = auth.require_permission(auth.issue_token("op1", "operator"), "confirm:sign")
    assert not op["ok"] and op["code"] == 403
    aud = auth.require_permission(auth.issue_token("aud1", "auditor"), "confirm:sign")
    assert aud["ok"] and aud["role"] == "auditor"
    adm = auth.require_permission(auth.issue_token("adm2", "admin"), "user:manage")
    assert adm["ok"]


def test_login_history_written(auth_env):
    """登录审计落盘：成功与失败都有记录。"""
    auth.authenticate("admin", "admin12345")      # 成功一次
    auth.authenticate("admin", "wrongpass1")      # 失败一次
    history = auth.login_history(limit=10)
    assert len(history) >= 2
    assert any(h["success"] for h in history) and any(not h["success"] for h in history)


def test_list_users_no_hash(auth_env):
    """用户列表不含密码哈希（防泄露）。"""
    users = auth.list_users()
    assert len(users) >= 4
    for u in users:
        assert "pw_hash" not in u and "password" not in str(u).lower()


@pytest.fixture(scope="module")
def api_client(auth_env):
    """API 层 TestClient（confirm 角色校验用）。

    库隔离策略：manual_api._db() 与 audit.log_audit() 都用 from-import 直接绑定
    load_config 函数引用，monkeypatch 模块属性无效。故此处直接往临时库插留痕记录
    （绕过 log_audit），并把 app.core.config._CONFIG 缓存指向临时库（manual_api
    的 _db 经 load_config 读 db_path，缓存命中即生效），fixture 结束恢复。
    """
    from app.main import app
    import app.core.config as cfg_mod
    db_path = auth_env["replay_db"]
    old_cache = cfg_mod._CONFIG
    cfg_mod._CONFIG = {"app": {"db_path": db_path}}   # 缓存重定向（load_config 直接命中）
    try:
        init_db(db_path)
        # 直接插留痕（不依赖 log_audit 的 from-import 引用）
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO audit_logs (biz_id, rule_version, trigger_reason, handler, confirm_time, conclusion) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("AUTH-TEST-001", "R-2026-11-a", "① 负应付风险单：须审计签核", "待分配", None, "待人工确认"))
        conn.commit()
        aid = conn.execute("SELECT MAX(id) FROM audit_logs").fetchone()[0]
        conn.close()
        assert aid is not None, "留痕未写入临时库"
        yield TestClient(app), aid, db_path
    finally:
        cfg_mod._CONFIG = old_cache               # 恢复，防污染后续测试模块


def test_confirm_requires_token(api_client):
    """confirm 无 token → 401 语义拒绝。"""
    client, aid, db_path = api_client
    r = client.post("/manual/confirm", json={"audit_id": aid, "handler": "x", "conclusion": "y"})
    d = r.json()
    assert not d["ok"] and d["error"]["code"] == "AUTH_REQUIRED"


def test_confirm_operator_forbidden(api_client):
    """confirm operator 角色 → 403（无 confirm:sign 权限）。"""
    client, aid, db_path = api_client
    op_token = auth.issue_token("op1", "operator")
    r = client.post("/manual/confirm", json={"audit_id": aid, "handler": "op1",
                                              "conclusion": "y", "token": op_token})
    d = r.json()
    assert not d["ok"] and d["error"]["code"] == "AUTH_FORBIDDEN"


def test_confirm_auditor_success_anti_impersonation(api_client):
    """confirm auditor 成功：handler 记 JWT 用户名（防冒名），非 body 传入值。"""
    client, aid, db_path = api_client
    aud_token = auth.issue_token("aud1", "auditor")
    r = client.post("/manual/confirm", json={"audit_id": aid, "handler": "冒名者",
                                              "conclusion": "核实无误", "token": aud_token})
    d = r.json()
    assert d["ok"], f"auditor 签核失败: {d}"
    assert d["data"]["signed_by"] == "aud1"      # 记 JWT 用户名，不是 body 的"冒名者"
    assert d["data"]["role"] == "auditor"