"""pytest 自测：快照导入契约（M2 数据层补强）。

运行：python -m pytest tests/test_snapshot_contract.py -v
覆盖：
- schema 校验：合法快照通过、缺字段/类型错/金额负值/规则不一致拦截
- 业务规则一致性：cart_type 枚举、promo_id 交叉校验、补贴承担方缺失警告
- 导入器：落盘 data/snapshots/、字段缺口登记修复队列、校验失败不落盘
- 样例转快照：现有样例符合契约（0 错误）、migrate 链路跑通
- 边界：空 activities、非 dict 快照、int→float 宽容转换

注意：导入测试用临时目录（tmp_path），不污染生产 data/snapshots/。
"""
import sys
import json
import sqlite3
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 保证可 import app 包

import pytest

from app.replay.snapshot_contract import (validate_snapshot, import_snapshot,
                            sample_to_snapshot, migrate_sample_to_snapshots,
                            VALID_CART_TYPES, ORDER_REQUIRED)

# 合法快照样例（对照 data/sample/sample_activities.json 结构）
GOOD_SNAPSHOT = {
    "snapshot_time": "2026-11-19T10:00:00+08:00",
    "activities": [{
        "activity_id": "ACT-T1", "rule_version": "R-TEST",
        "orders": [{
            "biz_id": "T1-ORD-001", "cart_type": "T1", "goods_total": 188.0,
            "promo_id": None, "promo_discount": 0.0, "coupon_discount": 0.0,
            "subsidy": 0.0, "refund_amount": 0.0, "subsidy_payer": "platform",
            "payable_original": 188.0,
        }],
    }],
}
GOOD_RULES = {
    "rule_version": "R-TEST",
    "threshold_promos": [{"promo_id": "TH-300-50", "threshold": 300.0,
                         "discount": 50.0, "refund_policy": "proportional"}],
}


# ===== 一、schema 校验 =====

def test_good_snapshot_passes():
    """合法快照：0 错误通过（int→float 宽容、字段齐备）。"""
    rep = validate_snapshot(GOOD_SNAPSHOT, GOOD_RULES)
    assert rep["ok"], f"合法快照被误拦: {rep['errors']}"
    assert rep["stats"]["activities"] == 1 and rep["stats"]["orders"] == 1


def test_missing_required_field_blocked():
    """缺必填字段（biz_id）：硬错误拦截。"""
    bad = json.loads(json.dumps(GOOD_SNAPSHOT))
    del bad["activities"][0]["orders"][0]["biz_id"]
    rep = validate_snapshot(bad, GOOD_RULES)
    assert not rep["ok"]
    assert any("biz_id" in e for e in rep["errors"])


def test_negative_amount_blocked():
    """金额负值（goods_total<0）：硬错误（payable_original 例外可负）。"""
    bad = json.loads(json.dumps(GOOD_SNAPSHOT))
    bad["activities"][0]["orders"][0]["goods_total"] = -5.0
    rep = validate_snapshot(bad, GOOD_RULES)
    assert not rep["ok"]
    assert any("goods_total" in e and "负" in e for e in rep["errors"])


def test_payable_original_can_be_negative():
    """payable_original 为负（历史负应付真实记录）：不报错（断言 C 数据源）。"""
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    snap["activities"][0]["orders"][0]["payable_original"] = -10.0
    rep = validate_snapshot(snap, GOOD_RULES)
    assert rep["ok"], f"历史负应付单被误拦: {rep['errors']}"


def test_int_to_float_coercion():
    """int 传入 float 字段：宽容转换不报错（JSON 数字无类型区分）。"""
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    snap["activities"][0]["orders"][0]["goods_total"] = 100     # int 而非 float
    rep = validate_snapshot(snap, GOOD_RULES)
    assert rep["ok"], f"int→float 转换失败: {rep['errors']}"


def test_wrong_type_blocked():
    """类型错误（goods_total 为字符串）：硬错误拦截。"""
    bad = json.loads(json.dumps(GOOD_SNAPSHOT))
    bad["activities"][0]["orders"][0]["goods_total"] = "abc"
    rep = validate_snapshot(bad, GOOD_RULES)
    assert not rep["ok"]
    assert any("类型错误" in e for e in rep["errors"])


def test_non_dict_snapshot_blocked():
    """非 dict 快照（如 list）：硬错误，不抛异常。"""
    rep = validate_snapshot(["not", "a", "dict"], GOOD_RULES)
    assert not rep["ok"]
    assert rep["errors"]


def test_unknown_cart_type_warning():
    """未知购物车类别（T9）：警告不阻塞（f33 进修复队列）。"""
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    snap["activities"][0]["orders"][0]["cart_type"] = "T9"
    rep = validate_snapshot(snap, GOOD_RULES)
    assert rep["ok"], "未知类别应仅警告不阻塞"
    assert rep["stats"]["unknown_cart_type"] == 1
    assert any("T9" in w for w in rep["warnings"])


def test_subsidy_missing_payer_warning():
    """有补贴但缺承担方（f50）：警告 + 统计计数。"""
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    od = snap["activities"][0]["orders"][0]
    od["subsidy"] = 20.0
    del od["subsidy_payer"]
    rep = validate_snapshot(snap, GOOD_RULES)
    assert rep["ok"]
    assert rep["stats"]["subsidy_missing_payer"] == 1
    assert any("subsidy_payer" in w for w in rep["warnings"])


def test_rule_version_mismatch_warning():
    """活动 rule_version 与规则文件不一致：警告（不阻塞，交规则版本管理）。"""
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    snap["activities"][0]["rule_version"] = "R-OTHER"
    rep = validate_snapshot(snap, GOOD_RULES)
    assert rep["ok"]
    assert any("不一致" in w for w in rep["warnings"])


def test_promo_id_not_in_rules_warning():
    """promo_id 不在规则版本中：警告（缺规则不判错，f35 红线）。"""
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    snap["activities"][0]["orders"][0]["promo_id"] = "TH-UNKNOWN"
    rep = validate_snapshot(snap, GOOD_RULES)
    assert rep["ok"]
    assert any("TH-UNKNOWN" in w for w in rep["warnings"])


def test_rules_discount_exceeds_threshold_blocked():
    """规则 discount > threshold：硬错误（业务规则一致性）。"""
    bad_rules = json.loads(json.dumps(GOOD_RULES))
    bad_rules["threshold_promos"][0]["discount"] = 500.0   # > threshold 300
    rep = validate_snapshot(GOOD_SNAPSHOT, bad_rules)
    assert not rep["ok"]
    assert any("discount" in e and "threshold" in e for e in rep["errors"])


def test_rules_invalid_policy_blocked():
    """refund_policy 非法值：硬错误（枚举 proportional/full）。"""
    bad_rules = json.loads(json.dumps(GOOD_RULES))
    bad_rules["threshold_promos"][0]["refund_policy"] = "half"
    rep = validate_snapshot(GOOD_SNAPSHOT, bad_rules)
    assert not rep["ok"]


def test_dup_biz_id_warning():
    """业务编号重复：警告（f35 去重依据）。"""
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    snap["activities"][0]["orders"].append(json.loads(json.dumps(snap["activities"][0]["orders"][0])))
    rep = validate_snapshot(snap, GOOD_RULES)
    assert rep["ok"]
    assert rep["stats"]["dup_biz_id"] == 1


# ===== 二、导入器（临时目录隔离） =====

def test_import_writes_files(tmp_path, monkeypatch):
    """导入成功：落盘 activities.json + rules.json 到指定目录。"""
    import app.replay.snapshot_contract as sc
    monkeypatch.setattr(sc, "load_config",
                        lambda root=None: {"data": {"snapshots_dir": str(tmp_path / "snapshots")},
                                           "app": {"db_path": str(tmp_path / "replay.db")}})
    r = import_snapshot(GOOD_SNAPSHOT, GOOD_RULES, name="test-import")
    assert r["ok"] and r["path"]
    snap_dir = Path(r["path"])
    assert (snap_dir / "activities.json").exists()
    assert (snap_dir / "rules.json").exists()
    # 落盘内容可回读且与导入一致
    loaded = json.loads((snap_dir / "activities.json").read_text(encoding="utf-8"))
    assert loaded == GOOD_SNAPSHOT


def test_import_registers_gaps(tmp_path, monkeypatch):
    """字段缺口（补贴缺承担方）：登记修复队列（f33/f50 不臆造）。"""
    import app.replay.snapshot_contract as sc
    monkeypatch.setattr(sc, "load_config",
                        lambda root=None: {"data": {"snapshots_dir": str(tmp_path / "snapshots")},
                                           "app": {"db_path": str(tmp_path / "replay.db")}})
    snap = json.loads(json.dumps(GOOD_SNAPSHOT))
    od = snap["activities"][0]["orders"][0]
    od["subsidy"] = 20.0
    del od["subsidy_payer"]
    r = import_snapshot(snap, GOOD_RULES, name="test-gaps")
    assert r["ok"] and r["gaps_registered"] == 1
    # 修复队列有记录
    conn = sqlite3.connect(str(tmp_path / "replay.db"))
    try:
        rows = conn.execute("SELECT biz_id, reason FROM repair_queue").fetchall()
    finally:
        conn.close()
    assert rows and "subsidy_payer" in rows[0][1]


def test_import_blocked_on_errors(tmp_path, monkeypatch):
    """校验硬错误：不落盘（返回 ok=False + errors）。"""
    import app.replay.snapshot_contract as sc
    monkeypatch.setattr(sc, "load_config",
                        lambda root=None: {"data": {"snapshots_dir": str(tmp_path / "snapshots")},
                                           "app": {"db_path": str(tmp_path / "replay.db")}})
    bad = json.loads(json.dumps(GOOD_SNAPSHOT))
    del bad["activities"][0]["orders"][0]["biz_id"]
    r = import_snapshot(bad, GOOD_RULES, name="test-blocked")
    assert not r["ok"] and r["path"] is None
    assert not (tmp_path / "snapshots" / "test-blocked").exists(), "校验失败不应落盘"


# ===== 三、样例转快照 =====

def test_sample_passes_contract():
    """现有样例（data/sample）符合契约：0 错误（含 2 补贴缺承担方 + 1 重复编号警告）。"""
    s = sample_to_snapshot()
    assert s["ok"], f"样例不符合契约: {s['report']['errors']}"
    assert s["report"]["stats"]["activities"] == 2
    assert s["report"]["stats"]["subsidy_missing_payer"] == 2


def test_sample_missing_files_raises(tmp_path):
    """样例文件缺失：FileNotFoundError（不静默）。"""
    with pytest.raises(FileNotFoundError):
        sample_to_snapshot(str(tmp_path / "nonexistent"))


def test_migrate_sample_to_snapshots(tmp_path, monkeypatch):
    """migrate 链路：样例转快照导入成功（开发环境零配置跑通契约）。"""
    import app.replay.snapshot_contract as sc
    monkeypatch.setattr(sc, "load_config",
                        lambda root=None: {"data": {"snapshots_dir": str(tmp_path / "snapshots"),
                                           "sample_dir": "data/sample"},
                                           "app": {"db_path": str(tmp_path / "replay.db")}})
    r = migrate_sample_to_snapshots(name="from-sample-test")
    assert r["ok"] and r["path"]
    assert (Path(r["path"]) / "activities.json").exists()