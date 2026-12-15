"""人工兜底接口：审计留痕查询（f45）/ 修复队列查询（f33）/ 授权人确认回填（f40/f44）。

红线说明：确认动作只能由授权人执行；系统只提供依据与待确认记录，不代替签核（f22/f40）。
"""
from fastapi import APIRouter, Header  # 路由 + 请求头（confirm 角色校验用）
from pydantic import BaseModel    # 请求体模型
import sqlite3                    # 标准库驱动
from app.core.response import ok, err  # 统一返回结构（err 供认证失败用）
from app.core.config import load_config  # 库路径来自配置
from app.core.db import init_db   # 幂等建表

router = APIRouter()              # 路由实例


def _bearer(authorization: str | None) -> str:
    """从 Authorization 头提取 Bearer token；缺失返回空串（confirm 角色校验用）。"""
    if not authorization:
        return ""
    parts = authorization.split(" ", 1)
    return parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""


def _extract_token(body_token: str, authorization: str) -> tuple[str, str]:
    """统一提取 JWT：头优先、body 兜底。

    入参：body_token——请求体 token；authorization——Authorization 头原文。
    出参：(token, source)；token 为空串表示未提供。source 标记来源（header/body/none，审计用）。
    失败行为：非法头格式（非 Bearer 前缀）视为未提供，不抛异常。
    """
    hdr = _bearer(authorization)
    if hdr:
        return hdr, "header"
    if body_token:
        return body_token, "body"
    return "", "none"


def _db() -> sqlite3.Connection:  # 内部：打开自有库连接
    """打开自有 SQLite 连接（调用方负责关闭）。出参：连接对象；无失败分支（异常上抛）。"""
    db_path = load_config().get("app", {}).get("db_path", "data/replay.db")  # 库路径
    init_db(db_path)               # 幂等确保表存在
    return sqlite3.connect(db_path)  # 返回连接


@router.get("/manual/audit")      # 审计留痕查询
def list_audit() -> dict:
    """返回全部审计留痕（六要素）。出参：统一结构；无失败分支（异常上抛由框架兜底）。"""
    conn = _db()                   # 打开连接
    try:                           # 确保关闭
        rows = conn.execute(       # 读取六要素
            "SELECT id, biz_id, rule_version, trigger_reason, handler, confirm_time, conclusion "
            "FROM audit_logs ORDER BY id DESC").fetchall()  # 新的在前
    finally:                       # 释放连接
        conn.close()
    keys = ["id", "biz_id", "rule_version", "trigger_reason", "handler", "confirm_time", "conclusion"]  # 列名
    return ok([dict(zip(keys, r)) for r in rows])  # 统一结构返回


@router.get("/manual/queue")      # 修复队列查询
def list_queue() -> dict:
    """返回人工修复队列（f33：歧义/脏数据只进队列不进样本）。"""
    conn = _db()                   # 打开连接
    try:                           # 确保关闭
        rows = conn.execute("SELECT id, biz_id, reason, status, created_at FROM repair_queue ORDER BY id DESC").fetchall()  # 全量
    finally:                       # 释放连接
        conn.close()
    keys = ["id", "biz_id", "reason", "status", "created_at"]  # 列名
    return ok([dict(zip(keys, r)) for r in rows])  # 统一结构返回


class ConfirmBody(BaseModel):     # 确认请求体
    audit_id: int                  # 留痕记录 id
    handler: str                   # 接手人（授权人）
    conclusion: str                # 结论
    token: str = ""                # JWT（角色校验：仅 auditor/admin 可签核，f40）


@router.post("/manual/confirm")   # 授权人确认
def confirm(body: ConfirmBody, authorization: str = Header(default="", alias="Authorization")) -> dict:
    """授权人回填接手人/确认时间/结论，完成六要素（f45）。

    入参：body——留痕 id + 接手人 + 结论 + token（JWT，也可走 Authorization 头）；
          authorization——Bearer token 头（与 body.token 二选一，头优先）。
    出参：统一结构；确认时间由服务端写入本地时间。
    失败行为：token 缺失/无效/角色不足（需 confirm:sign，即 auditor/admin）返回统一错误结构；
            留痕不存在返回 AUDIT_NOT_FOUND。红线：确认只能由有签核权的人执行（f40）。
    """
    from app.core import auth                    # 延迟导入避免循环依赖
    token = body.token or _bearer(authorization)  # 头优先，body 兜底
    if not token:
        return err("AUTH_REQUIRED", "缺少 JWT（Authorization 头或 body.token）", 401)
    perm = auth.require_permission(token, "confirm:sign")  # 角色校验：需签核权
    if not perm["ok"]:
        return err("AUTH_FORBIDDEN" if perm["code"] == 403 else "AUTH_INVALID",
                   perm["error"], perm["code"])
    conn = _db()                   # 打开连接
    try:                           # 确保关闭
        cur = conn.execute(        # 回填三要素（确认时间取服务端时间；接手人记 JWT 用户名，防冒名）
            "UPDATE audit_logs SET handler = ?, confirm_time = datetime('now','localtime'), conclusion = ? "
            "WHERE id = ?", (perm["username"], body.conclusion, body.audit_id))  # 参数化防注入
        conn.commit()              # 提交
        if cur.rowcount == 0:      # 留痕不存在
            return err("AUDIT_NOT_FOUND", f"留痕 {body.audit_id} 不存在")  # 明确错误码
    finally:                       # 释放连接
        conn.close()
    return ok({"audit_id": body.audit_id, "confirmed": True,
              "signed_by": perm["username"], "role": perm["role"]})  # 返回确认结果（含签核人）


# ===== 修复队列工作流（f33 工程化：分配→处理→关闭 + SLA 时限 + 批量） =====

class QueueActionBody(BaseModel):  # 队列操作请求体
    queue_id: int                  # 队列记录 id
    token: str = ""                # JWT（角色校验：需 queue:process，即 auditor/admin）
    assigned_to: str = ""         # assign 的接手人（缺省分配给操作人自己）
    conclusion: str = ""          # close 的结论 / dismiss 的理由（必填其一）


class BatchBody(BaseModel):        # 批量操作请求体
    queue_ids: list[int]          # 记录 id 数组（上限 100）
    action: str                   # assign/close/dismiss
    token: str = ""                # JWT（需 queue:process）
    assigned_to: str = ""         # assign 的接手人
    conclusion: str = ""          # close/dismiss 的结论或理由


def _queue_perm(body_token: str, authorization: str) -> dict:
    """队列操作的权限校验：统一返回含 ok/code 的结构。

    出参：{"ok": True, "username", "role"} 或 {"ok": False, "error", "code"}。
    失败行为：无 token 返回 401；token 无效/过期返回 401（与 confirm 同口径）；
            权限不足返回 403。
    """
    from app.core import auth
    token, _src = _extract_token(body_token, authorization)   # 头优先，body 兜底
    if not token:
        return {"ok": False, "error": "缺少 JWT（Authorization 头或 body.token）", "code": 401}
    perm = auth.require_permission(token, "queue:process")   # 需处理权（auditor/admin）
    if not perm["ok"] and perm["code"] == 401:
        # 无效/过期 token 统一归 401（require_permission 对无效 token 也标 401，此处保持口径一致）
        return {"ok": False, "error": perm["error"], "code": 401}
    return perm


def _queue_err(perm: dict) -> dict | None:
    """权限失败转统一错误结构；通过返回 None。

    口径：403 → AUTH_FORBIDDEN；401 分两种——"缺少 JWT" 归 AUTH_REQUIRED，
    "无效/过期" 归 AUTH_INVALID（调用方可据此区分未登录与令牌失效）。
    """
    if perm["ok"]:
        return None
    if perm["code"] == 403:
        code = "AUTH_FORBIDDEN"
    elif "缺少" in perm["error"]:
        code = "AUTH_REQUIRED"          # 未提供 token
    else:
        code = "AUTH_INVALID"           # token 无效/过期/角色无效
    return err(code, perm["error"], perm["code"])


@router.get("/manual/queue/stats")  # 队列统计（监控页用）
def queue_stats() -> dict:
    """返回队列统计：各状态计数 + 超时数 + 平均处理时长 + SLA。

    出参：统一结构；data 含 total/by_status/overdue/avg_close_hours/sla_hours。
    失败行为：无（只读统计，异常上抛由框架兜底）。
    """
    from app.core import queue_workflow
    return ok(queue_workflow.stats())


@router.post("/manual/queue/assign")   # 分配：pending → assigned
def queue_assign(body: QueueActionBody, authorization: str = Header(default="", alias="Authorization")) -> dict:
    """分配队列记录给接手人（需 queue:process 权限）。

    入参：body——queue_id + token + assigned_to（缺省分配给操作人）；authorization——Bearer 头。
    出参：统一结构；data 含流转结果（from/to/actor）。
    失败行为：无 token 401；权限不足 403；记录不存在 404；非法流转 409。
    """
    from app.core import queue_workflow
    perm = _queue_perm(body.token, authorization)
    e = _queue_err(perm)
    if e:
        return e
    r = queue_workflow.assign(body.queue_id, perm["username"], body.assigned_to)
    if not r["ok"]:
        return err("QUEUE_TRANSITION_FAILED", r["error"], r.get("code", 400))
    return ok(r)


@router.post("/manual/queue/start")   # 开始处理：assigned → processing
def queue_start(body: QueueActionBody, authorization: str = Header(default="", alias="Authorization")) -> dict:
    """开始处理队列记录（需 queue:process 权限）。

    入参：body——queue_id + token；authorization——Bearer 头。
    出参：统一结构；data 含流转结果。
    失败行为：同 queue_assign。
    """
    from app.core import queue_workflow
    perm = _queue_perm(body.token, authorization)
    e = _queue_err(perm)
    if e:
        return e
    r = queue_workflow.start_processing(body.queue_id, perm["username"])
    if not r["ok"]:
        return err("QUEUE_TRANSITION_FAILED", r["error"], r.get("code", 400))
    return ok(r)


@router.post("/manual/queue/close")   # 关闭：processing → closed（必须填结论）
def queue_close(body: QueueActionBody, authorization: str = Header(default="", alias="Authorization")) -> dict:
    """关闭队列记录（需 queue:process 权限；结论必填，防静默关闭）。

    入参：body——queue_id + token + conclusion；authorization——Bearer 头。
    出参：统一结构；data 含流转结果；同步审计留痕 handler/conclusion。
    失败行为：同 queue_assign；结论为空 400。
    """
    from app.core import queue_workflow
    perm = _queue_perm(body.token, authorization)
    e = _queue_err(perm)
    if e:
        return e
    r = queue_workflow.close(body.queue_id, perm["username"], body.conclusion)
    if not r["ok"]:
        return err("QUEUE_TRANSITION_FAILED", r["error"], r.get("code", 400))
    return ok(r)


@router.post("/manual/queue/dismiss")   # 挂起：可挂起状态 → dismissed（必须填理由）
def queue_dismiss(body: QueueActionBody, authorization: str = Header(default="", alias="Authorization")) -> dict:
    """挂起队列记录（需 queue:process 权限；理由必填；可重新激活）。

    入参：body——queue_id + token + conclusion（作理由）；authorization——Bearer 头。
    出参：统一结构；data 含流转结果。
    失败行为：同 queue_close。
    """
    from app.core import queue_workflow
    perm = _queue_perm(body.token, authorization)
    e = _queue_err(perm)
    if e:
        return e
    r = queue_workflow.dismiss(body.queue_id, perm["username"], body.conclusion)
    if not r["ok"]:
        return err("QUEUE_TRANSITION_FAILED", r["error"], r.get("code", 400))
    return ok(r)


@router.post("/manual/queue/batch")   # 批量操作（逐条执行，部分失败不中断）
def queue_batch(body: BatchBody, authorization: str = Header(default="", alias="Authorization")) -> dict:
    """批量分配/关闭/挂起（需 queue:process 权限；上限 100 条）。

    入参：body——queue_ids + action + token + assigned_to + conclusion；authorization——Bearer 头。
    出参：统一结构；data 含 total/succeeded/failed/results（逐条）。
    失败行为：无 token 401；权限不足 403；action 非法或超量 400。
    """
    from app.core import queue_workflow
    perm = _queue_perm(body.token, authorization)
    e = _queue_err(perm)
    if e:
        return e
    r = queue_workflow.batch(body.queue_ids, body.action, perm["username"],
                             body.conclusion, body.assigned_to)
    if not r["ok"]:
        return err("QUEUE_BATCH_FAILED", r["error"], r.get("code", 400))
    return ok(r)
