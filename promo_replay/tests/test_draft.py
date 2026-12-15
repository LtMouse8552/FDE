"""pytest 自测：GLM4 草稿生成模块（四步工作流草稿 + 统一结构 + 降级 + 分发）。

运行：JWT_SECRET 不需要；python -m pytest tests/test_draft.py -v
覆盖：
- 统一草稿结构（status 恒 pending_review、字段齐备）
- 无数据路径（规则模板草稿，不调模型）：detect 无异常 / analyze 无矛盾
- 非法步骤分发（error 状态，不抛异常）
- KB 检索接入（有异常时检索到负应付/优惠超额资料）
- 真实模型调用（GLM4 可用时验证草稿生成 + KB 来源 + 待确认项；不可用时 skip）
- 便捷入口 generate_draft 分发正确性

注意：真实模型用例首次调用需加载模型（约 10-50 秒），CI 环境建议 skip。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 保证可 import app 包

import pytest

from app.explain.draft import (generate_draft, DRAFT_GENERATORS, draft_detect,
                        draft_analyze, draft_resolve, draft_review, _draft)
from app.explain.model_client import health


# ===== 一、统一草稿结构 =====

def test_draft_structure_fields():
    """_draft 构造的草稿结构字段齐备，status 恒 pending_review（草稿不自动生效）。"""
    d = _draft("测试草稿", ["kb/a.md"], ["确认项1"], "glm4:9b", 100)
    assert d["status"] == "pending_review", "草稿状态必须恒为 pending_review（须人工确认）"
    for k in ["draft", "kb_sources", "needs_confirm", "model", "status", "latency_ms"]:
        assert k in d, f"草稿缺字段: {k}"
    assert d["draft"] == "测试草稿"
    assert d["kb_sources"] == ["kb/a.md"]
    assert d["needs_confirm"] == ["确认项1"]


# ===== 二、无数据路径（规则模板，不调模型） =====

def test_detect_no_anomalies_template():
    """detect 无异常：规则模板草稿，不调模型（latency=0，model=rule-template）。"""
    d = draft_detect(anomalies=[])
    assert d["status"] == "pending_review"
    assert d["model"] == "rule-template", "无异常应走规则模板不调模型"
    assert d["latency_ms"] == 0
    assert "未检出异常" in d["draft"]
    assert d["needs_confirm"], "应附确认项（回放数据完整性）"


def test_analyze_no_conflicts_template():
    """analyze 无矛盾点：规则模板草稿，提示四来源核对。"""
    d = draft_analyze(conflicts=[])
    assert d["status"] == "pending_review"
    assert d["model"] == "rule-template"
    assert "矛盾点" in d["draft"] or "清晰" in d["draft"]
    assert any("四来源" in n or "Buyer" in n for n in d["needs_confirm"])


# ===== 三、非法步骤分发 =====

def test_invalid_step_returns_error():
    """非法步骤名：返回 error 状态结构，不抛异常。"""
    d = generate_draft("bogus")
    assert d["status"] == "error"
    assert "未知草稿步骤" in d.get("error", "")
    assert d["draft"] is None


def test_generators_registry_complete():
    """生成器注册表齐备四步（detect/analyze/resolve/review）。"""
    assert set(DRAFT_GENERATORS.keys()) == {"detect", "analyze", "resolve", "review"}


def test_generate_draft_dispatch():
    """generate_draft 按步骤名正确分发（无数据路径验证）。"""
    d = generate_draft("detect", anomalies=[])
    assert d["status"] == "pending_review" and d["model"] == "rule-template"
    d2 = generate_draft("analyze", conflicts=[])
    assert d2["status"] == "pending_review"


# ===== 四、KB 检索接入 =====

def test_detect_kb_retrieval():
    """detect 有异常时 KB 检索接入（负应付/优惠超额资料应被命中）。"""
    # 不直接调模型（避免慢），验证检索词逻辑：手动调 retrieve 确认 KB 有对应资料
    from app.explain.kb import retrieve
    hits = retrieve(["负应付", "优惠超额"], top_k=2)
    assert hits, "KB 应含负应付/优惠超额资料（kb/conclusions/）"
    paths = [h["path"] for h in hits]
    assert any("负应付" in p or "优惠超额" in p for p in paths), f"命中资料不符: {paths}"


# ===== 五、真实模型调用（GLM4 可用时） =====

@pytest.fixture(scope="module")
def model_ok():
    """模型服务可用性探测（不可用时真实调用用例 skip）。"""
    return health()["ok"]


def test_draft_detect_real_model(model_ok):
    """detect 真实模型调用：草稿非空 + KB 来源 + 待确认项（GLM4 可用时）。"""
    if not model_ok:
        pytest.skip("本地 GLM4 服务不可用，跳过真实草稿调用")
    anomalies = [{"cart_id": "T-001", "cart_type": "T4",
                  "anomalies": ["DISCOUNT_EXCEED", "HISTORICAL_NEGATIVE"],
                  "payable_original": -10.0, "payable_recomputed": 0.0}]
    d = draft_detect(anomalies=anomalies, baseline={"total_carts": 16})
    assert d["status"] == "pending_review"
    assert d["model"] != "rule-template", "有异常应走真实模型"
    assert d["draft"].strip(), "草稿内容不应为空"
    assert d["kb_sources"], "应附 KB 来源（负应付资料）"
    assert d["needs_confirm"], "应附待人工确认项"
    assert d["latency_ms"] > 0


def test_draft_resolve_real_model(model_ok):
    """resolve 真实模型调用：处理建议草稿含步骤与口径引用。"""
    if not model_ok:
        pytest.skip("本地 GLM4 服务不可用，跳过真实草稿调用")
    item = {"biz_id": "A1-ORD-004", "reason": "零元/负金额脏样本",
            "status": "pending", "anomalies": ["HISTORICAL_NEGATIVE"]}
    d = draft_resolve(item)
    assert d["status"] == "pending_review"
    assert d["draft"].strip()
    assert d["needs_confirm"], "处理建议应附签核确认项"


def test_draft_review_real_model(model_ok):
    """review 真实模型调用：复盘草稿含趋势解读与改进建议。"""
    if not model_ok:
        pytest.skip("本地 GLM4 服务不可用，跳过真实草稿调用")
    d = draft_review(
        recompute_summary={"activities": 2, "carts": 16, "flagged": 6,
                          "negative_detected": ["A1-ORD-004", "A1-ORD-008"]},
        assertions={"a": True, "b": True, "c": True},
        metrics={"detection_rate": 1.0})
    assert d["status"] == "pending_review"
    assert d["draft"].strip()
    assert d["needs_confirm"], "复盘应附结论确认项"


def test_draft_analyze_real_model(model_ok):
    """analyze 真实模型调用：根因分析草稿含矛盾点归纳。"""
    if not model_ok:
        pytest.skip("本地 GLM4 服务不可用，跳过真实草稿调用")
    d = draft_analyze(
        conflicts=["他说已通知但一线说没收到", "两个部门数字口径不一致"],
        interviews=[{"role": "operator"}, {"role": "buyer"}],
        flow_notes="活动规划→规则配置→商品报名→试算→上线审核→复盘")
    assert d["status"] == "pending_review"
    assert d["draft"].strip()
    assert len(d["needs_confirm"]) >= 1


# ===== 六、模型不可用降级（模拟） =====

def test_draft_degrades_when_model_unavailable(monkeypatch):
    """模型不可用时降级为占位草稿（不抛异常、status 仍 pending_review）。"""
    import app.explain.draft as draft_mod
    # mock chat 返回失败（模拟模型离线）
    monkeypatch.setattr(draft_mod, "chat",
                        lambda msgs, **kw: {"ok": False, "content": None, "model": "glm4:9b",
                                            "latency_ms": 5, "error": "模拟离线"})
    d = draft_detect(anomalies=[{"cart_id": "T-001", "cart_type": "T4",
                        "anomalies": ["HISTORICAL_NEGATIVE"],
                        "payable_original": -5.0, "payable_recomputed": 0.0}])
    assert d["status"] == "pending_review", "降级仍须 pending_review（不自动生效）"
    assert "模型不可用" in d["draft"] or "占位" in d["draft"], "降级草稿应明示不可用"
    assert d["needs_confirm"], "降级仍附确认项"