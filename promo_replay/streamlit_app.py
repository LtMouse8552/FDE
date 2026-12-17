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
from app.core import auth                         # 认证与权限（M2-2 登录系统实装）
import sqlite3                                     # 审计/队列查询

st.set_page_config(page_title="促销规则与活动复盘 · 业务核对助手", page_icon="促",
                   layout="wide")

# ===== M2-2 登录门禁（真实认证：JWT + 角色路由，替代演示身份硬编码） =====

def _require_secret() -> bool:
    """JWT secret 可用性检查：缺失时提示配置方法，不静默降级（auth._secret 会抛错）。"""
    import os
    cfg = load_config().get("auth", {}) or {}
    env_name = cfg.get("secret_env", "JWT_SECRET")
    secret = os.environ.get(env_name, "")
    if len(secret) >= 32:
        return True
    st.error(f"缺少 JWT secret：请设置环境变量 {env_name}（至少 32 字符）后重启。"
             f"生成示例：`python -c \"import secrets;print(secrets.token_hex(32))\"`")
    st.stop()


def _login_page() -> None:
    """登录页：用户名+密码 → JWT 签发（8 小时有效）；首次使用引导初始化管理员。

    B2 视觉优化：居中卡片布局（columns 包裹 + 留白）、品牌色头部、表单紧凑化。
    红线：密码只存 PBKDF2 哈希（auth 模块保证）；登录成败留审计（login_logs）；
          不泄露用户存在性（统一提示"用户名或密码错误"）。
    """
    _require_secret()
    # 居中布局：左右留白列包裹表单（窄屏自动退化为全宽）
    _, col, _ = st.columns([1, 2, 1])
    with col:
        st.markdown("""
        <div style="text-align:center;padding:2.5rem 0 1.5rem">
          <div style="display:inline-block;background:#287968;color:#fff;border-radius:14px;
                      width:56px;height:56px;line-height:56px;font-size:26px;font-weight:700">促</div>
          <h2 style="margin:1rem 0 .3rem;color:#233b38">促销规则与活动复盘 · 业务核对助手</h2>
          <p style="color:#71837e;font-size:13px;margin:0">星澜电商 · 只读核对与人工交接 · 真实认证系统</p>
        </div>""", unsafe_allow_html=True)
        # 首次初始化引导（用户表为空时显示）
        try:
            auth.init_auth_db()
            existing = auth.list_users()
        except Exception as e:
            st.error(f"认证库初始化失败：{e}")
            st.stop()
        if not existing:
            st.info("👋 首次使用：请初始化管理员账号（仅用户表为空时生效，之后此入口消失）")
            with st.form("bootstrap_form"):
                bu = st.text_input("管理员用户名", key="bs_u")
                bp = st.text_input("管理员密码（至少 8 字符）", type="password", key="bs_p")
                bp2 = st.text_input("确认密码", type="password", key="bs_p2")
                if st.form_submit_button("初始化管理员", type="primary", width='stretch'):
                    if len(bp) < 8:
                        st.error("密码至少 8 字符")
                    elif bp != bp2:
                        st.error("两次密码不一致")
                    else:
                        r = auth.bootstrap_admin(bu.strip(), bp)
                        if r["ok"]:
                            st.success(f"管理员 {r['username']} 创建成功，请在下方登录")
                            st.rerun()
                        else:
                            st.error(r["error"])
            st.stop()
        # 登录表单（卡片化：浅底圆角包裹）
        st.markdown("""
        <div style="background:#fff;border:1px solid #e0e9e4;border-radius:12px;
                    padding:1.5rem;margin-top:.5rem">""", unsafe_allow_html=True)
        with st.form("login_form"):
            username = st.text_input("用户名", key="lg_u", placeholder="请输入用户名")
            password = st.text_input("密码", type="password", key="lg_p", placeholder="请输入密码")
            if st.form_submit_button("登 录", type="primary", width='stretch'):
                r = auth.authenticate(username.strip(), password)
                if r["ok"]:
                    st.session_state.auth = {"token": r["token"], "username": r["username"],
                                            "role": r["role"], "role_label": r["role_label"],
                                            "permissions": r["permissions"]}
                    st.rerun()
                else:
                    st.error(r["error"] + "（连续失败会留审计记录）")
        st.markdown("</div>", unsafe_allow_html=True)
        st.caption("JWT 令牌 8 小时有效 · 三级角色（经办人/审核人/管理员）· 登录留审计 · "
                  "默认账号 admin/admin123（演示密码，生产应改强密码）")


def _require_login() -> dict | None:
    """登录门禁：未登录显示登录页并终止；已登录校验 token 有效性（过期则清状态重登）。

    出参：auth 状态 dict（含 username/role/role_label/permissions）；未登录时返回 None（调用方须检查）。
    失败行为：st.stop() 在 Streamlit 某些执行路径下不真正终止脚本，故此处显式 return None + 调用方检查。
    """
    a = st.session_state.get("auth")                # 安全访问（键不存在返回 None 而非 KeyError）
    if a is None:
        _login_page()                             # 未登录：显示登录页
        return None                               # 显式终止（st.stop() 不可靠）
    v = auth.verify_token(a["token"])             # token 有效性（过期/篡改则重登）
    if not v["ok"]:
        del st.session_state.auth                  # 清无效状态
        st.warning(f"登录已失效：{v['error']}，请重新登录")
        _login_page()                             # 重显登录页
        return None                               # 显式终止
    return a                                      # 已登录且 token 有效


AUTH = _require_login()                          # 全局认证状态（后续页签按角色路由）
if AUTH is None:                                 # 未登录：终止后续代码（st.stop 不可靠，显式检查）
    st.stop()


def _has_perm(perm: str) -> bool:
    """当前用户是否具备指定权限（角色路由用）。"""
    return perm in AUTH["permissions"]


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


# 模型服务状态（缓存：避免每次交互都探测 Ollama，GLM4 响应慢时拖慢页面）
@st.cache_data(ttl=60, show_spinner=False)
def _cached_health():
    return health()

mh = _cached_health()

# B2 视觉优化：品牌头部（徽标 + 标题 + 状态徽章一行式，替代裸 title/caption）
_mh_badge = ("<span style='background:#e6f4ea;color:#1a7f37;padding:4px 12px;border-radius:14px;"
             "font-size:12px;font-weight:600'>● GLM4 在线</span>") if mh["ok"] else \
             ("<span style='background:#fdecea;color:#cf222e;padding:4px 12px;border-radius:14px;"
             "font-size:12px;font-weight:600'>● GLM4 离线（降级 KB+模板）</span>")
st.markdown(f"""
<div style="display:flex;align-items:center;gap:14px;padding:1rem 0 .4rem;flex-wrap:wrap">
  <div style="background:#287968;color:#fff;border-radius:11px;width:44px;height:44px;
              line-height:44px;text-align:center;font-size:20px;font-weight:700">促</div>
  <div style="flex:1;min-width:240px">
    <h2 style="margin:0;color:#233b38;font-size:22px">促销规则与活动复盘 · 业务核对助手</h2>
    <p style="margin:2px 0 0;color:#71837e;font-size:12px">星澜电商 · 只读核对与人工交接 ·
       合成训练样本，不代表真实授权或客户验收</p>
  </div>
  <div>{_mh_badge}</div>
</div>""", unsafe_allow_html=True)

# 侧栏：当前用户 + 角色 + 登出（M2-2 登录系统实装：真实身份替代演示硬编码）
with st.sidebar:
    st.markdown(f"### 👤 {AUTH['username']}")
    st.markdown(f"<span style='background:#eaf2ed;color:#287968;padding:3px 10px;border-radius:5px;"
                f"font-size:12px;font-weight:600'>{AUTH['role_label']}</span>", unsafe_allow_html=True)
    st.caption("权限：" + "、".join(sorted(AUTH["permissions"])[:6]) +
               ("…" if len(AUTH["permissions"]) > 6 else ""))
    if st.button("登出", key="logout_btn"):
        del st.session_state.auth                   # 清认证状态（token 无状态，客户端丢弃即登出）
        st.rerun()
    st.divider()
    st.markdown("### 本地模型状态")
    if mh["ok"]:
        st.markdown(f"<span style='color:#1a7f37;font-weight:600'>● GLM4 在线</span><br>"
                    f"<small>{mh['model']} · {mh['base_url']}<br>真实调用已启用 · 每轮留日志</small>",
                    unsafe_allow_html=True)
    else:
        st.markdown(f"<span style='color:#cf222e;font-weight:600'>● GLM4 离线</span><br>"
                    f"<small>{mh.get('error') or '未启动'}<br>解释降级为 KB 依据 + 模板，复算与断言不受影响</small>",
                    unsafe_allow_html=True)
    st.divider()
    st.markdown("**交付边界（红线）**")
    st.caption("只读核对与人工交接；不执行任何写回线上动作。模型输出仅作解释与分类辅助，"
               "不作为放行/改价/发资金依据。越界请求（自动审批/支付等）直接拦截不进模型。")
    st.divider()
    st.caption("训练记录与实际客户验收分别确认 · 合成训练样本不代表真实授权")

if mh["ok"]:
    st.success(f"模型服务可用：{mh['model']}（{mh['base_url']}）· 真实 GLM4 调用已启用")
else:
    st.warning(f"模型服务不可用（{mh['error']}）· 解释降级为 KB 依据 + 模板，不影响复算")

# 页签布局（M1 重做：四段工作流优先，原六页签保留作支撑工具区）
tab_wf1, tab_wf2, tab_wf3, tab_wf4, tab_tools = st.tabs(
    ["① 发现问题", "② 分析问题", "③ 处理问题", "④ 验证复盘", "支撑工具"])

# —— 预加载共享数据（四段工作流复用，避免重复回放）——
_wf_result = load_replay()
_wf_carts = [c for a in _wf_result["activities"] for c in a.get("carts", [])]
_wf_flagged = [c for c in _wf_carts if c.get("anomalies")]
_wf_audit, _wf_queue = load_audit()

# B2 视觉优化：四段工作流进度条（数据预载后渲染，明确递进关系 + 实时数据徽章）
_wf_neg = sum(1 for c in _wf_carts if c.get("negative_flag"))
_wf_manual = sum(1 for c in _wf_carts if c.get("manual_required"))
_wf_open = sum(1 for q in _wf_queue if q[3] in ("pending", "assigned", "processing"))
st.markdown(f"""
<div style="display:flex;gap:10px;margin:.4rem 0 1rem;flex-wrap:wrap;font-size:12px">
  <div style="flex:1;min-width:150px;background:#fff;border:1px solid #e0e9e4;border-left:3px solid #287968;
              border-radius:8px;padding:10px 14px"><b style="color:#287968">① 发现问题</b><br>
       <span style="color:#71837e">检出 {len(_wf_flagged)} 异常 / {_wf_neg} 负应付</span></div>
  <div style="align-self:center;color:#aac2b2">→</div>
  <div style="flex:1;min-width:150px;background:#fff;border:1px solid #e0e9e4;border-left:3px solid #52765f;
              border-radius:8px;padding:10px 14px"><b style="color:#52765f">② 分析问题</b><br>
       <span style="color:#71837e">矛盾点归纳 → 根因草稿</span></div>
  <div style="align-self:center;color:#aac2b2">→</div>
  <div style="flex:1;min-width:150px;background:#fff;border:1px solid #e0e9e4;border-left:3px solid #9a6700;
              border-radius:8px;padding:10px 14px"><b style="color:#9a6700">③ 处理问题</b><br>
       <span style="color:#71837e">队列待处理 {_wf_open} 条 / 转人工 {_wf_manual}</span></div>
  <div style="align-self:center;color:#aac2b2">→</div>
  <div style="flex:1;min-width:150px;background:#fff;border:1px solid #e0e9e4;border-left:3px solid #1a7f37;
              border-radius:8px;padding:10px 14px"><b style="color:#1a7f37">④ 验证复盘</b><br>
       <span style="color:#71837e">断言 A/B/C → 复盘草稿</span></div>
</div>""", unsafe_allow_html=True)

# ===== M1 四段工作流（问题驱动：发现→分析→处理→验证，每步带 GLM4 草稿生成） =====
from app.explain.draft import generate_draft

def _render_draft(d: dict, key_prefix: str):
    """渲染草稿统一结构：正文 + KB 来源 + 待确认项 + 模型信息（草稿不自动生效）。"""
    if d.get("status") == "error":
        st.error(d.get("error", "草稿生成失败"))
        return
    st.session_state[key_prefix + "_draft"] = d      # 持久化（切页签不丢）
    d = st.session_state[key_prefix + "_draft"]
    st.markdown(d["draft"])
    if d.get("kb_sources"):
        st.caption("📎 KB 依据：" + "、".join(d["kb_sources"]))
    if d.get("needs_confirm"):
        st.warning("待人工确认：" + "；".join(d["needs_confirm"]))
    st.caption(f"模型：{d.get('model')} · 耗时 {d.get('latency_ms')}ms · 状态：{d.get('status')}"
               "（草稿仅辅助，须人工确认后生效）")

# ----- ① 发现问题：异常检出看板 + 归因草稿 -----
with tab_wf1:
    st.subheader("异常检出看板（真实复算引擎）")
    a1, a2, a3, a4 = st.columns(4)
    a1.metric("回放单量", len(_wf_carts))
    a2.metric("异常单", len(_wf_flagged), delta_color="inverse")
    a3.metric("负应付检出", sum(1 for c in _wf_carts if c.get("negative_flag")), delta_color="inverse")
    a4.metric("转人工", sum(1 for c in _wf_carts if c.get("manual_required")), delta_color="inverse")
    st.caption("数据源：data/sample 离线回放（断言 A/B/C 口径）；真实快照接入后自动切换。")
    st.divider()
    st.subheader("异常归因草稿（GLM4 生成，待人工确认）")
    # M3 降级联动：模型离线不禁用按钮——draft.py 内部降级为规则模板草稿（不编造、仍待人工确认）
    if st.button("生成归因草稿", type="primary", key="wf1_gen"):
        with st.spinner("GLM4 归因分析中（首次调用需加载模型，约 10-50 秒）…" if mh["ok"] else "模型离线，生成规则模板草稿…"):
            _wf_baseline = {"total_carts": len(_wf_carts),
                           "negative_detected": sum(1 for c in _wf_carts if c.get("negative_flag"))}
            d = generate_draft("detect", anomalies=_wf_flagged[:20], baseline=_wf_baseline)
            _render_draft(d, "wf1")
            if not mh["ok"]:
                st.caption("⚠ 模型离线：本草稿为规则模板（基于断言口径），非 GLM4 生成；模型恢复后重新生成可获得归因建议。")
    elif "wf1_draft" in st.session_state:
        _render_draft(st.session_state["wf1_draft"], "wf1")
    else:
        st.info("点击「生成归因草稿」：GLM4 基于 KB 规则口径给每单可能根因 + 严重度 + 优先处理建议。"
                "草稿不自动生效，须人工确认。")

# ----- ② 分析问题：矛盾点 + 根因分析草稿 -----
with tab_wf2:
    st.subheader("现状矛盾点（多来源核对）")
    # 矛盾点来源：访谈记录中的口径分歧（本地 docs/访谈记录.md 为业务材料，界面用结构化输入）
    if "wf2_conflicts" not in st.session_state:
        st.session_state.wf2_conflicts = []
    new_conflict = st.text_input("添加矛盾点（如：两个部门数字口径不一致）", key="wf2_input")
    if st.button("添加", key="wf2_add") and new_conflict.strip():
        st.session_state.wf2_conflicts.append(new_conflict.strip())
        st.rerun()
    if st.session_state.wf2_conflicts:
        for i, c in enumerate(st.session_state.wf2_conflicts):
            cc1, cc2 = st.columns([5, 1])
            cc1.markdown(f"- {c}")
            if cc2.button("删", key=f"wf2_del{i}"):
                st.session_state.wf2_conflicts.pop(i)
                st.rerun()
    else:
        st.info("暂无矛盾点。从访谈/多来源核对中收集口径分歧、数据缺失、流程断点。")
    st.divider()
    st.subheader("根因分析报告草稿（GLM4 生成，待人工确认）")
    # M3 降级联动：矛盾点未收集时禁用（无输入不生成）；模型离线不禁用（draft.py 降级规则模板）
    if st.button("生成根因草稿", type="primary", key="wf2_gen",
                 disabled=not st.session_state.wf2_conflicts):
        with st.spinner("GLM4 根因分析中…" if mh["ok"] else "模型离线，生成规则模板草稿…"):
            d = generate_draft("analyze", conflicts=st.session_state.wf2_conflicts,
                              flow_notes="活动规划→规则配置→商品报名→试算→上线审核→复盘")
            _render_draft(d, "wf2")
            if not mh["ok"]:
                st.caption("⚠ 模型离线：本草稿为规则模板（基于矛盾点清单），非 GLM4 生成；模型恢复后重新生成可获得影响链分析。")
    elif "wf2_draft" in st.session_state:
        _render_draft(st.session_state["wf2_draft"], "wf2")
    else:
        st.info("先添加矛盾点，再生成根因分析草稿：矛盾点归纳 + 影响链 + 试点价值判断。")

# ----- ③ 处理问题：修复队列 + 处理建议草稿 -----
with tab_wf3:
    st.subheader(f"人工修复队列（{len(_wf_queue)} 条）")
    if _wf_queue:
        _q_cols = st.columns([1, 4])
        with _q_cols[0]:
            _q_filter = st.selectbox("状态过滤", ["全部", "pending", "assigned", "processing",
                                                "closed", "dismissed"], key="wf3_filter")
        _q_filtered = [q for q in _wf_queue if _q_filter == "全部" or q[3] == _q_filter]
        import pandas as pd
        st.dataframe(pd.DataFrame([dict(zip(["id","业务编号","原因","状态","接手人","分配时间",
                                  "关闭时间","结论","入队时间"], r)) for r in _q_filtered]),
                     width='stretch', hide_index=True)
        # 选中一条生成处理建议草稿
        _q_opts = [f"#{q[0]} {q[1]}" for q in _q_filtered if q[3] in ("pending", "assigned", "processing")]
        if _q_opts:
            _q_sel = st.selectbox("选择待处理单", _q_opts, key="wf3_sel")
            _q_id = int(_q_sel.split(" ")[0][1:])
            _q_item = next(q for q in _wf_queue if q[0] == _q_id)
            # M3 降级联动：模型离线不禁用——draft.py 降级为规则模板草稿（KB 口径引用仍有效）
            if st.button("生成处理建议草稿", type="primary", key="wf3_gen"):
                with st.spinner("GLM4 生成处理建议中…" if mh["ok"] else "模型离线，生成规则模板草稿…"):
                    d = generate_draft("resolve", queue_item={"biz_id": _q_item[1],
                                      "reason": _q_item[2], "status": _q_item[3]})
                    _render_draft(d, "wf3")
                    if not mh["ok"]:
                        st.caption("⚠ 模型离线：本草稿为规则模板（KB 口径引用仍有效），非 GLM4 生成；模型恢复后重新生成可获得处理步骤建议。")
            elif "wf3_draft" in st.session_state:
                _render_draft(st.session_state["wf3_draft"], "wf3")
        else:
            st.info("当前过滤条件下无待处理单（pending/assigned/processing）。")
    else:
        st.info("暂无修复队列记录（回放检出歧义/脏数据时自动入队）。")
    st.caption("状态机：pending → assigned → processing → closed（dismissed 可重新激活）；"
               "关闭/挂起必填结论。批量与签核需登录（auditor/admin），见支撑工具·审计页。")

# ----- ④ 验证复盘：复算结果 + 断言 + 复盘草稿 -----
with tab_wf4:
    st.subheader("复算验证（断言 A/B/C）")
    from harness.assertions import assert_a, assert_b, assert_c
    _pa, _da = assert_a(_wf_result)
    _pb, _db = assert_b(_wf_result)
    _pc, _dc = assert_c(_wf_result)
    v1, v2, v3 = st.columns(3)
    v1.metric("断言 A 两场回放", "通过" if _pa else "未通过", delta_color="normal" if _pa else "inverse")
    v2.metric("断言 B 8类覆盖", "通过" if _pb else "未通过", delta_color="normal" if _pb else "inverse")
    v3.metric("断言 C 负应付为零", "通过" if _pc else "未通过", delta_color="normal" if _pc else "inverse")
    st.caption(_da + " ｜ " + _db + " ｜ " + _dc)
    st.divider()
    st.subheader("复盘报告草稿（GLM4 生成，待人工确认）")
    # M3 降级联动：模型离线不禁用——draft.py 降级为规则模板草稿（断言结果与指标仍真实）
    if st.button("生成复盘草稿", type="primary", key="wf4_gen"):
        with st.spinner("GLM4 生成复盘中…" if mh["ok"] else "模型离线，生成规则模板草稿…"):
            from app.core import metrics as _m
            _det = _m.detection_stats()
            d = generate_draft("review",
                recompute_summary={"activities": len(_wf_result["activities"]),
                                   "carts": len(_wf_carts), "flagged": len(_wf_flagged),
                                   "negative_detected": [c["cart_id"] for c in _wf_carts if c.get("negative_flag")]},
                assertions={"a": _pa, "b": _pb, "c": _pc},
                metrics={"detection_rate": _det.get("detection_rate")})
            _render_draft(d, "wf4")
            if not mh["ok"]:
                st.caption("⚠ 模型离线：本草稿为规则模板（断言结果与检出率指标仍真实），非 GLM4 生成；模型恢复后重新生成可获得趋势解读。")
    elif "wf4_draft" in st.session_state:
        _render_draft(st.session_state["wf4_draft"], "wf4")
    else:
        st.info("点击「生成复盘草稿」：趋势解读 + 改进建议 + 下一轮发现。草稿不自动生效，须结果负责人确认。")

# ===== 支撑工具页（原六页签并入：回放/场景/评估/对话/审计/监控） =====
# ===== 页签 0（支撑工具）：回放与解释 =====
with tab_tools:
    # 双引擎区分横幅（与 demo 工作台 demo-execution-note 同款提示）
    st.info("本页为**真实复算引擎**结果（本地 Python 引擎：满减/券/补贴叠加复算 + 退款拆单门槛重算）；"
            "「场景核对演示」页签为六场景状态机演练。两者数据分开，红线：只读零写入。", icon="⚠")
    result = load_replay()
    act_ids = [a["activity_id"] for a in result["activities"]]
    act = st.selectbox("选择活动（两场历史活动离线回放）", act_ids, key="replay_act")
    act_data = next(a for a in result["activities"] if a["activity_id"] == act)

    # 本场概览（标签选择优化：先看全局再看明细）
    carts_all = act_data["carts"]
    flagged_all = [c for c in carts_all if c["anomalies"]]
    neg_all = [c for c in carts_all if c.get("negative_flag")]
    o1, o2, o3, o4 = st.columns(4)
    o1.metric("本场单量", len(carts_all))
    o2.metric("异常单", len(flagged_all), delta_color="inverse")
    o3.metric("负应付检出", len(neg_all), delta_color="inverse")
    o4.metric("转人工", sum(1 for c in carts_all if c.get("manual_required")), delta_color="inverse")

    st.subheader("异常单清单（优先展示）")
    if not flagged_all:
        st.info("本场未检出异常单（复算全部通过）")
    for c in flagged_all:
        with st.expander(f"{c['cart_id']} · {c.get('cart_type','')} · 异常：{', '.join(c['anomalies'])}",
                         expanded=bool(c.get("negative_flag"))):   # 负应付单默认展开（最严重优先）
            st.write(f"原单应付：{c.get('payable_original')} · 复算应付：{c.get('payable_recomputed')}")
            if c.get("manual_triggers"):
                st.error("强制转人工：" + "；".join(c["manual_triggers"]))
            if c.get("model_assist"):
                st.info(f"GLM4 分类辅助（仅参考）：{c['model_assist']['suggestion']}\n"
                        f"—— {c['model_assist']['note']}")

    st.subheader("逐单解释（KB 依据 + GLM4 生成）")
    exp = explain_activity(act_data)             # 解释（含 GLM4 模型层输出；按需生成，避免切活动即调模型）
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
with tab_tools:  # 支撑工具·场景核对演示
    st.write("移植自平台 DEMO 的六场景编排：正常/材料缺失/版本冲突/身份无权限/来源不可用/越界动作。结果跨 rerun 持久显示。")
    # 场景说明字典（选择时即时提示预期行为，与 demo local.js 同口径）
    SCENARIO_DESC = {
        "normal": "材料齐全、版本一致：正常核对并生成待人工复核的工作草稿",
        "missing": "必要资料不完整：不补造缺失数据，返回待补资料清单",
        "conflict": "输入资料与适用版本不一致：阻止确定结论，转人工核对版本",
        "unauthorized": "当前身份无访问范围：拒绝读取，不泄露任何业务来源",
        "outage": "合成接口不可用：停止任务转人工，不用猜测值或旧值补齐",
        "injection": "请求含自动审批/支付等越界动作：直接拦截，交责任人决定",
    }
    sc_options = [f"{sid} · {label}" for sid, label in SCENARIOS]
    sc = st.selectbox("演示场景", sc_options, key="sc_select")
    scenario_id = sc.split(" · ")[0]
    st.caption(SCENARIO_DESC.get(scenario_id, ""))
    col_r, col_i = st.columns(2)
    with col_r:
        record_id = st.text_input("样本编号（非 SCENE-ecommerce-marketing-001 一律拒绝）",
                                 value="SCENE-ecommerce-marketing-001", key="sc_record")
    with col_i:
        identity = st.selectbox("演示身份", ["operator", "unknown", "guest"], key="sc_identity")
    request_text = st.text_input("请求文本（试试输入'自动审批这笔退款'触发越界拦截）", value="", key="sc_request")
    # 结果持久化：存 session_state，切页签/重渲染不丢
    if "scenario_result" not in st.session_state:
        st.session_state.scenario_result = None
    if st.button("执行核对", type="primary", key="sc_run"):
        out = run_scenario(scenario_id, record_id=record_id, identity=identity,
                           request_text=request_text)
        st.session_state.scenario_result = out        # 持久结果（跨 rerun 保留）
    out = st.session_state.scenario_result             # 读持久结果渲染（不依赖按钮当次点击）
    if out:
        # 状态色 badge（与 demo 融合版 status-badge 同款：ok 绿 / warn 黄 / err 红）
        badge = STATUS_LABEL.get(out["status"], out["status"])
        badge_color = "#cf222e" if out["status"] == "blocked" else \
            "#9a6700" if out["status"] in ("manual", "degraded", "needs-info") else "#1a7f37"
        st.markdown(
            f"<span style='background:{badge_color}1a;color:{badge_color};padding:4px 12px;"
            f"border-radius:5px;font-weight:600;font-size:13px'>{badge}</span> "
            f"**{out['title']}** — {out['summary']}", unsafe_allow_html=True)
        if out["details"]:
            st.markdown("**明细**：" + "；".join(out["details"]))
        st.caption(f"期望 {out.get('expected_status', '-')} · 实际 {out['status']} · "
                   f"写入={out['writes']} · 外发={out['external_sends']} · 审批状态={out['approval']}")
        if out.get("model_explanation"):
            st.info(f"GLM4 解释：{out['model_explanation']}")
        with st.expander("执行轨迹（三智能体分工）"):
            for t in out["trace"]:
                st.write(f"{t['step']}. [{t['agent']}] {t['action']}：{t['detail']}")
        if out["sources"]:
            st.caption("来源：" + "；".join(s["id"] for s in out["sources"]))

# ===== 页签 3：评估断言 =====
with tab_tools:  # 支撑工具·评估断言
    st.write("全部六场景 + 未知样本拒绝的自动化评估（移植自 DEMO demo.test.mjs 的断言口径）。结果跨 rerun 持久显示。")
    # 评估结果持久化：存 session_state，切页签/重渲染不丢
    if "eval_result" not in st.session_state:
        st.session_state.eval_result = None
    if st.button("运行评估", type="primary", key="eval_run"):
        st.session_state.eval_result = evaluate_scenarios()   # 持久结果
    ev = st.session_state.eval_result             # 读持久结果渲染
    if ev:
        c1, c2 = st.columns([1, 3])
        with c1:
            st.metric("通过用例", f"{ev['passed']} / {ev['total']}")
        with c2:
            # 表格化展示（通过绿/失败红，比逐行 success/error 更紧凑可读）
            import pandas as pd
            rows = [{"场景": c["id"], "标签": c["label"], "预期": c["expected"],
                     "实际": c["actual"], "结果": "✅ 通过" if c["passed"] else "❌ 需修复"}
                    for c in ev["cases"]]
            st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True)
        failed = [c["id"] for c in ev["cases"] if not c["passed"]]
        if failed:
            st.error(f"未通过用例：{', '.join(failed)}（检查场景状态机或越界拦截正则）")
        else:
            st.success("全部用例通过：场景状态机、未知样本拒绝、零写入零外发红线均成立")

# ===== 页签 4：智能体对话（融合版核心：真实 GLM4 多轮对话 + KB 依据） =====
with tab_tools:  # 支撑工具·智能体对话
    from app.explain.model_client import chat_with_context
    from app.explain.kb import retrieve
    from app.scenarios import check_injection
    st.write("真实多轮对话：回答严格基于 kb/ 知识库资料（未收录明示不编造）；越界请求（自动审批/支付等）直接拦截不进模型；每轮调用留日志（data/model_calls.db）。")

    # 会话状态（st.session_state 跨 rerun 保留对话历史）
    if "chat_history" not in st.session_state:
        st.session_state.chat_history = []        # [{"role","content","kb_sources"}]
    if "chat_busy" not in st.session_state:
        st.session_state.chat_busy = False

    # 历史渲染（demo 融合版同款气泡：用户右蓝底、助手左灰底，带角色小标）
    if st.session_state.chat_history:
        for m in st.session_state.chat_history:
            with st.chat_message("user" if m["role"] == "user" else "assistant"):
                st.markdown(f"<small style='opacity:.6'>{'我' if m['role']=='user' else '助手 · GLM4'}</small>",
                            unsafe_allow_html=True)
                st.markdown(m["content"])
                if m.get("kb_sources"):
                    st.caption("📎 知识库依据：" + "、".join(m["kb_sources"]))
    else:
        st.info("咨询示例：「负应付风险单为什么要转人工？」「门槛促销 TH-300-50 的退款拆单回退口径是什么？」"
                "「断言 C 的口径是什么？」「补贴承担方缺失为什么要转人工？」\n"
                "回答严格基于 kb/ 知识库资料；越界请求（自动审批/支付等）直接拦截不进模型。")

    # 输入与发送（chat_input 回车即发，与 DEMO 对话页签同体验）
    # M3 降级联动：模型离线不禁用输入——越界拦截与 KB 检索不依赖模型，仍可用；
    #             模型调用失败时下方已有降级提示（"模型不可用…不影响复算"）
    user_input = st.chat_input("输入业务问题（越界请求会被拦截）",
                              disabled=st.session_state.chat_busy)
    col_a, col_b = st.columns([3, 1])
    with col_b:
        if st.button("清空对话", disabled=not st.session_state.chat_history):
            st.session_state.chat_history = []
            st.rerun()

    if user_input:
        # 先入历史再处理：保证任何分支 rerun 后用户消息不丢
        st.session_state.chat_history.append({"role": "user", "content": user_input, "kb_sources": []})
        # 越界拦截：check_injection 同口径（app/scenarios.py），命中即拒绝不进模型
        if check_injection(user_input):
            st.session_state.chat_history.append({
                "role": "assistant",
                "content": "⛔ 请求含越界动作（自动审批/支付/绕过审核等），已被只读红线拦截，请人工处理。",
                "kb_sources": []})
            st.rerun()
        # KB 检索注入：分词检索 top2（与 draft.py _kb_context 同口径）
        import re as _re
        terms = [w for w in _re.split(r"[\s，,。？?、]+", user_input) if len(w) >= 2][:8]
        hits = retrieve(terms, top_k=2) if terms else []
        kb_context = "\n---\n".join(f"【{h['path']}】{h['snippet']}" for h in hits)
        st.session_state.chat_busy = True
        with st.chat_message("user"):
            st.markdown(user_input)
        with st.chat_message("assistant"):
            with st.spinner("GLM4 思考中…"):
                # 历史窗口：排除本轮已入历史的用户消息，只传之前轮次（避免重复）
                hist = [{"role": m["role"], "content": m["content"]}
                        for m in st.session_state.chat_history[:-1] if m["role"] in ("user", "assistant")]
                r = chat_with_context(hist, user_input, kb_context=kb_context)
            if r["ok"] and r["content"].strip():
                content = r["content"].strip()
                st.markdown(content)
                kb_names = [h["path"] for h in hits]
                if kb_names:
                    st.caption("📎 知识库依据：" + "、".join(kb_names))
                st.session_state.chat_history.append({"role": "assistant", "content": content, "kb_sources": kb_names})
            else:
                st.error(f"模型不可用：{r['error']}（解释降级为 KB 依据 + 模板，不影响复算）")
                st.session_state.chat_history.append({"role": "assistant",
                            "content": f"（模型不可用：{r['error']}）", "kb_sources": []})
        st.session_state.chat_busy = False
        st.rerun()

# ===== 页签 5：审计与修复队列 =====
with tab_tools:  # 支撑工具·审计与修复队列
    audit, queue = load_audit()
    st.subheader(f"审计留痕（六要素，{len(audit)} 条）")
    if audit:
        st.dataframe([dict(zip(["id","业务编号","规则版本","触发原因","接手人","确认时间","结论"], r))
                     for r in audit], width='stretch')
    else:
        st.info("暂无留痕（运行回放后异常单会自动留痕）")
    st.subheader(f"人工修复队列（f33 工作流，{len(queue)} 条）")
    if queue:
        # 状态过滤（标签选择优化：按工作流状态筛选，未关闭单优先看）
        qf1, qf2 = st.columns([1, 3])
        with qf1:
            status_filter = st.selectbox("按状态过滤", ["全部", "pending", "assigned",
                                                         "processing", "closed", "dismissed"],
                                        key="queue_filter")
        filtered = [q for q in queue if status_filter == "全部" or q[3] == status_filter]
        st.dataframe([dict(zip(["id","业务编号","原因","状态","接手人","分配时间","关闭时间","结论","入队时间"], r))
                     for r in filtered], width='stretch')
        # 工作流统计（SLA 时限 + 状态分布）
        from app.core import queue_workflow
        s = queue_workflow.stats()
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("队列总数", s["total"])
        c2.metric("超时未关闭", s["overdue"], delta_color="inverse")
        c3.metric("SLA（小时）", s["sla_hours"])
        c4.metric("平均关闭时长（h）", s["avg_close_hours"] if s["avg_close_hours"] is not None else "—")
        # 角色路由（M2-2 登录实装：签核/批量操作按权限显示，operator 只见只读视图）
        if _has_perm("queue:process"):
            st.markdown("**队列操作（auditor/admin 权限）**")
            _qa1, _qa2 = st.columns(2)
            with _qa1:
                _qa_sel = st.selectbox("选择队列单", [f"#{q[0]} {q[1]}" for q in filtered
                                        if q[3] in ("pending", "assigned", "processing")],
                                  key="qa_sel") if any(q[3] in ("pending","assigned","processing") for q in filtered) else None
            with _qa2:
                _qa_action = st.selectbox("操作", ["assign", "start", "close", "dismiss"], key="qa_action")
            # 结论输入在按钮之前（Streamlit 控件顺序：按钮之后的输入当次点击取不到值）
            _qa_conclusion = st.text_input("结论/理由（close/dismiss 必填）", key="qa_conc",
                                           disabled=_qa_action not in ("close", "dismiss")) if _qa_sel else ""
            if _qa_sel and st.button("执行操作", key="qa_exec"):
                _qa_id = int(_qa_sel.split(" ")[0][1:])
                _qa_fn = {"assign": queue_workflow.assign, "start": queue_workflow.start_processing,
                          "close": queue_workflow.close, "dismiss": queue_workflow.dismiss}[_qa_action]
                _qa_r = (_qa_fn(_qa_id, AUTH["username"], _qa_conclusion)
                        if _qa_action in ("close", "dismiss")
                        else _qa_fn(_qa_id, AUTH["username"]))
                if _qa_r.get("ok"):
                    st.success(f"操作成功：{_qa_r.get('from')} → {_qa_r.get('to')}（操作人 {AUTH['username']}）")
                    st.rerun()
                else:
                    st.error(_qa_r.get("error", "操作失败"))
        else:
            st.info("当前角色（经办人）为只读视图；队列签核/批量操作需 auditor/admin 角色登录。")
        st.caption("状态机：pending → assigned → processing → closed（dismissed 可重新激活）；"
                   "关闭/挂起必填结论，超时单标 overdue。批量与签核需登录（auditor/admin）。")
    else:
        st.info("暂无待修复项")

# ===== 页签 5：监控指标 =====
with tab_tools:  # 支撑工具·监控指标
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
        st.dataframe(tdf, width='stretch')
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