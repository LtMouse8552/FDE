"""M4 闭环验证脚本：问题生命周期端到端（发现→分析→处理→验证，断言全链路）。

用途：一条命令跑通四段工作流的完整闭环，证明"问题从检出到复盘"全链路可运行。
闭环定义（与 streamlit 四段工作流一一对应）：
    ① 发现问题：回放复算 + 异常检出 + 归因草稿（GLM4 或规则模板降级）
    ② 分析问题：矛盾点收集 + 根因草稿 + KB 四来源核对
    ③ 处理问题：修复队列入队 + 状态流转（pending→assigned→processing→closed）+ 处理建议草稿
    ④ 验证复盘：断言 A/B/C 复验 + 检出率指标 + 复盘草稿 + 指标落库

运行：promo_replay/.venv/Scripts/python scripts/verify_lifecycle.py
退出码：全部闭环步骤通过为 0，任一步失败为 1（供 CI/脚本判断）。
红线：全程只读 + 自有库写入（修复队列/指标库/调用日志），不触碰任何线上系统。
"""
import sys
import json
import sqlite3
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 保证可 import app/harness

from app.core.config import load_config
from app.core.db import init_db
from app.replay.orchestrator import run_replay
from app.replay.snapshot_contract import validate_snapshot, sample_to_snapshot, import_snapshot
from app.rules.manual import classify_manual
from app.core import queue_workflow, metrics
from app.explain.draft import generate_draft
from harness.assertions import assert_a, assert_b, assert_c

PASS_MARK = "[PASS]"
FAIL_MARK = "[FAIL]"
results: list[tuple[str, bool, str]] = []   # (步骤名, 是否通过, 说明)


def check(step: str, passed: bool, detail: str) -> None:
    """记录并打印闭环步骤结果。"""
    results.append((step, passed, detail))
    print(f"{PASS_MARK if passed else FAIL_MARK} {step}: {detail}")


def main() -> None:
    """顺序执行四段闭环 + 横切验证（契约/登录/降级），汇总退出码。"""
    print("=" * 60)
    print("M4 闭环验证：问题生命周期端到端（发现→分析→处理→验证）")
    print("=" * 60)

    # ===== 前置：临时库隔离（不污染生产 data/） =====
    tmp = Path(tempfile.mkdtemp(prefix="lifecycle_"))
    db_path = str(tmp / "replay.db")
    init_db(db_path)
    # 重定向配置到临时库（queue_workflow/metrics 经 load_config 读库路径）
    import app.core.config as cfg_mod
    old_cache = cfg_mod._CONFIG
    cfg_mod._CONFIG = {"app": {"db_path": db_path},
                       "data": {"sample_dir": "data/sample",
                               "snapshots_dir": str(tmp / "snapshots"),
                               "repair_sla_hours": 48}}

    try:
        # ===== ① 发现问题：回放 + 检出 + 归因草稿 =====
        result = run_replay("data/sample")
        carts = [c for a in result["activities"] for c in a.get("carts", [])]
        flagged = [c for c in carts if c.get("anomalies")]
        neg = [c for c in carts if c.get("negative_flag")]
        check("① 回放复算", len(result["activities"]) >= 2 and len(carts) > 0,
              f"{len(result['activities'])} 场活动 / {len(carts)} 单 / {len(flagged)} 异常 / {len(neg)} 负应付")
        # 强制转人工判定（f44：异常单须命中四类触发之一）
        manual_hit = all(classify_manual(c) for c in flagged if c.get("manual_required"))
        check("① 强制转人工判定", manual_hit or not flagged,
              f"异常单 {len(flagged)} 个，转人工触发命中 {'全部' if manual_hit else '部分/无'}")
        # 归因草稿（GLM4 可用则真实生成，不可用降级规则模板——两者都算通过）
        d1 = generate_draft("detect", anomalies=flagged[:20],
                            baseline={"total_carts": len(carts)})
        check("① 归因草稿生成", d1["status"] in ("pending_review",) and d1["draft"].strip(),
              f"模型={d1['model']} · 状态={d1['status']} · KB来源={len(d1['kb_sources'])}份")

        # ===== ② 分析问题：快照契约 + 矛盾点 + 根因草稿 =====
        snap_check = sample_to_snapshot()
        check("② 快照契约校验", snap_check["ok"],
              f"样例符合契约（{snap_check['report']['stats']['orders']} 单，"
              f"{len(snap_check['report']['warnings'])} 警告进修复队列）")
        conflicts = ["两个部门数字口径不一致（GMV vs 毛利）", "客服说已通知但一线说没收到"]
        d2 = generate_draft("analyze", conflicts=conflicts,
                            flow_notes="活动规划→规则配置→商品报名→试算→上线审核→复盘")
        check("② 根因分析草稿", d2["status"] == "pending_review" and d2["draft"].strip(),
              f"模型={d2['model']} · 待确认项={len(d2['needs_confirm'])}个")
        # 快照导入契约链路（校验失败拦截 + 成功落盘）
        bad_snap = {"activities": [{"activity_id": "X", "rule_version": "R", "orders": [{"biz_id": "B"}]}]}
        bad_rep = validate_snapshot(bad_snap)
        check("② 非法快照拦截", not bad_rep["ok"] and len(bad_rep["errors"]) > 0,
              f"缺字段快照被拦截（{len(bad_rep['errors'])} 个错误）")

        # ===== ③ 处理问题：入队 + 状态流转 + 处理建议草稿 =====
        # 从回放结果取一个异常单入修复队列（模拟真实入队路径）
        if flagged:
            sample_cart = flagged[0]
            # 直接入队（复用 register_repair 路径，与回放编排同口径）
            from app.replay.carts import register_repair
            register_repair(sample_cart["cart_id"], f"闭环验证：{','.join(sample_cart['anomalies'])}")
        conn = sqlite3.connect(db_path)
        try:
            qrow = conn.execute("SELECT id, biz_id, status FROM repair_queue ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        check("③ 修复队列入队", qrow is not None,
              f"入队记录：{qrow[1] if qrow else '无'}（状态 {qrow[2] if qrow else '-'}）")
        # 状态流转全链路：pending→assigned→processing→closed（必填结论）
        flow_ok = True
        flow_detail = ""
        if qrow:
            qid = qrow[0]
            r1 = queue_workflow.assign(qid, "auditor-test")
            r2 = queue_workflow.start_processing(qid, "auditor-test")
            r3_fail = queue_workflow.close(qid, "auditor-test", "")   # 缺结论应失败
            r3 = queue_workflow.close(qid, "auditor-test", "闭环验证：已核实规则版本")
            flow_ok = r1["ok"] and r2["ok"] and not r3_fail["ok"] and r3["ok"]
            flow_detail = (f"assign={r1['ok']} start={r2['ok']} "
                          f"close缺结论拦截={not r3_fail['ok']} close={r3['ok']}")
        check("③ 状态流转全链路", flow_ok, flow_detail or "无队列记录可流转")
        d3 = generate_draft("resolve", queue_item={"biz_id": qrow[1] if qrow else "X",
                          "reason": "闭环验证单", "status": "closed"})
        check("③ 处理建议草稿", d3["status"] == "pending_review" and d3["draft"].strip(),
              f"模型={d3['model']} · 待确认项={len(d3['needs_confirm'])}个")

        # ===== ④ 验证复盘：断言复验 + 检出率 + 复盘草稿 + 指标落库 =====
        pa, da = assert_a(result)
        pb, db_ = assert_b(result)
        pc, dc = assert_c(result)
        check("④ 断言 A 两场回放", pa, da)
        check("④ 断言 B 8类覆盖", pb, db_)
        check("④ 断言 C 负应付为零", pc, dc)
        det = metrics.detection_stats()
        check("④ 检出率指标", det["total_carts"] > 0 and det["detection_rate"] == 1.0,
              f"单量={det['total_carts']} · 检出率={det['detection_rate']}（断言 C 口径应 1.0）")
        d4 = generate_draft("review",
                            recompute_summary={"activities": len(result["activities"]),
                                   "carts": len(carts), "flagged": len(flagged),
                                   "negative_detected": [c["cart_id"] for c in neg]},
                            assertions={"a": pa, "b": pb, "c": pc},
                            metrics={"detection_rate": det["detection_rate"]})
        check("④ 复盘草稿生成", d4["status"] == "pending_review" and d4["draft"].strip(),
              f"模型={d4['model']} · 待确认项={len(d4['needs_confirm'])}个")
        # 指标落库（回放运行记录）
        metrics.record_run(activities=len(result["activities"]), carts=len(carts),
                           flagged=len(flagged), negative=len(neg),
                           a=pa, b=pb, c=pc, duration_ms=0, data_dir="data/sample")
        trend = metrics.replay_trend(limit=3)
        check("④ 指标落库与趋势", len(trend) >= 1 and trend[0]["carts"] == len(carts),
              f"趋势记录={len(trend)} 条（最近 {trend[0]['carts'] if trend else '-'} 单）")

        # ===== 横切：登录系统 + 模型降级 =====
        from app.core import auth
        import os
        # JWT secret 缺失时：临时注入测试 secret（闭环脚本自包含，不依赖外部环境；
        # 生产部署仍须真实 JWT_SECRET，auth._secret 拒绝默认值）
        if not os.environ.get("JWT_SECRET"):
            os.environ["JWT_SECRET"] = "lifecycle-test-secret-" + "0" * 40   # 64 字符满足 ≥32
            _injected_secret = True
        else:
            _injected_secret = False
        auth.init_auth_db()
        # 临时认证库隔离（避免污染生产 auth.db）
        old_auth_env = None
        import os
        if "PROMO_TEST_AUTH_DB" in os.environ:
            old_auth_env = os.environ["PROMO_TEST_AUTH_DB"]
        os.environ["PROMO_TEST_AUTH_DB"] = str(tmp / "auth.db")
        try:
            bs = auth.bootstrap_admin("lc-admin", "lc-admin123")
            lg = auth.authenticate("lc-admin", "lc-admin123")
            vf = auth.verify_token(lg["token"]) if lg["ok"] else {"ok": False}
            pm = auth.require_permission(lg["token"], "queue:process") if lg["ok"] else {"ok": False}
            check("横切 登录系统", bs["ok"] and lg["ok"] and vf["ok"] and pm["ok"],
                  f"bootstrap+登录+token校验+权限（role={lg.get('role')}）")
            # operator 只读验证
            auth.create_user("lc-op", "lc-op12345", "operator")
            lg2 = auth.authenticate("lc-op", "lc-op12345")
            pm2 = auth.require_permission(lg2["token"], "queue:process") if lg2["ok"] else {"ok": True}
            check("横切 角色路由（operator 只读）", not pm2["ok"],
                  "operator 无 queue:process（403 正确）" if not pm2["ok"] else "operator 竟有签核权（错误）")
        finally:
            if old_auth_env is None:
                os.environ.pop("PROMO_TEST_AUTH_DB", None)
            else:
                os.environ["PROMO_TEST_AUTH_DB"] = old_auth_env
        # 模型降级：draft.py 无数据路径走规则模板（不依赖模型可用性）
        d_empty = generate_draft("detect", anomalies=[])
        check("横切 模型降级（规则模板）", d_empty["model"] == "rule-template" and d_empty["status"] == "pending_review",
              "无异常时走规则模板草稿（不编造、待人工确认）")

    finally:
        cfg_mod._CONFIG = old_cache               # 恢复配置缓存（防污染后续）

    # ===== 汇总 =====
    passed = sum(1 for _, p, _ in results if p)
    total = len(results)
    print("=" * 60)
    print(f"闭环验证汇总：{passed}/{total} 步骤通过")
    failed = [s for s, p, _ in results if not p]
    if failed:
        print(f"{FAIL_MARK} 未通过步骤：{'、'.join(failed)}")
        sys.exit(1)
    print(f"{PASS_MARK} 问题生命周期闭环全链路验证通过（发现→分析→处理→验证 + 横切）")
    sys.exit(0)


if __name__ == "__main__":
    main()