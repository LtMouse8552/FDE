"""pytest 自测：复算引擎边界用例 + 监控指标链路。

运行：python -m pytest tests/test_edge_and_metrics.py -v
覆盖：
- 复算边界：浮点精度（0.1+0.2 类）、极端金额（超大/零/负）、规则缺失、门槛临界值
- 门槛重算边界：恰好达门槛、退款后恰好低于门槛、全额回退策略
- 指标链路：record_run 落库、detection_stats 聚合、model_stats 窗口过滤
- 检出率口径：历史负应付 100% 检出（断言 C 的数据源验证）

注意：指标测试用临时库（module 级重定向 + teardown 恢复），不污染生产 data/。
"""
import sys
import json
import sqlite3
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 保证可 import app/harness

import pytest

from app.rules.engine import recompute_cart        # 复算引擎入口
from app.rules.checks import check_cart             # 单购物车复算与异常判定
from app.rules.refund import recompute_after_refund, find_promo  # 门槛重算

# 测试用规则版本（与 data/sample/rules.json 同构）
RULES = {
    "rule_version": "R-TEST",
    "threshold_promos": [
        {"promo_id": "TH-300-50", "threshold": 300.00, "discount": 50.00,
         "refund_policy": "proportional"},
        {"promo_id": "TH-200-FULL", "threshold": 200.00, "discount": 30.00,
         "refund_policy": "full"},
    ],
}


def _cart(**kw) -> dict:
    """构造测试购物车（缺省字段补齐，关键字覆盖）。"""
    base = {"cart_id": "T-001", "cart_type": "T1", "goods_total": 100.00,
            "promo_id": None, "promo_discount": 0.00, "coupon_discount": 0.00,
            "subsidy": 0.00, "refund_amount": 0.00, "subsidy_payer": "platform",
            "payable_original": 100.00, "rule_version": "R-TEST"}
    base.update(kw)
    return base


# ===== 一、浮点精度边界 =====

def test_float_precision_no_drift():
    """浮点精度：0.1+0.2 类金额复算不产生精度漂移（容差 0.001 内）。"""
    cart = _cart(goods_total=0.30, coupon_discount=0.10, subsidy=0.10,
                 payable_original=0.10)
    r = check_cart(cart, RULES)
    # 0.30 - 0.10 - 0.10 = 0.10，浮点运算可能得 0.09999999999999999
    assert abs(r["payable_recomputed"] - 0.10) < 0.001, f"精度漂移: {r['payable_recomputed']}"
    assert r["payable_recomputed"] >= 0, "复算应付不得为负"


def test_float_precision_many_discounts():
    """浮点精度：多笔小额优惠叠加不漂移。"""
    cart = _cart(goods_total=100.00, coupon_discount=33.33, subsidy=33.33,
                 payable_original=33.34)
    r = check_cart(cart, RULES)
    # 100 - 33.33 - 33.33 = 33.34
    assert abs(r["payable_recomputed"] - 33.34) < 0.001, f"精度漂移: {r['payable_recomputed']}"


# ===== 二、极端金额边界 =====

def test_zero_goods_no_crash():
    """零元购物车：不崩溃、应付为零、不误报异常。"""
    cart = _cart(goods_total=0.00, payable_original=0.00)
    r = check_cart(cart, RULES)
    assert r["payable_recomputed"] == 0.0
    assert not r["negative_flag"]


def test_negative_goods_original_flagged():
    """历史原单应付为负：100% 检出（HISTORICAL_NEGATIVE）。"""
    cart = _cart(goods_total=100.00, payable_original=-50.00)
    r = check_cart(cart, RULES)
    assert "HISTORICAL_NEGATIVE" in r["anomalies"]
    assert r["negative_flag"] == 1
    assert r["payable_recomputed"] >= 0, "复算输出不得为负（断言 C 前半）"


def test_discount_exceed_clamped_to_zero():
    """优惠超额：复算截断为 0 并检出 DISCOUNT_EXCEED（断言 C 前半）。"""
    cart = _cart(goods_total=100.00, coupon_discount=80.00, subsidy=50.00,
                 payable_original=-30.00)
    r = check_cart(cart, RULES)
    assert "DISCOUNT_EXCEED" in r["anomalies"]
    assert r["payable_recomputed"] == 0.0, "超额应截断为 0"
    assert r["discount_clamped"] is True


def test_very_large_amounts():
    """超大金额：万元级复算正确（不溢出、不丢精度）。"""
    cart = _cart(goods_total=999999.99, coupon_discount=1000.00,
                 payable_original=998999.99)
    r = check_cart(cart, RULES)
    assert abs(r["payable_recomputed"] - 998999.99) < 0.01


def test_exact_zero_payable_boundary():
    """恰好应付为零：优惠合计等于商品金额，不报超额（边界值）。"""
    cart = _cart(goods_total=100.00, coupon_discount=60.00, subsidy=40.00,
                 payable_original=0.00)
    r = check_cart(cart, RULES)
    assert r["payable_recomputed"] == 0.0
    assert "DISCOUNT_EXCEED" not in r["anomalies"], "恰好为零不算超额"
    assert not r["discount_clamped"]


# ===== 三、门槛重算边界 =====

def test_threshold_exactly_met():
    """恰好达门槛（300.00）：优惠保留，不触发重算。"""
    cart = _cart(goods_total=300.00, promo_id="TH-300-50", promo_discount=50.00,
                 refund_amount=0.00, payable_original=250.00)
    r = recompute_after_refund(cart, RULES)
    assert r["recalculated"] is False
    assert r["promo_discount"] == 50.00, "无退款不重算"


def test_refund_drops_below_threshold_proportional():
    """退款后低于门槛（proportional）：按比例回退。"""
    cart = _cart(goods_total=400.00, promo_id="TH-300-50", promo_discount=50.00,
                 refund_amount=200.00)
    r = recompute_after_refund(cart, RULES)
    assert r["recalculated"] is True
    # 退款后 200 < 门槛 300 → 按比例：50 * 200/400 = 25.0
    assert abs(r["promo_discount"] - 25.00) < 0.001, f"比例回退错误: {r['promo_discount']}"


def test_refund_still_above_threshold():
    """退款后仍达门槛：优惠保留（T2 场景）。"""
    cart = _cart(goods_total=500.00, promo_id="TH-300-50", promo_discount=50.00,
                 refund_amount=50.00)
    r = recompute_after_refund(cart, RULES)
    assert r["recalculated"] is False
    assert r["promo_discount"] == 50.00


def test_full_refund_policy():
    """全额回退策略（full）：退款后低于门槛则优惠清零。"""
    cart = _cart(goods_total=250.00, promo_id="TH-200-FULL", promo_discount=30.00,
                 refund_amount=100.00)
    r = recompute_after_refund(cart, RULES)
    assert r["recalculated"] is True
    assert r["promo_discount"] == 0.0, "full 策略应清零"


def test_missing_rule_version_no_fabrication():
    """规则版本缺失：保留原值并标注待人工确认（不臆造口径）。"""
    cart = _cart(goods_total=400.00, promo_id="TH-UNKNOWN", promo_discount=50.00,
                 refund_amount=200.00)
    r = recompute_after_refund(cart, RULES)
    assert r["recalculated"] is False
    assert r["promo_discount"] == 50.00, "缺规则保留原值"
    assert "待人工确认" in r["note"], "缺规则须标注待人工"


def test_full_refund_amount():
    """全额退款：退款后金额为零，proportional 回退后优惠为零。"""
    cart = _cart(goods_total=400.00, promo_id="TH-300-50", promo_discount=50.00,
                 refund_amount=400.00)
    r = recompute_after_refund(cart, RULES)
    assert r["recalculated"] is True
    assert r["promo_discount"] == 0.0, "全额退款优惠应清零"


# ===== 四、异常判定边界 =====

def test_subsidy_missing_payer_flagged():
    """补贴承担方缺失：检出 SUBSIDY_PAYER_MISSING（f50，不强算转人工）。"""
    cart = _cart(goods_total=150.00, subsidy=20.00)
    del cart["subsidy_payer"]                     # 删掉承担方字段
    r = check_cart(cart, RULES)
    assert "SUBSIDY_PAYER_MISSING" in r["anomalies"]


def test_subsidy_zero_no_payer_required():
    """补贴为零：缺承担方字段不报异常（零补贴无需承担方）。"""
    cart = _cart(goods_total=100.00, subsidy=0.00)
    del cart["subsidy_payer"]
    r = check_cart(cart, RULES)
    assert "SUBSIDY_PAYER_MISSING" not in r["anomalies"]


def test_promo_mismatch_detected():
    """规则执行偏差：原单满减与规则定义不一致检出 PROMO_MISMATCH。"""
    cart = _cart(goods_total=400.00, promo_id="TH-300-50", promo_discount=99.00,  # 规则定义 50
                 payable_original=301.00)
    r = check_cart(cart, RULES)
    assert "PROMO_MISMATCH" in r["anomalies"]


def test_engine_isolates_exception():
    """复算异常隔离：坏数据不崩溃整场，转 RECOMPUTE_ERROR 交人工。"""
    bad_cart = _cart(goods_total="not-a-number")  # 类型错误触发异常
    r = recompute_cart(bad_cart, RULES)
    assert any(a.startswith("RECOMPUTE_ERROR") for a in r["anomalies"])
    assert r["payable_recomputed"] is None, "未能复算须为 None（转人工）"


# ===== 五、指标链路（临时库隔离） =====

@pytest.fixture(scope="module")
def metrics_env(tmp_path_factory):
    """指标环境：临时回放库 + 指标库重定向（module 级，teardown 恢复）。"""
    tmp = tmp_path_factory.mktemp("metrics")
    db_path = str(tmp / "replay.db")
    import app.core.config as cfg_mod
    old_cache = cfg_mod._CONFIG
    cfg_mod._CONFIG = {"app": {"db_path": db_path}, "data": {"sample_dir": "data/sample"}}
    try:
        yield {"db": db_path, "tmp": tmp}
    finally:
        cfg_mod._CONFIG = old_cache


def test_record_run_and_trend(metrics_env):
    """record_run 落库 + replay_trend 读取（指标写读往返）。"""
    from app.core import metrics
    # 指标库路径跟随回放库目录（同目录 metrics.db）
    metrics.init_metrics()
    metrics.record_run(activities=2, carts=16, flagged=6, negative=4,
                       a=True, b=True, c=True, duration_ms=100, data_dir="data/sample")
    trend = metrics.replay_trend(limit=5)
    assert len(trend) >= 1
    latest = trend[0]
    assert latest["activities"] == 2 and latest["carts"] == 16
    assert latest["assert_a"] == 1 and latest["assert_c"] == 1


def test_detection_stats_from_replay(metrics_env):
    """detection_stats 聚合：写回放记录后检出率可算。"""
    from app.core import metrics
    from app.core.db import init_db
    init_db(metrics_env["db"])
    conn = sqlite3.connect(metrics_env["db"])
    try:
        # 造 4 单：2 单历史负应付（均检出）、2 单正常（7 列对齐 replay_records DDL）
        ins = ("INSERT INTO replay_records (activity_id, cart_id, cart_type, payable_original, "
               "payable_recomputed, negative_flag, rule_version) VALUES (?,?,?,?,?,?,?)")
        conn.execute(ins, ("ACT-T", "C-001", "T4", -10.0, 0.0, 1, "R-TEST"))
        conn.execute(ins, ("ACT-T", "C-002", "T4", -5.0, 0.0, 1, "R-TEST"))
        conn.execute(ins, ("ACT-T", "C-003", "T1", 100.0, 100.0, 0, "R-TEST"))
        conn.execute(ins, ("ACT-T", "C-004", "T1", 50.0, 50.0, 0, "R-TEST"))
        conn.commit()
    finally:
        conn.close()
    d = metrics.detection_stats()
    assert d["total_carts"] == 4
    assert d["negative_original"] == 2
    assert d["negative_detected"] == 2
    assert d["detection_rate"] == 1.0, "历史负应付应 100% 检出"


def test_model_stats_window(metrics_env):
    """model_stats 窗口过滤：近 24h 有数据、超大窗口含更多（或全零不崩溃）。"""
    from app.core import metrics
    m = metrics.model_stats(hours=24)
    assert m["window_hours"] == 24
    # 结构完整性（无论有无数据都应返回全键）
    for k in ["total", "success", "success_rate", "avg_latency_ms",
             "prompt_tokens", "completion_tokens", "by_purpose"]:
        assert k in m


def test_metrics_overview_structure(metrics_env):
    """overview 三类指标聚合结构完整。"""
    from app.core import metrics
    ov = metrics.overview()
    assert "replay" in ov and "model" in ov and "detection" in ov
    assert "recent_runs" in ov["replay"] and "trend" in ov["replay"]