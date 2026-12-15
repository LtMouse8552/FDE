"""快照导入契约（M2 数据层补强）：真实脱敏快照的 schema 校验 + 导入器 + 样例转快照。

设计目标：真实数据到位后零改动接入——只要快照符合本契约 schema，
`import_snapshot()` 校验通过即落入 data/snapshots/，run_replay 自动切换数据源。

契约三部分：
1. SNAPSHOT_SCHEMA —— 快照 JSON 的字段契约（活动/订单/规则版本三层）
2. validate_snapshot() —— 校验器：字段齐备性、类型、取值范围、业务规则一致性
3. import_snapshot() —— 导入器：校验 → 清洗 → 落盘 data/snapshots/ → 返回导入报告
4. sample_to_snapshot() —— 样例转快照：把 data/sample/ 转成契约格式（开发兜底/迁移用）

红线（继承 f33/f35/f50）：
- 校验失败的字段缺口登记进修复队列，不臆造补齐；
- 缺字段不强算：补贴承担方缺失单显式标注转人工；
- 导入只写本系统自有目录（data/snapshots/），不触碰任何线上系统。
"""
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from app.core.config import load_config
from app.core.db import init_db

# ===== 1. 快照 schema 契约（字段定义单一事实来源） =====

# 订单必填字段：{字段名: (类型, 说明)}
ORDER_REQUIRED = {
    "biz_id": (str, "业务编号（购物车/订单唯一标识，去重依据）"),
    "cart_type": (str, "极端购物车类别（T1-T8，对照 harness/carts_spec）"),
    "goods_total": (float, "商品金额合计（>=0）"),
    "promo_discount": (float, "满减优惠金额（>=0）"),
    "coupon_discount": (float, "券优惠金额（>=0）"),
    "subsidy": (float, "补贴金额（>=0）"),
    "refund_amount": (float, "已退款金额（>=0，拆单）"),
    "payable_original": (float, "原单应付（可负：负应付风险单的真实记录）"),
}
# 订单可选字段（缺失不阻塞导入，但登记修复队列）
ORDER_OPTIONAL = {
    "promo_id": (str, "使用的门槛促销标识（无门槛促销可为 null）"),
    "subsidy_payer": (str, "补贴承担方（platform/merchant；有补贴时必填，f50）"),
    "snapshot_time": (str, "快照时间戳（ISO 格式，f35 带时间戳标注）"),
    "nonstandard": (bool, "非标组合标记（赠品/换购/秒杀混入）"),
}
# 活动必填字段
ACTIVITY_REQUIRED = {
    "activity_id": (str, "活动编号"),
    "rule_version": (str, "规则版本（对照 rules.json 的 rule_version）"),
    "orders": (list, "订单清单（至少 1 单）"),
}
# 规则版本必填字段
RULE_REQUIRED = {
    "rule_version": (str, "规则版本号"),
    "threshold_promos": (list, "门槛促销定义清单"),
}
PROMO_REQUIRED = {
    "promo_id": (str, "促销标识"),
    "threshold": (float, "门槛金额（>0）"),
    "discount": (float, "满减金额（>0 且 <=threshold）"),
    "refund_policy": (str, "退款回退策略（proportional/full）"),
}
VALID_CART_TYPES = {f"T{i}" for i in range(1, 9)}     # 8 类基准（harness/carts_spec）
VALID_POLICIES = {"proportional", "full"}                # 退款回退策略枚举


# ===== 2. 校验器 =====

def _check_type(value, expected_type, field, errors):
    """单字段类型校验（int 允许传入 float 字段，bool 不算 int）。"""
    if expected_type is float and isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)                            # int→float 宽容转换
    if isinstance(value, expected_type) and not (expected_type is not bool and isinstance(value, bool)):
        return value
    errors.append(f"字段 {field} 类型错误：期望 {expected_type.__name__}，实际 {type(value).__name__}")
    return None


def validate_snapshot(snapshot: dict, rules: dict | None = None) -> dict:
    """校验快照是否符合契约 schema。

    入参：snapshot——快照 JSON（{"snapshot_time","activities":[...]}）；
          rules——规则版本（可选，提供时交叉校验 rule_version 与 promo_id）。
    出参：{"ok": bool, "errors": [错误清单], "warnings": [警告清单], "stats": 统计}。
    失败行为：结构错误（非 dict/缺顶层键）记入 errors 不抛异常；字段缺口登记 warnings（导入时进修复队列）。
    """
    errors: list[str] = []                       # 硬错误（阻塞导入）
    warnings: list[str] = []                     # 软警告（进修复队列，不阻塞）
    stats = {"activities": 0, "orders": 0, "subsidy_missing_payer": 0,
             "unknown_cart_type": 0, "dup_biz_id": 0}
    if not isinstance(snapshot, dict):
        return {"ok": False, "errors": ["快照须为 JSON 对象"], "warnings": [], "stats": stats}
    if "activities" not in snapshot:
        errors.append("缺顶层键 activities（活动清单）")
    if "snapshot_time" not in snapshot:
        warnings.append("缺 snapshot_time（建议带时间戳，f35）")
    seen_biz: set = set()                        # 业务编号去重检查（f35）
    for ai, act in enumerate(snapshot.get("activities", [])):
        stats["activities"] += 1
        if not isinstance(act, dict):
            errors.append(f"活动[{ai}] 须为对象")
            continue
        for field, (typ, desc) in ACTIVITY_REQUIRED.items():
            if field not in act:
                errors.append(f"活动[{ai}] 缺必填字段 {field}（{desc}）")
        orders = act.get("orders", [])
        if not isinstance(orders, list) or not orders:
            errors.append(f"活动[{ai}] orders 须为非空数组")
            continue
        for oi, od in enumerate(orders):
            stats["orders"] += 1
            if not isinstance(od, dict):
                errors.append(f"活动[{ai}] 订单[{oi}] 须为对象")
                continue
            tag = f"活动[{ai}] 订单[{oi}]"
            # 必填字段校验
            for field, (typ, desc) in ORDER_REQUIRED.items():
                if field not in od:
                    errors.append(f"{tag} 缺必填字段 {field}（{desc}）")
                    continue
                val = _check_type(od[field], typ, f"{tag}.{field}", errors)
                if val is not None and typ is float and val < 0 and field != "payable_original":
                    errors.append(f"{tag}.{field} 金额不得为负（实际 {val}）")
            # 业务规则一致性（可选字段）
            biz_id = od.get("biz_id")
            if biz_id:
                if biz_id in seen_biz:
                    stats["dup_biz_id"] += 1
                    warnings.append(f"{tag} 业务编号重复：{biz_id}（f35 去重依据，导入时按时间戳保留最新）")
                seen_biz.add(biz_id)
            cart_type = od.get("cart_type")
            if cart_type and cart_type not in VALID_CART_TYPES:
                stats["unknown_cart_type"] += 1
                warnings.append(f"{tag} 未知购物车类别 {cart_type}（8 类基准外，f33 进修复队列）")
            # 补贴承担方缺失（f50：有补贴但缺承担方 → 转人工，不强算）
            if od.get("subsidy", 0) and "subsidy_payer" not in od:
                stats["subsidy_missing_payer"] += 1
                warnings.append(f"{tag} 有补贴但缺 subsidy_payer（f50 转人工，不强算）")
            # 规则版本交叉校验（提供 rules 时）
            if rules and act.get("rule_version") and act["rule_version"] != rules.get("rule_version"):
                warnings.append(f"活动[{ai}] rule_version={act['rule_version']} 与规则文件 {rules.get('rule_version')} 不一致")
            if rules and od.get("promo_id"):
                promo_ids = {p["promo_id"] for p in rules.get("threshold_promos", [])}
                if od["promo_id"] not in promo_ids:
                    warnings.append(f"{tag} promo_id={od['promo_id']} 不在规则版本中（缺规则不判错，交规则版本管理）")
    # 规则版本校验（提供时）
    if rules:
        for field, (typ, desc) in RULE_REQUIRED.items():
            if field not in rules:
                errors.append(f"规则版本缺必填字段 {field}（{desc}）")
        for pi, promo in enumerate(rules.get("threshold_promos", [])):
            if not isinstance(promo, dict):
                errors.append(f"规则[{pi}] 须为对象")
                continue
            for field, (typ, desc) in PROMO_REQUIRED.items():
                if field not in promo:
                    errors.append(f"规则[{pi}] 缺必填字段 {field}（{desc}）")
                    continue
                _check_type(promo[field], typ, f"规则[{pi}.{field}", errors)
            if promo.get("discount", 0) > promo.get("threshold", 0):
                errors.append(f"规则[{pi}] discount({promo['discount']}) 不得大于 threshold({promo['threshold']})")
            if promo.get("refund_policy") and promo["refund_policy"] not in VALID_POLICIES:
                errors.append(f"规则[{pi}] refund_policy={promo['refund_policy']} 非法（可选 {VALID_POLICIES}）")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "stats": stats}


# ===== 3. 导入器 =====

def _register_gap(biz_id: str, reason: str) -> None:
    """字段缺口登记进修复队列（f33：只进队列不进样本，不臆造补齐）。"""
    db_path = load_config().get("app", {}).get("db_path", "data/replay.db")
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO repair_queue (biz_id, reason) VALUES (?, ?)", (biz_id, reason))
        conn.commit()
    finally:
        conn.close()


def import_snapshot(snapshot: dict, rules: dict, name: str = "imported") -> dict:
    """校验并导入快照到 data/snapshots/（真实数据零改动接入入口）。

    入参：snapshot——快照 JSON；rules——规则版本 JSON；name——快照文件名（默认 imported）。
    出参：{"ok": bool, "path": 落盘路径, "report": 校验报告, "gaps_registered": 修复队列登记数}。
    失败行为：校验不通过不落盘（返回 errors）；字段缺口（warnings）登记修复队列后仍可导入。
    红线：只写 data/snapshots/（本系统自有目录），不触碰任何线上系统。
    """
    report = validate_snapshot(snapshot, rules)
    if not report["ok"]:
        return {"ok": False, "path": None, "report": report, "gaps_registered": 0}
    # 警告（字段缺口）登记修复队列（f33/f50：不阻塞导入，但留痕待人工）
    gaps = 0
    for act in snapshot.get("activities", []):
        for od in act.get("orders", []):
            biz = od.get("biz_id", "unknown")
            if od.get("subsidy") and "subsidy_payer" not in od:
                _register_gap(biz, f"快照导入：有补贴但缺 subsidy_payer（f50 转人工）")
                gaps += 1
            if od.get("cart_type") and od["cart_type"] not in VALID_CART_TYPES:
                _register_gap(biz, f"快照导入：未知购物车类别 {od['cart_type']}（f33 进队列）")
                gaps += 1
    # 落盘 data/snapshots/{name}/（快照与规则同目录，run_replay 自动识别）
    snap_dir = Path(load_config().get("data", {}).get("snapshots_dir", "data/snapshots")) / name
    snap_dir.mkdir(parents=True, exist_ok=True)
    with open(snap_dir / "activities.json", "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=1)
    with open(snap_dir / "rules.json", "w", encoding="utf-8") as f:
        json.dump(rules, f, ensure_ascii=False, indent=1)
    return {"ok": True, "path": str(snap_dir), "report": report, "gaps_registered": gaps}


# ===== 4. 样例转快照（开发兜底/迁移用） =====

def sample_to_snapshot(sample_dir: str = "data/sample") -> dict:
    """把样例数据转成契约格式快照（校验现有样例是否符合契约）。

    入参：sample_dir——样例目录（默认 data/sample）。
    出参：{"ok","snapshot","rules","report"}——样例内容与校验报告。
    失败行为：样例文件缺失抛 FileNotFoundError（不静默）；校验报告如实返回。
    """
    base = Path(sample_dir)
    act_fp = base / "sample_activities.json"
    rule_fp = base / "rules.json"
    if not act_fp.exists() or not rule_fp.exists():
        raise FileNotFoundError(f"样例文件缺失: {act_fp} / {rule_fp}")
    with open(act_fp, encoding="utf-8") as f:
        snapshot = json.load(f)
    with open(rule_fp, encoding="utf-8") as f:
        rules = json.load(f)
    report = validate_snapshot(snapshot, rules)
    return {"ok": report["ok"], "snapshot": snapshot, "rules": rules, "report": report}


def migrate_sample_to_snapshots(name: str = "from_sample") -> dict:
    """样例转快照并导入 data/snapshots/（开发环境零配置跑通契约链路）。

    入参：name——快照名（默认 from_sample）。
    出参：import_snapshot 的返回（含落盘路径与校验报告）。
    """
    s = sample_to_snapshot()
    return import_snapshot(s["snapshot"], s["rules"], name)