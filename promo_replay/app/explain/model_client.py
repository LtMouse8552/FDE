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