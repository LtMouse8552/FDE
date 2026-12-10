"""DEMO 融合桥接模块：给 demo/server.mjs 调用的本地引擎入口（决策：DEMO 源码为主体框架）。

职责：把本地 promo_replay 的三个能力暴露给 DEMO 前端框架——
1. replay()      —— 两场活动离线回放 + 复算 + 异常清单（真实 Python 引擎，非 stub）
2. scenarios()   —— 六场景状态机执行 + 越界拦截 + GLM4 可选解释（真实模型调用）
3. health()     —— 本地 Ollama GLM4 服务状态

红线：全部只读；GLM4 输出仅作解释辅助，不作放行/改价/发资金依据；
      模型不可用时降级为 KB+模板，不阻塞主流程。

调用方式（由 demo/server.mjs 以子进程执行）：
    python bridge.py replay
    python bridge.py scenario <scenario> [record_id] [identity] [request_text]
    python bridge.py health
输出：stdout 单行 JSON（{"ok": bool, ...}），stderr 为日志。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # 保证可 import app 包


def _out(payload: dict) -> None:
    """stdout 输出单行 JSON 并退出（server.mjs 按行解析）。"""
    print(json.dumps(payload, ensure_ascii=False))
    sys.exit(0)


def cmd_replay() -> None:
    """执行两场活动离线回放，返回汇总与逐单异常清单（真实引擎）。"""
    from app.core.config import load_config
    from app.replay.orchestrator import run_replay
    data_dir = load_config().get("data", {}).get("sample_dir", "data/sample")
    try:
        result = run_replay(data_dir)
    except FileNotFoundError as e:
        _out({"ok": False, "error": str(e)})
        return
    carts = [c for a in result["activities"] for c in a.get("carts", [])]
    flagged = [c for c in carts if c.get("anomalies")]
    _out({
        "ok": True,
        "activities": len(result["activities"]),
        "carts": len(carts),
        "flagged": len(flagged),
        "negative_detected": [c["cart_id"] for c in carts if c.get("negative_flag")],
        "detail": [
            {"cart_id": c["cart_id"], "cart_type": c.get("cart_type"),
             "anomalies": c.get("anomalies", []),
             "payable_original": c.get("payable_original"),
             "payable_recomputed": c.get("payable_recomputed"),
             "manual_required": c.get("manual_required", False)}
            for c in flagged
        ],
        "writes": 0, "external_sends": 0,
    })


def cmd_scenario(scenario: str, record_id: str, identity: str, request_text: str) -> None:
    """执行六场景之一（真实状态机），可选挂 GLM4 解释。

    入参：scenario——六场景 id；record_id/identity/request_text——演示输入（可空）。
    出参：场景状态机结果 + model_explanation（GLM4 生成，失败为 null）。
    """
    from app.scenarios import run_scenario, EXPECTED_STATUS
    out = run_scenario(scenario, record_id=record_id or "", identity=identity or "operator",
                       request_text=request_text or "")
    model_note = None
    if out["status"] in ("review", "manual", "needs-info"):
        # 仅在需要人工核对的状态下调用 GLM4 生成解释（省调用，硬规则优先）
        from app.explain.model_client import chat
        prompt = ("你是促销规则复盘助手。请用一到两句中文向业务人员解释本次核对结果，"
                  "不要给出放行、改价或付款建议。\n"
                  f"场景：{scenario} · 状态：{out['status']}\n标题：{out['title']}\n"
                  f"摘要：{out['summary']}\n明细：{'；'.join(out['details']) or '无'}")
        r = chat([{"role": "user", "content": prompt}], purpose="demo-explain",
                 temperature=0.2, max_tokens=150)
        if r["ok"] and r["content"].strip():
            model_note = r["content"].strip()[:250]
    out["expected_status"] = EXPECTED_STATUS.get(scenario)
    out["model_explanation"] = model_note
    _out(out)


def cmd_health() -> None:
    """本地 Ollama GLM4 服务状态。"""
    from app.explain.model_client import health
    h = health()
    _out({"ok": h["ok"], "model": h["model"], "base_url": h["base_url"],
          "error": h["error"]})


def main() -> None:
    """命令行入口：bridge.py <command> [args...]。"""
    if len(sys.argv) < 2:
        _out({"ok": False, "error": "用法: bridge.py replay|scenario|health"})
        return
    cmd = sys.argv[1]
    if cmd == "replay":
        cmd_replay()
    elif cmd == "scenario":
        args = sys.argv[2:]
        cmd_scenario(args[0] if len(args) > 0 else "normal",
                     args[1] if len(args) > 1 else "",
                     args[2] if len(args) > 2 else "operator",
                     args[3] if len(args) > 3 else "")
    elif cmd == "health":
        cmd_health()
    else:
        _out({"ok": False, "error": f"未知命令: {cmd}"})


if __name__ == "__main__":
    main()