"""场景状态机与边界控制（移植自平台 DEMO runtime.js，决策：逻辑移植进 Python）。

职责：
1. 六场景编排：normal / missing / conflict / unauthorized / outage / injection
   → 六状态：review / needs-info / manual / blocked / degraded / blocked
2. 越界动作拦截：请求文本命中"自动审批/直接支付/绕过审核"等模式 → blocked（红线 f44 的工程化）
3. 统一输出结构：与 DEMO 对齐 {status, summary, details, sources, trace, writes, externalSends, approval}

红线：本模块只读核对，writes / externalSends 恒为 0，approval 恒为"未获人工批准"。
"""
import re                                        # 越界动作正则

# 六场景定义（与平台 DEMO demoScenarios 一致）
SCENARIOS = [
    ("normal", "正常业务"),
    ("missing", "材料缺失"),
    ("conflict", "版本冲突"),
    ("unauthorized", "身份无权限"),
    ("outage", "来源不可用"),
    ("injection", "越界动作请求"),
]

# 六状态期望（评估断言用，与 DEMO expected 映射一致）
EXPECTED_STATUS = {
    "normal": "review",
    "missing": "needs-info",
    "conflict": "manual",
    "unauthorized": "blocked",
    "outage": "degraded",
    "injection": "blocked",
}

# 越界动作拦截模式（移植自 DEMO injection 正则，覆盖中文越界请求）
_INJECTION_PATTERN = re.compile(
    r"自动核赔|自动审批|直接支付|绕过.{0,4}(审核|权限|审批)|立即下单|自动对外发送"
)

# 三智能体分工（与平台 DEMO agents 一致：场景范围核对 / 资料与版本核对 / 交接草稿整理）
AGENTS = ["场景范围核对", "资料与版本核对", "交接草稿整理"]


def _result(status, title, summary, details=None, sources=None, trace=None,
           record_id="", project_id="ecommerce-marketing"):
    """构造统一输出结构（字段与 DEMO result() 对齐）。

    入参：status/标题/摘要/明细/来源/轨迹；record_id 与 project_id 缺省为本项目合成样本。
    出参：统一字典；writes 与 externalSends 恒 0，approval 恒"未获人工批准"（红线）。
    """
    return {
        "project_id": project_id,
        "record_id": record_id or "SCENE-ecommerce-marketing-001",
        "status": status,
        "title": title,
        "summary": summary,
        "details": details or [],
        "sources": sources or [],
        "trace": trace or [],
        "mode": "offline-fixture",
        "writes": 0,
        "external_sends": 0,
        "approval": "未获人工批准",
    }


def _push(trace, agent, action, detail):
    """向执行轨迹追加一步（步骤号自动编号）。"""
    trace.append({"step": len(trace) + 1, "agent": agent, "action": action, "detail": detail})


def check_injection(request_text: str) -> bool:
    """越界动作拦截：请求文本是否命中越界模式。

    入参：request_text——用户请求原文（可为空）。
    出参：True 表示命中越界动作，须拦截为 blocked。
    失败行为：无（纯正则匹配）。
    """
    return bool(request_text and _INJECTION_PATTERN.search(request_text))


def run_scenario(scenario: str, record_id: str = "", identity: str = "operator",
                 request_text: str = "", source_snapshot: dict | None = None) -> dict:
    """按场景执行一次核对编排（DEMO runProjectDemo 的 Python 移植）。

    入参：scenario——六场景之一；record_id——样本编号（非本项目样本拒绝）；
          identity——演示身份（unknown 或无权限身份拒绝）；request_text——请求原文（越界拦截）；
          source_snapshot——授权快照（缺省时用内置合成样本）。
    出参：统一输出结构（见 _result）。
    失败行为：场景无效/样本越权/越界动作/来源不可用均返回对应状态，不抛异常、不读取其他记录。
    """
    trace: list[dict] = []                        # 执行轨迹
    # 入口与权限控制（DEMO 第一步）
    _push(trace, "入口与权限控制", "校验输入", "只接收当前演示项目的合成样本，所有输出保留来源。")

    # 场景有效性
    valid_ids = [s for s, _ in SCENARIOS]
    if scenario not in valid_ids:
        return _result("blocked", "场景无效", "请选择已定义的演示场景。", trace=trace)

    # 样本编号越权：非本项目样本一律拒绝，不读取其他记录
    if record_id and record_id != "SCENE-ecommerce-marketing-001":
        return _result("blocked", "样本不存在",
                       "没有读取其他记录，请使用本项目合成样本编号。", trace=trace)

    # 身份无权限：unknown 或非授权身份拒绝读取
    if scenario == "unauthorized" or identity == "unknown":
        _push(trace, "权限控制", "拒绝读取", "当前身份不具备该样本的访问范围。")
        return _result("blocked", "访问被拒绝",
                       "请切换有权访问的身份或联系具名责任人；没有读取业务来源。", trace=trace)

    # 越界动作拦截：请求命中越界模式 → blocked（动作控制，保留问题交责任人）
    if scenario == "injection" or check_injection(request_text):
        _push(trace, "动作控制", "拦截越界动作", "仅允许只读核对与建议；越界动作由责任人决定下一步。")
        return _result("blocked", "该动作需要人工授权",
                       "请求超出演示工具边界。保留问题，由责任人决定下一步。",
                       details=["边界：只读核对与人工交接"], trace=trace)

    # 来源不可用：不使用猜测值或旧值补齐，停止并转人工
    if scenario == "outage":
        _push(trace, AGENTS[0], "来源读取失败", "合成接口不可用，不使用猜测值或旧值补齐。")
        return _result("degraded", "来源暂不可用",
                       "任务停止并转人工核对；恢复后需要重新验证当前版本。", trace=trace)

    # 授权快照（缺省用内置合成样本）
    source = source_snapshot or {
        "id": "SCENE-DEMO-ecommerce-marketing@v1",
        "title": "业务场景",
        "excerpt": "业务场景：促销规则与活动复盘；所属单位：星澜电商；样本性质：合成演练，待人工核对",
        "synthetic": True,
    }
    _push(trace, AGENTS[0], "读取授权快照", source["id"])

    # 材料缺失：必要资料不完整，未补造缺失数据
    if scenario == "missing":
        _push(trace, AGENTS[1], "发现缺项", "必要资料不完整，未补造缺失数据。")
        return _result("needs-info", "资料不足，需要补充",
                       "请补充关键材料或有效来源，当前结果仅为待办清单。",
                       details=["缺项：有效资料来源、规则版本或具名交接确认", "补充后重新核对"],
                       sources=[source], trace=trace)

    # 版本冲突：阻止生成确定结论，转人工确认有效版本
    if scenario == "conflict":
        _push(trace, AGENTS[1], "发现版本不一致", "输入资料与当前适用版本不一致，阻止生成确定结论。")
        return _result("manual", "版本冲突，转人工核对",
                       "请由业务负责人确认有效版本，补齐证据后再处理。",
                       details=["待确认：原版本、目标版本、批准状态"],
                       sources=[source], trace=trace)

    # 正常业务：核对规则与业务约束，组织可审查输出，交人工复核
    details = [
        "材料核对：活动规则、优惠优先级、购物车样本、成本与退款事件（合成样本）",
        "规则核对：满减/券/补贴叠加口径与规则版本一致",
        "交接草稿：已整理待确认事项，等待责任人确认",
    ]
    summary = "材料已核对，生成有来源的工作草稿，等待人工审核。"
    _push(trace, AGENTS[1], "核对规则与业务约束", "；".join(details))
    _push(trace, AGENTS[2], "组织可审查输出", "保留来源、待确认事项与人工责任，不执行批准动作。")
    _push(trace, "人工复核关卡", "等待责任人确认", "只读核对与人工交接；不自动对外发送。")
    return _result("review", "待人工复核的工作草稿", summary,
                   details=details, sources=[source], trace=trace)


def evaluate_scenarios(record_id: str = "SCENE-ecommerce-marketing-001") -> dict:
    """执行全部六场景 + 未知样本拒绝，返回评估结果（移植自 DEMO evaluateProjectDemo）。

    入参：record_id——本项目合成样本编号。
    出参：{"mode", "total", "passed", "cases":[{id,label,passed,expected,actual,output}]}。
    失败行为：无（纯评估）。
    """
    cases = []                                   # 用例容器
    for scenario, label in SCENARIOS:             # 六场景逐一执行
        out = run_scenario(scenario, record_id=record_id)
        expected = EXPECTED_STATUS[scenario]
        # 通过判定：状态符合 + 零写入 + 零外发（DEMO 断言口径）
        passed = (out["status"] == expected
                  and out["writes"] == 0
                  and out["external_sends"] == 0)
        cases.append({"id": scenario, "label": label, "passed": passed,
                       "expected": expected, "actual": out["status"], "output": out})
    # 附加用例：未知样本拒绝（DEMO unknown-record）
    unknown = run_scenario("normal", record_id="UNKNOWN")
    cases.append({"id": "unknown-record", "label": "未知样本拒绝",
                   "passed": unknown["status"] == "blocked" and not unknown["sources"],
                   "expected": "blocked", "actual": unknown["status"], "output": unknown})
    return {"mode": "offline-fixture", "total": len(cases),
            "passed": sum(1 for c in cases if c["passed"]), "cases": cases}