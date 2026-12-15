"""修复队列工作流模块：分配 → 处理 → 关闭 状态流转 + 处理时限 + 批量操作（f33 工程化）。

状态机（repair_queue.status）：
    pending（待分配）→ assigned（已分配）→ processing（处理中）→ closed（已关闭）
                                              ↘ dismissed（无需修复，挂起）

时限纪律（避免歧义单无限滞留）：
- SLA 小时数可配置（默认 48 小时，config.yaml data.repair_sla_hours）；
- 超时未关闭的单在查询时标 overdue=True 并计入超时统计；
- 关闭必须填结论（防静默关闭）；dismissed 必须填理由。

红线：状态流转只改 repair_queue 与 audit_logs 的 handler/confirm_time/conclusion，
      绝不写回任何线上系统；批量操作逐条执行并返回逐条结果（部分失败不中断）。
"""
import sqlite3
from datetime import datetime

from app.core.config import load_config
from app.core.db import init_db

# 合法状态流转表：当前状态 → 允许进入的状态集合
TRANSITIONS = {
    "pending": {"assigned", "dismissed"},        # 待分配可直接挂起（无需修复）
    "assigned": {"processing", "dismissed"},     # 已分配 → 处理中 或 挂起
    "processing": {"closed", "dismissed"},      # 处理中 → 关闭 或 挂起
    "closed": set(),                           # 终态：关闭后不可再流转（防误操作）
    "dismissed": {"assigned"},                  # 挂起可重新激活分配（误挂起救济）
}

VALID_STATUSES = set(TRANSITIONS)


def _db() -> sqlite3.Connection:
    """打开自有库连接（调用方负责关闭）。"""
    db_path = load_config().get("app", {}).get("db_path", "data/replay.db")
    init_db(db_path)
    return sqlite3.connect(db_path)


def sla_hours() -> int:
    """SLA 小时数（config.yaml data.repair_sla_hours，缺省 48）。"""
    return int(load_config().get("data", {}).get("repair_sla_hours", 48))


def _row_to_dict(row: tuple) -> dict:
    """队列行转字典（含时限计算字段）。"""
    keys = ["id", "biz_id", "reason", "status", "assigned_to", "assigned_at",
            "closed_at", "conclusion", "created_at"]
    d = dict(zip(keys, row))
    # 超时判定：未关闭（closed/dismissed 之外）且创建时间超过 SLA
    if d["status"] not in ("closed", "dismissed") and d["created_at"]:
        try:
            created = datetime.strptime(d["created_at"], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            created = None
        if created:
            elapsed_h = (datetime.now() - created).total_seconds() / 3600
            d["overdue"] = elapsed_h > sla_hours()
            d["elapsed_hours"] = round(elapsed_h, 1)
        else:
            d["overdue"] = False
            d["elapsed_hours"] = None
    else:
        d["overdue"] = False
        d["elapsed_hours"] = None
    return d


def list_queue(status: str | None = None, include_overdue: bool = False) -> list[dict]:
    """查询修复队列（可按状态过滤；超时单标记）。

    入参：status——仅返回该状态（缺省全部）；include_overdue——仅返回超时单。
    出参：队列记录数组（含 overdue/elapsed_hours 时限字段），新的在前。
    """
    conn = _db()
    try:
        if status:
            rows = conn.execute(
                "SELECT id, biz_id, reason, status, assigned_to, assigned_at, "
                "closed_at, conclusion, created_at FROM repair_queue "
                "WHERE status = ? ORDER BY id DESC", (status,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, biz_id, reason, status, assigned_to, assigned_at, "
                "closed_at, conclusion, created_at FROM repair_queue ORDER BY id DESC").fetchall()
    finally:
        conn.close()
    items = [_row_to_dict(r) for r in rows]
    if include_overdue:
        items = [i for i in items if i.get("overdue")]
    return items


def stats() -> dict:
    """队列统计（各状态计数 + 超时数 + 平均处理时长，监控页用）。"""
    conn = _db()
    try:
        rows = conn.execute("SELECT status, COUNT(*) FROM repair_queue GROUP BY status").fetchall()
        overdue_n = 0
        all_rows = conn.execute(
            "SELECT id, biz_id, reason, status, assigned_to, assigned_at, "
            "closed_at, conclusion, created_at FROM repair_queue").fetchall()
    finally:
        conn.close()
    by_status = {r[0]: r[1] for r in rows}
    items = [_row_to_dict(r) for r in all_rows]
    overdue_n = sum(1 for i in items if i.get("overdue"))
    closed_items = [i for i in items if i["status"] in ("closed", "dismissed")
                    and i["closed_at"] and i["created_at"]]
    avg_h = None
    if closed_items:
        try:
            durations = []
            for i in closed_items:
                c = datetime.strptime(i["created_at"], "%Y-%m-%d %H:%M:%S")
                e = datetime.strptime(i["closed_at"], "%Y-%m-%d %H:%M:%S")
                durations.append((e - c).total_seconds() / 3600)
            avg_h = round(sum(durations) / len(durations), 1)
        except ValueError:
            avg_h = None
    return {"total": len(items), "by_status": by_status, "overdue": overdue_n,
            "avg_close_hours": avg_h, "sla_hours": sla_hours()}


def _transition(queue_id: int, to_status: str, actor: str,
                 conclusion: str = "", extra: dict | None = None) -> dict:
    """单条状态流转（内部函数，批量操作复用）。

    入参：queue_id——队列记录 id；to_status——目标状态；actor——操作人（JWT 用户名）；
          conclusion——关闭/挂起结论或理由；extra——附加字段（如 assigned_to）。
    出参：{"ok": True, ...} 或 {"ok": False, "error", "code"}。
    失败行为：记录不存在/状态非法流转/缺结论均返回错误结构，不抛异常、不写库。
    """
    if to_status not in VALID_STATUSES:
        return {"ok": False, "error": f"非法目标状态: {to_status}", "code": 400}
    conn = _db()
    try:
        row = conn.execute("SELECT status FROM repair_queue WHERE id = ?", (queue_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": f"队列记录 {queue_id} 不存在", "code": 404}
        cur_status = row[0]
        if to_status not in TRANSITIONS.get(cur_status, set()):
            return {"ok": False,
                    "error": f"非法流转: {cur_status} → {to_status}",
                    "code": 409}
        # 关闭/挂起必须填结论或理由（防静默关闭）
        if to_status in ("closed", "dismissed") and not (conclusion or "").strip():
            return {"ok": False,
                    "error": "关闭或挂起必须填写结论/理由（防静默关闭）",
                    "code": 400}
        # 按目标状态构造 UPDATE
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if to_status == "assigned":
            assignee = (extra or {}).get("assigned_to", actor)
            conn.execute("UPDATE repair_queue SET status = ?, assigned_to = ?, assigned_at = ? "
                        "WHERE id = ?", (to_status, assignee, now, queue_id))
        elif to_status == "processing":
            conn.execute("UPDATE repair_queue SET status = ? WHERE id = ?", (to_status, queue_id))
        elif to_status == "closed":
            conn.execute("UPDATE repair_queue SET status = ?, closed_at = ?, conclusion = ? "
                        "WHERE id = ?", (to_status, now, conclusion.strip(), queue_id))
            # 同步审计留痕：把该 biz_id 的待确认留痕标记为已处理（handler 记操作人）
            biz = conn.execute("SELECT biz_id FROM repair_queue WHERE id = ?", (queue_id,)).fetchone()
            if biz:
                conn.execute("UPDATE audit_logs SET handler = ?, conclusion = ? "
                            "WHERE biz_id = ? AND conclusion = '待人工确认'",
                            (actor, f"修复队列#{queue_id}已关闭: {conclusion.strip()}", biz[0]))
        elif to_status == "dismissed":
            conn.execute("UPDATE repair_queue SET status = ?, closed_at = ?, conclusion = ? "
                        "WHERE id = ?", (to_status, now, conclusion.strip(), queue_id))
        conn.commit()
        return {"ok": True, "id": queue_id, "from": cur_status, "to": to_status,
                "actor": actor, "at": now}
    finally:
        conn.close()


def assign(queue_id: int, actor: str, assigned_to: str = "") -> dict:
    """分配：pending → assigned（默认分配给操作人自己）。"""
    return _transition(queue_id, "assigned", actor,
                       extra={"assigned_to": assigned_to or actor})


def start_processing(queue_id: int, actor: str) -> dict:
    """开始处理：assigned → processing。"""
    return _transition(queue_id, "processing", actor)


def close(queue_id: int, actor: str, conclusion: str) -> dict:
    """关闭：processing → closed（必须填结论；同步审计留痕）。"""
    return _transition(queue_id, "closed", actor, conclusion=conclusion)


def dismiss(queue_id: int, actor: str, reason: str) -> dict:
    """挂起：任意可挂起状态 → dismissed（必须填理由；可重新激活）。"""
    return _transition(queue_id, "dismissed", actor, conclusion=reason)


def batch(queue_ids: list[int], action: str, actor: str,
          conclusion: str = "", assigned_to: str = "") -> dict:
    """批量操作（逐条执行，部分失败不中断；返回逐条结果）。

    入参：queue_ids——记录 id 数组（上限 100，防超大包）；action——assign/close/dismiss；
          actor——操作人；conclusion——close/dismiss 的结论或理由；assigned_to——assign 的接手人。
    出参：{"ok": True, "total", "succeeded", "failed", "results":[逐条]}。
    失败行为：action 非法直接拒绝；单条失败记录原因继续下一条。
    """
    if not isinstance(queue_ids, list) or not queue_ids:
        return {"ok": False, "error": "queue_ids 须为非空数组", "code": 400}
    if len(queue_ids) > 100:
        return {"ok": False, "error": "批量上限 100 条", "code": 400}
    fn = {"assign": assign, "close": close, "dismiss": dismiss}.get(action)
    if fn is None:
        return {"ok": False, "error": f"非法批量动作: {action}（可选 assign/close/dismiss）", "code": 400}
    results = []
    succeeded = 0
    for qid in queue_ids:
        if action == "assign":
            r = fn(qid, actor, assigned_to)
        elif action == "close":
            r = fn(qid, actor, conclusion)
        else:
            r = fn(qid, actor, conclusion)   # dismiss 的 conclusion 即理由
        results.append({"id": qid, "ok": r["ok"],
                       "error": r.get("error", ""), "to": r.get("to", "")})
        succeeded += 1 if r["ok"] else 0
    return {"ok": True, "total": len(queue_ids), "succeeded": succeeded,
            "failed": len(queue_ids) - succeeded, "results": results, "actor": actor}