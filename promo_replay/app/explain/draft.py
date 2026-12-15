"""GLM4 草稿生成模块（M1 表现层重做的核心：四步工作流各带一个草稿生成器）。

设计（与设计方案 §3 对齐）：不是"一个聊天框"，而是"每步一个草稿生成器"——
GLM4 在每个工作流步骤产出"待人工确认的草稿"，人改完才生效。

四步草稿：
- draft_detect   ① 发现问题：异常归因草稿（每单可能根因 + 严重度 + 优先处理建议）
- draft_analyze  ② 分析问题：根因分析报告草稿（矛盾点归纳 + 影响链 + 试点价值）
- draft_resolve  ③ 处理问题：处理建议草稿（处理步骤 + 口径引用 + 防复发）
- draft_review   ④ 验证复盘：复盘报告草稿（趋势解读 + 改进建议 + 下一轮发现）

统一草稿结构（与 narrator 输出对齐）：
    {"draft": 正文, "kb_sources": [引用], "needs_confirm": [待确认点],
     "model": 模型名, "status": "pending_review", "latency_ms": 耗时}

红线继承（与 model_client 一致）：
- 草稿仅辅助，不自动生效——status 恒为 pending_review，须人工确认；
- KB 检索不到时明示"无依据"，不编造；
- 每次调用留日志（purpose 标 draft-*）；
- 模型不可用时降级为"规则模板草稿"（不调模型，仍产出结构化草稿）。
"""
from app.explain.kb import retrieve
from app.explain.model_client import chat, _model_cfg


# 草稿统一结构构造（四步共用）
def _draft(draft_text: str, kb_sources: list[str], needs_confirm: list[str],
           model: str, latency_ms: int) -> dict:
    """构造统一草稿结构（status 恒 pending_review：草稿不自动生效）。"""
    return {"draft": draft_text, "kb_sources": kb_sources, "needs_confirm": needs_confirm,
            "model": model, "status": "pending_review", "latency_ms": latency_ms}


# 草稿系统提示词（四步共用的红线约束，各步任务描述由调用方拼入）
_DRAFT_SYSTEM_PROMPT = (
    "你是星澜电商「促销规则与活动复盘」业务核对助手的草稿生成器。"
    "你的产出是【待人工确认的草稿】，不是最终结论。\n"
    "红线约束：\n"
    "- 绝不给出放行、改价、支付、自动审批指令；涉及金额判定与签核时标注「需人工确认」；\n"
    "- 回答必须基于提供的知识库资料；资料未覆盖的内容如实标注「KB 无依据，待人工核对」，不编造；\n"
    "- 分点输出，每点附依据来源（KB 资料名或复算数据）；\n"
    "- 结尾固定列出「待人工确认项」清单。"
)


def _kb_context(terms: list[str], top_k: int = 3) -> tuple[str, list[str]]:
    """KB 检索并拼接上下文（返回 上下文字符串 + 来源资料名列表）。"""
    hits = retrieve(terms, top_k=top_k) if terms else []
    ctx = "\n---\n".join(f"【{h['path']}】{h['snippet']}" for h in hits)
    return ctx, [h["path"] for h in hits]


def _call_llm(purpose: str, task_prompt: str, kb_ctx: str, kb_names: list[str],
             needs_confirm: list[str], max_tokens: int = 400) -> dict:
    """调用 GLM4 生成草稿（四步共用；模型不可用时降级为模板草稿）。

    入参：purpose——日志用途（draft-detect 等）；task_prompt——本步任务描述与数据；
          kb_ctx/needs_confirm——KB 上下文与待确认点；max_tokens——输出上限。
    出参：统一草稿结构；模型失败时 draft 为"模型不可用"提示 + 结构化占位（不阻塞流程）。
    """
    cfg = _model_cfg()                            # 读模型配置（降级时用）
    messages = [{"role": "system", "content": _DRAFT_SYSTEM_PROMPT}]
    if kb_ctx.strip():                           # 有 KB 依据时注入（严格基于资料）
        messages[0]["content"] += ("\n\n【知识库资料】回答必须严格基于以下资料，"
                                    "资料未覆盖的标注「KB 无依据，待人工核对」：\n" + kb_ctx[:2000])
    messages.append({"role": "user", "content": task_prompt})
    r = chat(messages, purpose=purpose, temperature=0.3, max_tokens=max_tokens)
    if r["ok"] and r["content"].strip():         # 成功：真实草稿
        return _draft(r["content"].strip()[:800], kb_names, needs_confirm,
                     r["model"], r["latency_ms"])
    # 降级：模型不可用，产出结构化占位草稿（明示不可用，不编造）
    return _draft(f"（GLM4 模型不可用：{r['error']}。以下为结构化占位草稿，待人工填写。）",
                  kb_names, needs_confirm, cfg["model"], r["latency_ms"])


# ===== ① 发现问题：异常归因草稿 =====

def draft_detect(anomalies: list[dict], baseline: dict | None = None) -> dict:
    """生成异常归因草稿：每单可能根因 + 严重度 + 优先处理建议。

    入参：anomalies——异常单清单 [{"cart_id","cart_type","anomalies","payable_original","payable_recomputed"}]；
          baseline——基线指标（可选，{"total_carts","detection_rate"} 等）。
    出参：统一草稿结构（status=pending_review）。
    """
    if not anomalies:                           # 无异常：直接产出通过草稿（不调模型）
        return _draft("本场复算未检出异常单，断言 A/B/C 全部通过，无需人工归因。",
                     [], ["确认回放数据完整性（两场活动、8 类购物车覆盖）"], "rule-template", 0)
    # 数据摘要（给模型的结构化输入）
    lines = [f"- {a.get('cart_id')}（{a.get('cart_type')}）：异常 {', '.join(a.get('anomalies', []))}，"
               f"原单应付 {a.get('payable_original')} → 复算 {a.get('payable_recomputed')}"
             for a in anomalies[:20]]           # 上限 20 单防 token 爆炸
    terms = ["负应付", "优惠超额", "转人工", "门槛重算"]  # 检索词（异常归因高频口径）
    kb_ctx, kb_names = _kb_context(terms)
    base_line = f"基线：{baseline}" if baseline else "基线：未提供"
    task = ("请为以下异常单生成【归因草稿】：每单给可能根因（基于 KB 规则口径）、"
            "严重度（高/中/低）、建议优先处理顺序。数据：\n" + "\n".join(lines) + f"\n{base_line}")
    return _call_llm("draft-detect", task, kb_ctx, kb_names,
                     ["确认每单根因归属（规则执行/数据缺失/口径歧义）",
                      "确认优先处理顺序与责任人"])


# ===== ② 分析问题：根因分析报告草稿 =====

def draft_analyze(conflicts: list[str], interviews: list[dict] | None = None,
                  flow_notes: str = "") -> dict:
    """生成根因分析报告草稿：矛盾点归纳 + 影响链 + 试点价值判断。

    入参：conflicts——矛盾点清单 ["他说已通知/你说没收到", ...]；
          interviews——访谈记录摘要（可选）；flow_notes——现状流程备注（可选）。
    出参：统一草稿结构。
    """
    if not conflicts:                          # 无矛盾点：产出"证据充分"草稿
        return _draft("多来源核对未发现矛盾点，问题定义清晰，可直接进入需求定义。",
                     [], ["确认四来源（Buyer/Brief/Industry/Operator）是否齐全"], "rule-template", 0)
    terms = ["矛盾", "口径", "根因", "流程差异"]  # 检索词
    kb_ctx, kb_names = _kb_context(terms)
    lines = [f"- 矛盾点：{c}" for c in conflicts[:10]]
    if interviews:
        lines.append(f"访谈覆盖：{len(interviews)} 个角色")
    if flow_notes:
        lines.append(f"流程备注：{flow_notes[:200]}")
    task = ("请基于以下矛盾点与访谈信息生成【根因分析草稿】：\n"
            "1. 矛盾点归纳（哪些是口径差异、哪些是数据缺失、哪些是流程断点）；\n"
            "2. 影响链（从矛盾点到业务损失的传导路径）；\n"
            "3. 试点价值判断（哪个根因最值得先验证）。\n信息：\n" + "\n".join(lines))
    return _call_llm("draft-analyze", task, kb_ctx, kb_names,
                     ["确认根因归属与业务负责人", "确认试点范围与验收口径"])


# ===== ③ 处理问题：处理建议草稿 =====

def draft_resolve(queue_item: dict, history: list[dict] | None = None) -> dict:
    """生成处理建议草稿：处理步骤 + 口径引用 + 防复发建议。

    入参：queue_item——修复队列单 {"biz_id","reason","status","anomalies"}；
          history——历史同类处理记录（可选）。
    出参：统一草稿结构。
    """
    biz_id = queue_item.get("biz_id", "未知")
    reason = queue_item.get("reason", "未说明")
    terms = [reason[:20], "处理", "口径", "防复发"]  # 检索词（含原因关键词）
    kb_ctx, kb_names = _kb_context(terms)
    hist_line = ""
    if history:                               # 有历史同类：附参考
        last = history[-1]
        hist_line = f"\n历史同类处理：{last.get('conclusion', '无结论')}（{last.get('handler', '未记名')}）"
    task = (f"请为修复队列单 {biz_id} 生成【处理建议草稿】：\n"
            f"1. 处理步骤（按顺序，每步标注需谁确认）；\n"
            f"2. 口径引用（KB 资料中的规则口径，无则标注待人工核对）；\n"
            f"3. 防复发建议（规则/数据/流程层面）。\n"
            f"单据信息：原因={reason}，状态={queue_item.get('status')}{hist_line}")
    return _call_llm("draft-resolve", task, kb_ctx, kb_names,
                     ["确认处理步骤执行人与签核人", "确认口径引用是否有效（规则版本）"])


# ===== ④ 验证复盘：复盘报告草稿 =====

def draft_review(recompute_summary: dict, assertions: dict, metrics: dict | None = None) -> dict:
    """生成复盘报告草稿：趋势解读 + 改进建议 + 下一轮发现。

    入参：recompute_summary——复算汇总 {"activities","carts","flagged","negative_detected"}；
          assertions——断言结果 {"a","b","c"}（bool）；metrics——指标（可选，检出率/模型成功率等）。
    出参：统一草稿结构。
    """
    terms = ["复盘", "断言", "负应付", "改进"]  # 检索词
    kb_ctx, kb_names = _kb_context(terms)
    a_line = "、".join(f"断言{k.upper()}={'通过' if v else '未通过'}" for k, v in assertions.items())
    m_line = f"指标：{metrics}" if metrics else "指标：未提供"
    task = (f"请生成【复盘报告草稿】：\n"
            f"1. 趋势解读（本场回放结果与基线对比）；\n"
            f"2. 改进建议（规则/数据/流程/模型层面，分点）；\n"
            f"3. 下一轮发现（值得继续验证的问题与证据需求）。\n"
            f"数据：活动 {recompute_summary.get('activities')} 场、单量 {recompute_summary.get('carts')}、"
            f"异常 {recompute_summary.get('flagged')}、负应付检出 {len(recompute_summary.get('negative_detected', []))}；"
            f"{a_line}；{m_line}")
    return _call_llm("draft-review", task, kb_ctx, kb_names,
                     ["确认复盘结论与改进责任人", "确认下一轮立项依据与复核时间"])


# ===== 便捷入口：按步骤名分发 =====

DRAFT_GENERATORS = {
    "detect": draft_detect,      # ① 发现问题
    "analyze": draft_analyze,    # ② 分析问题
    "resolve": draft_resolve,    # ③ 处理问题
    "review": draft_review,      # ④ 验证复盘
}


def generate_draft(step: str, **kwargs) -> dict:
    """按步骤名生成草稿（界面/桥接统一入口）。

    入参：step——detect/analyze/resolve/review；kwargs——对应函数的参数。
    出参：统一草稿结构。
    失败行为：step 非法返回错误结构（不抛异常）。
    """
    fn = DRAFT_GENERATORS.get(step)
    if fn is None:
        return {"draft": None, "kb_sources": [], "needs_confirm": [],
                "model": None, "status": "error",
                "error": f"未知草稿步骤: {step}（可选 detect/analyze/resolve/review）",
                "latency_ms": 0}
    return fn(**kwargs)