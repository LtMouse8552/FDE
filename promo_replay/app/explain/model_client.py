"""GLM4 模型客户端：OpenAI 兼容协议调用本地 Ollama（评审要求：真实模型调用 + 留存日志）。

红线：
- 模型地址与 key 全部外置（config.yaml + 环境变量），代码不写死；
- 每次调用写一条调用日志（时间/模型/耗时/token/状态/用途），日志不可静默丢失；
- 模型输出仅作解释与分类辅助，绝不作为放行/改价/发资金的依据（与 KB 同一红线）。
"""
import json                                      # 序列化请求与日志
import os                                        # 读环境变量中的 key
import time                                      # 调用耗时统计
import sqlite3                                   # 写调用日志
from pathlib import Path                          # 定位项目根与日志库
import httpx                                     # HTTP 客户端（OpenAI 兼容）

from app.core.config import load_config          # 读 model 配置

_DEFAULT_BASE = "http://127.0.0.1:11434/v1"      # Ollama OpenAI 兼容端点（缺省值，可被配置覆盖）
_DEFAULT_MODEL = "glm4:9b"                        # 本地已装模型（决策：两层都接 GLM4）


def _model_cfg() -> dict:
    """读取 model 配置段并补齐缺省值。

    出参：{"base_url", "model", "api_key"}；api_key 只读环境变量不落盘。
    失败行为：配置缺失时用缺省值（本地 Ollama 无需 key）。
    """
    cfg = load_config().get("model", {}) or {}    # model 配置段
    base = (cfg.get("base_url") or "").strip()     # 配置地址
    key_env = cfg.get("api_key_env", "PROMO_MODEL_KEY")  # key 的环境变量名
    return {
        "base_url": base or _DEFAULT_BASE,          # 留空回退本地 Ollama
        "model": cfg.get("model") or _DEFAULT_MODEL,  # 模型名
        "api_key": os.environ.get(key_env, "ollama"),  # Ollama 任意值即可，缺省占位
    }


def _log_dir() -> Path:
    """日志与库文件所在目录（项目根 data/）。"""
    return Path(__file__).resolve().parents[2] / "data"


def log_call(purpose: str, model: str, latency_ms: int, ok_flag: bool,
             prompt_tokens: int = 0, completion_tokens: int = 0,
             error: str = "") -> None:
    """写一条模型调用日志到 data/model_calls.db（评审要求留存调用日志）。

    入参：purpose——用途（explain/classify）；model——模型名；latency_ms——耗时毫秒；
          ok_flag——是否成功；tokens——输入输出 token 数；error——失败原因。
    出参：无。
    失败行为：写库失败异常上抛——日志不可静默丢失（与审计留痕同一纪律）。
    """
    db = _log_dir() / "model_calls.db"            # 独立日志库，不混入回放库
    db.parent.mkdir(parents=True, exist_ok=True)  # 确保目录存在
    conn = sqlite3.connect(str(db))                # 连接日志库
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS model_calls ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "created_at TEXT DEFAULT (datetime('now','localtime')), "
            "purpose TEXT, model TEXT, latency_ms INTEGER, ok INTEGER, "
            "prompt_tokens INTEGER, completion_tokens INTEGER, error TEXT)")
        conn.execute(
            "INSERT INTO model_calls (purpose, model, latency_ms, ok, prompt_tokens, completion_tokens, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (purpose, model, latency_ms, 1 if ok_flag else 0,
             prompt_tokens, completion_tokens, error))
        conn.commit()
    finally:
        conn.close()


def chat(messages: list[dict], purpose: str = "explain",
         temperature: float = 0.2, max_tokens: int = 512,
         timeout: float = 120.0) -> dict:
    """发起一次 OpenAI 兼容 chat 调用并记录日志。

    入参：messages——对话消息列表；purpose——用途标签；temperature/max_tokens——生成参数；timeout——秒。
    出参：{"ok", "content", "model", "latency_ms", "error"}。
    失败行为：网络/模型异常不抛出，返回 ok=False 与错误信息，由调用方降级为"无模型输出"。
    """
    cfg = _model_cfg()                           # 读配置
    url = cfg["base_url"].rstrip("/") + "/chat/completions"  # OpenAI 兼容端点
    payload = {"model": cfg["model"], "messages": messages,
               "temperature": temperature, "max_tokens": max_tokens, "stream": False}
    headers = {"Authorization": f"Bearer {cfg['api_key']}"}  # Bearer 鉴权（Ollama 占位即可）
    t0 = time.time()                             # 计时起点
    try:
        r = httpx.post(url, json=payload, headers=headers, timeout=timeout)  # 同步调用
        r.raise_for_status()                     # 非 2xx 抛异常进入失败分支
        data = r.json()                         # 解析响应
        content = data["choices"][0]["message"]["content"]  # 模型输出文本
        usage = data.get("usage", {})            # token 用量（Ollama 提供）
        latency = int((time.time() - t0) * 1000)  # 耗时毫秒
        log_call(purpose, cfg["model"], latency, True,
                 usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))  # 成功日志
        return {"ok": True, "content": content, "model": cfg["model"],
                "latency_ms": latency, "error": None}
    except Exception as e:                       # 任何失败都降级，不中断主流程
        latency = int((time.time() - t0) * 1000)
        log_call(purpose, cfg["model"], latency, False, error=str(e)[:200])  # 失败也留日志
        return {"ok": False, "content": None, "model": cfg["model"],
                "latency_ms": latency, "error": str(e)[:200]}


def health() -> dict:
    """探测模型服务是否可用（供界面与自测使用）。

    出参：{"ok", "model", "base_url", "error"}。
    失败行为：不可用时 ok=False，不抛异常。
    """
    cfg = _model_cfg()                           # 读配置
    try:
        r = httpx.get(cfg["base_url"].rstrip("/") + "/models",
                     headers={"Authorization": f"Bearer {cfg['api_key']}"}, timeout=10)
        r.raise_for_status()                     # 可用
        return {"ok": True, "model": cfg["model"],
                "base_url": cfg["base_url"], "error": None}
    except Exception as e:                       # 不可用降级
        return {"ok": False, "model": cfg["model"],
                "base_url": cfg["base_url"], "error": str(e)[:200]}


# 场景解释统一提示词（bridge.py 与 narrator.py 共用，收敛于此避免重复）
_SCENARIO_EXPLAIN_PROMPT = (
    "你是促销规则复盘助手。请用一到两句中文向业务人员解释本次核对结果，"
    "不要给出放行、改价或付款建议。\n"
    "场景：{scenario} · 状态：{status}\n标题：{title}\n摘要：{summary}\n明细：{details}"
)


def explain_scenario(scenario: str, status: str, title: str, summary: str,
                     details: list[str] | None = None) -> str | None:
    """为场景状态机结果生成 GLM4 自然语言解释（统一出口）。

    入参：scenario——场景 id；status——状态机状态；title/summary——结果标题与摘要；details——明细列表。
    出参：模型生成的解释文本（截断 250 字）；模型不可用或返回空时返回 None（降级）。
    失败行为：调用失败由 chat 内部留日志并返回 ok=False，此处降级为 None；
            绝不把模型输出当放行依据（红线：仅解释辅助）。
    """
    prompt = _SCENARIO_EXPLAIN_PROMPT.format(
        scenario=scenario, status=status, title=title, summary=summary,
        details="；".join(details) if details else "无")
    r = chat([{"role": "user", "content": prompt}], purpose="demo-explain",
             temperature=0.2, max_tokens=150)     # 低温度保证解释稳定
    if r["ok"] and r["content"].strip():          # 成功且有内容
        return r["content"].strip()[:250]         # 截断防止过长
    return None                                   # 降级：无模型输出


# 业务系统提示词：让对话基于真实业务上下文回答，而不是泛泛演示
_BUSINESS_SYSTEM_PROMPT = (
    "你是星澜电商「促销规则与活动复盘」业务核对助手，服务于只读离线回放系统。"
    "你的职责：\n"
    "1. 解释复算结果：满减/券/补贴叠加后的应付金额、退款拆单门槛重算、负应付与优惠超额检出原因；\n"
    "2. 说明异常处理流程：哪类异常强制转人工、六要素留痕是什么、修复队列怎么用；\n"
    "3. 回答业务口径问题：指标基线怎么算、断言 A/B/C 是什么、只读边界指什么。\n"
    "红线约束：\n"
    "- 你是只读核对助手，绝不给出放行、改价、支付、自动审批建议，也不执行任何写回动作；\n"
    "- 涉及具体金额判定、规则口径变更、授权审批时，明确告知需人工确认，不代替签核；\n"
    "- 不编造数据：没有依据的信息如实说'需要查系统记录或问业务负责人'。\n"
    "回答风格：简洁、用业务人员听得懂的话、必要时分点。"
)


def chat_with_context(history: list[dict], user_input: str,
                     max_turns: int = 10, timeout: float = 120.0,
                     kb_context: str = "") -> dict:
    """多轮真实对话（智能体对话页签的核心，替代演示话术）。

    入参：history——既往对话 [{"role":"user"|"assistant","content":...}]；
          user_input——本轮用户输入；max_turns——上下文窗口上限（防 token 爆炸）；timeout——秒；
          kb_context——KB 检索到的业务资料片段（注入系统提示词，让回答基于真实规则而非模型幻觉）。
    出参：{"ok","content","model","latency_ms","error"}；模型离线时 ok=False 由调用方提示。
    失败行为：网络/模型异常不抛出，返回 ok=False；对话内容不落业务库（仅调用日志留痕）。
    红线：系统提示词内置只读约束；越界请求（自动审批/支付等）由调用方先经拦截再进对话。
    """
    # 截取最近 max_turns 轮（每轮 user+assistant 两条），控制上下文长度
    recent = history[-(max_turns * 2):] if len(history) > max_turns * 2 else history
    system_prompt = _BUSINESS_SYSTEM_PROMPT          # 业务系统提示词
    if kb_context.strip():                          # 有 KB 检索依据时注入（RAG：回答基于真实资料）
        system_prompt += ("\n\n【知识库资料】以下是本系统知识库检索到的真实资料，"
                          "回答必须严格基于这些资料中的口径与数字，禁止用你自带的通用知识补充或改写：\n"
                          + kb_context[:2000] +
                          "\n\n【资料不足时的纪律】如果资料没有提到所问内容，直接回答"
                          "'知识库未收录该口径，建议查系统记录或问业务负责人'，不要猜测、"
                          "不要用通用电商知识填空、不要编造数字或规则。")
    messages = [{"role": "system", "content": system_prompt}]
    messages += [{"role": m["role"], "content": m["content"]} for m in recent
                 if m.get("role") in ("user", "assistant") and m.get("content")]  # 只取合法轮次
    messages.append({"role": "user", "content": user_input})  # 本轮输入
    return chat(messages, purpose="conversation", temperature=0.3,
             max_tokens=400, timeout=timeout)    # 对话略高温度但仍有约束