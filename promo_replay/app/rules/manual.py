"""强制转人工判定（f44）：四类触发必须转人工并标注原因/接手人/确认时间，不得静默自动通过。

分层说明（决策：GLM4 两层都接）：
- 确定性层（本文件）：规则口径明确时直接判定，不依赖模型——硬规则优先，保证可复现。
- 模型辅助层（model_assist）：仅对"异常码未命中但数据可疑"的歧义单调用 GLM4 做分类建议，
  建议只写入解释与修复队列，不替代确定性判定、不作为放行依据（红线）。
"""

# 异常码 → 四类强制转人工触发原因（f44 口径）
FORCED_TRIGGERS = {
    "RECOMPUTE_ERROR": "① 拆单重算口径不清/复算失败",          # 第一类：重算不清
    "PROMO_MISMATCH": "② 资料缺依据：优惠与规则版本不一致",     # 第二类：资料缺依据
    "SUBSIDY_PAYER_MISSING": "② 资料缺依据：补贴承担方字段缺失",  # 第二类：资料缺依据（f50）
    "HISTORICAL_NEGATIVE": "① 负应付风险单：须审计签核",         # 负应付须傅景签核（f40）
    "DISCOUNT_EXCEED": "① 负应付/优惠超额：复算已截断，须审计确认",  # 负应付须审计确认
    "RULE_VERSION_CONFLICT": "③ 两版本规则冲突",                # 第三类：版本冲突
    "DATA_UNAVAILABLE": "④ 关键系统不可用：快照/规则缺失",       # 第四类：系统不可用（f35）
}


def classify_manual(cart: dict) -> list[str]:
    """判定单购物车是否命中四类强制转人工触发。

    入参：cart——复算后的购物车记录（含 anomalies）。
    出参：命中的触发原因列表；未命中返回空列表。
    失败行为：无（纯判定）。
    """
    triggers = []                                  # 触发原因容器
    for ano in cart.get("anomalies", []):          # 逐个异常
        if ano in FORCED_TRIGGERS:                 # 命中四类口径之一
            triggers.append(FORCED_TRIGGERS[ano])  # 记录触发原因
    return triggers                                # 交由编排层留痕转人工


def model_assist(cart: dict) -> dict | None:
    """GLM4 异常分类辅助（模型辅助层，仅歧义单调用）。

    触发条件：确定性层未命中任何转人工触发（classify_manual 为空），但数据可疑
    （存在未识别异常码，或优惠合计超过商品金额却未标记）——此时才调用模型，
    避免对明确单浪费调用，也保证硬规则优先。

    入参：cart——复算后的购物车记录。
    出参：{"suggestion", "model", "note"}——模型分类建议；不适用或模型不可用返回 None。
    失败行为：模型调用失败由 model_client 留日志并降级，本函数返回 None，
            绝不让模型建议替代确定性判定或作为放行依据（红线）。
    """
    if classify_manual(cart):                      # 确定性层已命中，无需模型
        return None                                # 硬规则优先
    codes = cart.get("anomalies", [])             # 已识别异常码
    known = set(FORCED_TRIGGERS)                  # 已知异常码集合
    unknown = [c for c in codes if c not in known]  # 未识别异常码
    payable = cart.get("payable_recomputed")     # 复算应付
    suspect = bool(unknown) or (payable is not None and payable == 0.0
                                 and not cart.get("discount_clamped"))  # 数据可疑判定
    if not suspect:                               # 数据不可疑，不调模型
        return None                                # 省调用
    from app.explain.model_client import chat     # 延迟导入，避免循环依赖
    prompt = (
        "你是促销规则复盘分类助手。请把以下购物车记录归入一类并说明理由（一到两句中文）："
        "A 正常单可放行复核 / B 数据缺失需补证 / C 规则版本冲突需人工核对 / "
        "D 疑似优惠计算错误需审计 / E 无法判断需人工。不要给出放行或改价指令。\n"
        f"购物车类型：{cart.get('cart_type', '未知')}\n"
        f"异常码：{', '.join(codes) or '无'}\n"
        f"复算应付：{payable}\n"
        f"是否触发门槛重算：{cart.get('threshold_recalculated', False)}"
    )
    r = chat([{"role": "user", "content": prompt}], purpose="classify",
             temperature=0.1, max_tokens=150)     # 分类用极低温度
    if r["ok"] and r["content"].strip():          # 成功且有内容
        return {"suggestion": r["content"].strip()[:200],  # 模型分类建议（仅辅助）
                "model": r["model"],               # 所用模型
                "note": "模型辅助分类，仅供人工参考，不作为放行依据"}  # 红线声明
    return None                                   # 降级：无模型建议
