"""Streamlit 演示界面：促销规则与活动复盘 · 业务核对助手（部署决策：streamlit）。

定位：替代平台 DEMO 的 index.html，直接调用本地引擎（回放/复算/场景状态机/GLM4），
展示六场景核对、异常清单与解释（含模型层输出）、审计留痕与修复队列。

红线：本界面只读核对与人工交接展示；不执行任何写回线上动作，模型输出仅作解释辅助。

运行：streamlit run streamlit_app.py（端口 8501）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证可 import app 包

import streamlit as st                            # 界面框架（部署指定）

from app.core.config import load_config           # 配置
from app.replay.orchestrator import run_replay    # 回放编排（含复算与 GLM4 辅助）
from app.explain.narrator import explain_activity # 解释生成（KB + GLM4）
from app.explain.model_client import health        # 模型服务健康检查
from app.scenarios import SCENARIOS, run_scenario, evaluate_scenarios  # 场景状态机
import sqlite3                                     # 审计/队列查询

st.set_page_config(page_title="促销规则与活动复盘 · 业务核对助手", page_icon="促",
                   layout="wide")

# 状态色映射（与平台 DEMO 六状态对齐）
STATUS_LABEL = {"review": "待人工复核", "needs-info": "资料不足", "manual": "版本冲突转人工",
                "blocked": "已拦截", "degraded": "来源不可用"}


@st.cache_data(show_spinner=False)
def load_replay():
    """缓存回放结果（样例数据不变时不重跑）。"""
    data_dir = load_config().get("data", {}).get("sample_dir", "data/sample")
    return run_replay(data_dir)


@st.cache_data(show_spinner=False)
def load_audit():
    """读取审计留痕与修复队列（每次刷新页面重读，不缓存）。"""
    db_path = load_config().get("app", {}).get("db_path", "data/replay.db")
    conn = sqlite3.connect(db_path)
    try:
        audit = conn.execute(
            "SELECT id, biz_id, rule_version, trigger_reason, handler, confirm_time, conclusion "
            "FROM audit_logs ORDER BY id DESC").fetchall()
        queue = conn.execute(
            "SELECT id, biz_id, reason, status, assigned_to, assigned_at, "
            "closed_at, conclusion, created_at FROM repair_queue ORDER BY id DESC").fetchall()
    finally:
        conn.close()
    return audit, queue


st.title("促销规则与活动复盘 · 业务核对助手")
st.caption("星澜电商 · 只读核对与人工交接 · 合成训练样本，不代表真实授权或客户验收")

# 模型服务状态条
mh = health()
if mh["ok"]:
    st.success(f"模型服务可用：{mh['model']}（{mh['base_url']}）· 真实 GLM4 调用已启用")
else:
    st.warning(f"模型服务不可用（{mh['error']}）· 解释降级为 KB 依据 + 模板，不影响复算")

tab_replay, tab_scenarios, tab_eval, tab_audit, tab_metrics = st.tabs(
    ["回放与解释", "场景核对演示", "评估断言", "审计与修复队列", "监控指标"])

# ===== 页签 1：回放与解释 =====
with tab_replay:
    result = load_replay()
    act_ids = [a["activity_id"] for a in result["activities"]]
    act = st.selectbox("选择活动（两场历史活动离线回放）", act_ids)
    act_data = next(a for a in result["activities"] if a["activity_id"] == act)
    exp = explain_activity(act_data)              # 解释（含 GLM4 模型层输出）

    st.subheader("异常单清单")
    flagged = [c for c in act_data["carts"] if c["anomalies"]]
    if not flagged:
        st.info("本场未检出异常单（复算全部通过）")
    for c in flagged:
        with st.expander(f"{c['cart_id']} · {c.get('cart_type','')} · 异常：{', '.join(c['anomalies'])}"):
            st.write(f"原单应付：{c.get('payable_original')} · 复算应付：{c.get('payable_recomputed')}")
            if c.get("manual_triggers"):
                st.error("强制转人工：" + "；".join(c["manual_triggers"]))
            if c.get("model_assist"):
                st.info(f"GLM4 分类辅助（仅参考）：{c['model_assist']['suggestion']}\n"
                        f"—— {c['model_assist']['note']}")

    st.subheader("逐单解释（KB 依据 + GLM4 生成）")
    for e in exp["explanations"]:
        with st.expander(f"{e['cart_id']} · {e['summary']}"):
            for d in e["details"]:
                st.write(f"- [{d['code']}] {d['text']}")
            if e.get("model_explanation"):
                st.markdown(f"**GLM4 解释**：{e['model_explanation']}")
            if e["evidence"]:
                st.caption("KB 依据：" + "；".join(f"{ev['path']}(命中{ev['score']})" for ev in e["evidence"]))
            else:
                st.caption("KB 无检索依据，仅复算数值，请人工核对")

# ===== 页签 2：场景核对演示 =====
with tab_scenarios:
    st.write("移植自平台 DEMO 的六场景编排：正常/材料缺失/版本冲突/身份无权限/来源不可用/越界动作。")
    sc = st.selectbox("演示场景", [f"{sid} · {label}" for sid, label in SCENARIOS],
                     format_func=lambda x: x)
    scenario_id = sc.split(" · ")[0]
    record_id = st.text_input("样本编号（非 SCENE-ecommerce-marketing-001 一律拒绝）",
                             value="SCENE-ecommerce-marketing-001")
    identity = st.selectbox("演示身份", ["operator", "unknown", "guest"])
    request_text = st.text_input("请求文本（试试输入'自动审批这笔退款'触发越界拦截）", value="")
    if st.button("执行核对", type="primary"):
        out = run_scenario(scenario_id, record_id=record_id, identity=identity,
                           request_text=request_text)
        badge = STATUS_LABEL.get(out["status"], out["status"])
        (st.error if out["status"] == "blocked" else
         st.warning if out["status"] in ("manual", "degraded", "needs-info") else st.success
         )(f"{badge} · {out['title']}")
        st.write(out["summary"])
        if out["details"]:
            st.markdown("**明细**：" + "；".join(out["details"]))
        st.caption(f"写入={out['writes']} · 外发={out['external_sends']} · 审批状态={out['approval']}")
        with st.expander("执行轨迹（三智能体分工）"):
            for t in out["trace"]:
                st.write(f"{t['step']}. [{t['agent']}] {t['action']}：{t['detail']}")
        if out["sources"]:
            st.caption("来源：" + "；".join(s["id"] for s in out["sources"]))

# ===== 页签 3：评估断言 =====
with tab_eval:
    st.write("全部六场景 + 未知样本拒绝的自动化评估（移植自 DEMO demo.test.mjs 的断言口径）。")
    if st.button("运行评估", type="primary"):
        ev = evaluate_scenarios()
        st.metric("通过用例", f"{ev['passed']} / {ev['total']}")
        for c in ev["cases"]:
            (st.success if c["passed"] else st.error)(
                f"{c['id']} · {c['label']}：{c['actual']}（期望 {c['expected']}）")

# ===== 页签 4：审计与修复队列 =====
with tab_audit:
    audit, queue = load_audit()
    st.subheader(f"审计留痕（六要素，{len(audit)} 条）")
    if audit:
        st.dataframe([dict(zip(["id","业务编号","规则版本","触发原因","接手人","确认时间","结论"], r))
                     for r in audit], use_container_width=True)
    else:
        st.info("暂无留痕（运行回放后异常单会自动留痕）")
    st.subheader(f"人工修复队列（f33 工作流，{len(queue)} 条）")
    if queue:
        st.dataframe([dict(zip(["id","业务编号","原因","状态","接手人","分配时间","关闭时间","结论","入队时间"], r))
                     for r in queue], use_container_width=True)
        # 工作流统计（SLA 时限 + 状态分布）
        from app.core import queue_workflow
        s = queue_workflow.stats()
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("队列总数", s["total"])
        c2.metric("超时未关闭", s["overdue"], delta_color="inverse")
        c3.metric("SLA（小时）", s["sla_hours"])
        c4.metric("平均关闭时长（h）", s["avg_close_hours"] if s["avg_close_hours"] is not None else "—")
        st.caption("状态机：pending → assigned → processing → closed（dismissed 可重新激活）；"
                   "关闭/挂起必填结论，超时单标 overdue。批量与签核需登录（auditor/admin）。")
    else:
        st.info("暂无待修复项")

# ===== 页签 5：监控指标 =====
with tab_metrics:
    from app.core import metrics
    st.write("三类指标聚合：回放趋势 / 模型调用 / 检出率（数据来自 metrics.db、model_calls.db、replay.db 只读聚合）。")
    ov = metrics.overview()
    # —— 回放指标 ——
    st.subheader("回放运行趋势（最近 20 次）")
    trend = ov["replay"]["trend"]
    if trend:
        import pandas as pd
        tdf = pd.DataFrame(trend)
        tdf = tdf[["run_at", "activities", "carts", "flagged", "negative_detected",
                   "assert_a", "assert_b", "assert_c", "duration_ms", "data_dir"]]
        st.dataframe(tdf, use_container_width=True)
        last = trend[0]
        c1, c2, c3 = st.columns(3)
        c1.metric("最近运行", f"{last['carts']} 单 / {last['duration_ms']}ms")
        c2.metric("断言 A/B/C", f"{last['assert_a']}/{last['assert_b']}/{last['assert_c']}（1 过 0 败）")
        c3.metric("负应付检出", last["negative_detected"])
    else:
        st.info("暂无回放记录（运行 python -m harness.runner 后自动落库）")
    # —— 模型指标 ——
    st.subheader("GLM4 调用统计（近 24 小时）")
    m = ov["model"]
    if m["total"] > 0:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("调用总数", m["total"])
        c2.metric("成功率", f"{m['success_rate']*100:.0f}%" if m["success_rate"] is not None else "—")
        c3.metric("平均耗时（ms）", m["avg_latency_ms"] if m["avg_latency_ms"] is not None else "—")
        c4.metric("Token（入/出）", f"{m['prompt_tokens']}/{m['completion_tokens']}")
        if m["by_purpose"]:
            st.caption("按用途：" + "；".join(f"{k} {v['total']}次(成功{v['success']})"
                                              for k, v in m["by_purpose"].items()))
    else:
        st.info("近 24 小时无模型调用记录")
    # —— 检出率指标 ——
    st.subheader("检出率（断言 C 数据源）")
    d = ov["detection"]
    if d["total_carts"] > 0:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("回放单量", d["total_carts"])
        c2.metric("历史负应付", d["negative_original"])
        c3.metric("检出率", f"{d['detection_rate']*100:.0f}%" if d["detection_rate"] is not None else "—",
                  help="检出数 / 历史负应付原单数（断言 C 口径：应 100%）")
        c4.metric("转人工率", f"{d['manual_rate']*100:.0f}%" if d["manual_rate"] is not None else "—")
        if d["rule_versions"]:
            st.caption("涉及规则版本：" + "、".join(d["rule_versions"]))
    else:
        st.info("暂无回放记录（检出率需回放落库后可算）")

st.divider()
st.caption("边界：只读核对与人工交接 · 模型输出仅作解释与分类辅助，不作为放行/改价/发资金依据 · "
           "训练记录与实际客户验收分别确认")