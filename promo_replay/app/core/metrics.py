"""监控指标模块：回放/模型/检出率指标化（评审"可信"要求：能跑→可观测）。

指标三类：
1. 回放指标：活动数、单量、耗时、断言 A/B/C 结果（harness.runner 每次运行落一条）；
2. 模型指标：GLM4 调用成功率、平均耗时、token 用量（从 model_calls.db 聚合）；
3. 检出率指标：负应付检出率、异常单占比、转人工率（从 replay_records + audit_logs 聚合）。

红线：指标只读聚合，不写回任何业务系统；指标库独立 metrics.db，与回放库分离。
"""
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from app.core.config import load_config
from app.core.db import init_db

# 指标库 DDL（独立文件，幂等建表）
_METRICS_DDL = """
CREATE TABLE IF NOT EXISTS replay_runs (     -- 回放运行记录（每次 runner 运行落一条）
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_at TEXT DEFAULT (datetime('now','localtime')),  -- 运行时间
  activities INTEGER,                        -- 回放活动数
  carts INTEGER,                             -- 回放单量
  flagged INTEGER,                           -- 异常单数
  negative_detected INTEGER,                  -- 负应付检出数
  assert_a INTEGER, assert_b INTEGER, assert_c INTEGER,  -- 三断言结果（1 过 0 败）
  duration_ms INTEGER,                       -- 运行耗时（毫秒）
  data_dir TEXT                             -- 数据目录（样例/快照口径标记）
);
"""


def _metrics_db() -> Path:
    """指标库路径（与回放库同目录，独立文件 metrics.db）。"""
    base = Path(load_config().get("app", {}).get("db_path", "data/replay.db"))
    return base.parent / "metrics.db"


def init_metrics() -> str:
    """初始化指标库（幂等）。出参：实际库路径。"""
    p = _metrics_db()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    try:
        conn.executescript(_METRICS_DDL)
        conn.commit()
    finally:
        conn.close()
    return str(p)


def record_run(activities: int, carts: int, flagged: int, negative: int,
                a: bool, b: bool, c: bool, duration_ms: int, data_dir: str) -> None:
    """记录一次回放运行（harness.runner 调用）。

    入参：回放汇总数字 + 三断言结果 + 耗时 + 数据目录口径。
    出参：无。
    失败行为：写库失败异常上抛——指标不可静默丢失（与审计同纪律）。
    """
    init_metrics()
    conn = sqlite3.connect(str(_metrics_db()))
    try:
        conn.execute(
            "INSERT INTO replay_runs (activities, carts, flagged, negative_detected, "
            "assert_a, assert_b, assert_c, duration_ms, data_dir) VALUES (?,?,?,?,?,?,?,?,?)",
            (activities, carts, flagged, negative,
             1 if a else 0, 1 if b else 0, 1 if c else 0, duration_ms, data_dir))
        conn.commit()
    finally:
        conn.close()


def replay_trend(limit: int = 20) -> list[dict]:
    """回放运行趋势（最近 limit 次，监控页用）。"""
    init_metrics()
    conn = sqlite3.connect(str(_metrics_db()))
    try:
        rows = conn.execute(
            "SELECT run_at, activities, carts, flagged, negative_detected, "
            "assert_a, assert_b, assert_c, duration_ms, data_dir "
            "FROM replay_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    keys = ["run_at", "activities", "carts", "flagged", "negative_detected",
            "assert_a", "assert_b", "assert_c", "duration_ms", "data_dir"]
    return [dict(zip(keys, r)) for r in rows]


def model_stats(hours: int = 24) -> dict:
    """模型调用统计（近 hours 小时，从 model_calls.db 聚合）。

    入参：hours——统计窗口（小时，默认 24）。
    出参：{"total","success","success_rate","avg_latency_ms","prompt_tokens","completion_tokens","by_purpose"}。
    失败行为：日志库不存在返回全零结构（不抛异常，监控页显示"暂无数据"）。
    """
    db = Path(__file__).resolve().parents[2] / "data" / "model_calls.db"
    if not db.exists():
        return {"total": 0, "success": 0, "success_rate": None, "avg_latency_ms": None,
                "prompt_tokens": 0, "completion_tokens": 0, "by_purpose": {},
                "window_hours": hours}
    conn = sqlite3.connect(str(db))
    try:
        cutoff = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        rows = conn.execute(
            "SELECT purpose, ok, latency_ms, prompt_tokens, completion_tokens "
            "FROM model_calls WHERE created_at >= ?", (cutoff,)).fetchall()
    finally:
        conn.close()
    total = len(rows)
    success = sum(1 for r in rows if r[1] == 1)
    by_purpose: dict[str, dict] = {}
    for purpose, ok, lat, pt, ct in rows:
        p = by_purpose.setdefault(purpose, {"total": 0, "success": 0, "latency_sum": 0})
        p["total"] += 1
        p["success"] += 1 if ok == 1 else 0
        p["latency_sum"] += lat or 0
    for p in by_purpose.values():
        p["avg_latency_ms"] = round(p["latency_sum"] / p["total"]) if p["total"] else None
        p.pop("latency_sum")
    lats = [r[2] for r in rows if r[2] is not None]
    return {
        "total": total, "success": success,
        "success_rate": round(success / total, 3) if total else None,
        "avg_latency_ms": round(sum(lats) / len(lats)) if lats else None,
        "prompt_tokens": sum(r[3] or 0 for r in rows),
        "completion_tokens": sum(r[4] or 0 for r in rows),
        "by_purpose": by_purpose, "window_hours": hours,
    }


def detection_stats() -> dict:
    """检出率统计（从回放库 replay_records + audit_logs 聚合）。

    出参：{"total_carts","negative_original","negative_detected","detection_rate",
          "anomaly_carts","anomaly_rate","manual_required","manual_rate","rule_versions"}。
    失败行为：回放库无数据返回全零结构（不抛异常）。
    """
    db_path = load_config().get("app", {}).get("db_path", "data/replay.db")
    init_db(db_path)                            # 幂等确保表存在
    conn = sqlite3.connect(db_path)
    try:
        total = conn.execute("SELECT COUNT(*) FROM replay_records").fetchone()[0]
        if total == 0:
            return {"total_carts": 0, "negative_original": 0, "negative_detected": 0,
                    "detection_rate": None, "anomaly_carts": 0, "anomaly_rate": None,
                    "manual_required": 0, "manual_rate": None, "rule_versions": []}
        neg_orig = conn.execute("SELECT COUNT(*) FROM replay_records WHERE payable_original < 0").fetchone()[0]
        neg_det = conn.execute("SELECT COUNT(*) FROM replay_records WHERE negative_flag = 1").fetchone()[0]
        # 异常单占比：negative_flag 或 payable_recomputed 被截断（简化口径：negative_flag 即异常标记）
        anomaly = neg_det
        audit_n = conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        versions = [r[0] for r in conn.execute(
            "SELECT DISTINCT rule_version FROM replay_records WHERE rule_version != ''").fetchall()]
    finally:
        conn.close()
    return {
        "total_carts": total,
        "negative_original": neg_orig, "negative_detected": neg_det,
        # 检出率 = 检出数 / 历史负应付原单数（断言 C 的口径）
        "detection_rate": round(neg_det / neg_orig, 3) if neg_orig else None,
        "anomaly_carts": anomaly,
        "anomaly_rate": round(anomaly / total, 3) if total else None,
        "manual_required": audit_n,
        "manual_rate": round(audit_n / total, 3) if total else None,
        "rule_versions": versions,
    }


def overview() -> dict:
    """监控总览（三类指标聚合，监控页一次取齐）。"""
    return {"replay": {"recent_runs": replay_trend(limit=5), "trend": replay_trend(limit=20)},
            "model": model_stats(hours=24), "detection": detection_stats()}