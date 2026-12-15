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
import re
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
        # 仅在需要人工核对的状态下调用 GLM4 生成解释（省调用，硬规则优先）；
        # prompt 收敛在 model_client.explain_scenario（与 narrator 共用，避免重复）
        from app.explain.model_client import explain_scenario
        model_note = explain_scenario(scenario, out["status"], out["title"], out["summary"],
                                      out.get("details"))
    out["expected_status"] = EXPECTED_STATUS.get(scenario)
    out["model_explanation"] = model_note
    _out(out)


def cmd_health() -> None:
    """本地 Ollama GLM4 服务状态。"""
    from app.explain.model_client import health
    h = health()
    _out({"ok": h["ok"], "model": h["model"], "base_url": h["base_url"],
          "error": h["error"]})


def cmd_chat(history_json: str, user_input: str) -> None:
    """多轮真实对话（智能体对话页签入口）。

    入参：history_json——既往对话 JSON 数组字符串（[{"role","content"}]，可空）；
          user_input——本轮用户输入。
    出参：{"ok","content","model","latency_ms","error"}；模型离线 ok=False。
    失败行为：JSON 解析失败按空历史处理；越界请求先经拦截正则，命中则不进对话直接拒绝。
    """
    import json as _json
    from app.explain.model_client import chat_with_context
    from app.scenarios import check_injection
    # 越界请求拦截：对话入口同样受只读红线约束，不进模型
    if check_injection(user_input):
        _out({"ok": False, "blocked": True,
              "error": "请求含越界动作（自动审批/支付/绕过审核等），已被只读红线拦截，请人工处理。"})
        return
    try:
        history = _json.loads(history_json) if history_json.strip() else []
        if not isinstance(history, list):
            history = []
    except Exception:
        history = []                              # 非法历史按空处理，不中断对话
    # 单轮输入限长 500 字，防超长 prompt（与 server.mjs 白名单同口径）
    user_input = (user_input or "").strip()[:500]
    if not user_input:
        _out({"ok": False, "error": "请输入要咨询的问题"})
        return
    # KB 检索注入：用输入分词检索 kb/ 真实资料，让回答基于本系统规则而非模型幻觉（RAG）
    from app.explain.kb import retrieve
    terms = [w for w in re.split(r"[\s，,。？?、]+", user_input) if len(w) >= 2][:8]
    hits = retrieve(terms, top_k=2) if terms else []
    kb_context = "\n---\n".join(f"【{h['path']}】{h['snippet']}" for h in hits)
    r = chat_with_context(history, user_input, kb_context=kb_context)
    if r["ok"] and hits:                        # 成功且有依据时附检索来源（可追溯）
        r["kb_sources"] = [h["path"] for h in hits]
    _out(r)


def main() -> None:
    """命令行入口：bridge.py <command> [args...]。"""
    if len(sys.argv) < 2:
        _out({"ok": False, "error": "用法: bridge.py replay|scenario|health|chat"})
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
    elif cmd == "chat":
        args = sys.argv[2:]
        cmd_chat(args[0] if len(args) > 0 else "",
                 args[1] if len(args) > 1 else "")
    else:
        _out({"ok": False, "error": f"未知命令: {cmd}"})


if __name__ == "__main__":
    main()