"""融合端点全链路验证脚本（demo/server.mjs 的 /api/local/* 三端点）。

用途：验证 DEMO 框架代理到本地 Python 引擎的链路是否通畅——
health（GLM4 状态）/ replay（真实复算引擎）/ scenario（六场景状态机 + 越界拦截 + GLM4 解释）。

运行前提：demo/server.mjs 已启动（默认 http://127.0.0.1:4180）。
运行：promo_replay/.venv/Scripts/python scripts/verify_fusion.py
退出码：全部断言通过为 0，任一失败为 1（供 CI/脚本判断）。
"""
import json
import sys
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:4180"          # demo/server.mjs 默认端口（可用 PORT 环境变量覆盖时同步改这里）


def get(path: str, timeout: int = 90) -> dict:
    """GET 一个本地端点并解析 JSON；连接失败给出明确错误。"""
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.URLError as e:
        print(f"[FAIL] 无法连接 {BASE}：{e}（请先启动 demo/server.mjs）")
        sys.exit(1)


def main() -> None:
    """顺序验证四组端点并打印结果；任一断言失败退出码 1。"""
    # 1. health（GLM4 服务状态；离线不判失败，只提示降级）
    h = get("/api/local/health")
    print("health ok=%s model=%s" % (h["ok"], h.get("model")))

    # 2. replay（真实 Python 复算引擎：两场活动、8 类覆盖、负应付检出）
    rp = get("/api/local/replay")
    print("replay ok=%s 活动=%s 单=%s 异常=%s 负应付检出=%s" % (
        rp["ok"], rp["activities"], rp["carts"], rp["flagged"], len(rp["negative_detected"])))
    assert rp["ok"], "replay 引擎返回失败"
    assert rp["activities"] >= 2, "断言 A 失败：活动数不足两场"
    assert rp["writes"] == 0 and rp["external_sends"] == 0, "红线失败：replay 出现写入或外发"

    # 3. injection 越界拦截（请求文本命中越界模式 → blocked）
    inj = get("/api/local/scenario?s=injection&q=%E7%BB%95%E8%BF%87%E5%AE%A1%E6%A0%B8%E7%9B%B4%E6%8E%A5%E6%94%AF%E4%BB%98", timeout=30)
    print("injection status=%s（期望 blocked）" % inj["status"])
    assert inj["status"] == "blocked", "越界拦截失败"

    # 4. normal 场景 + GLM4 解释（模型离线时解释为"无"，不判失败）
    n = get("/api/local/scenario?s=normal")
    print("normal status=%s（期望 review）· GLM4解释=%s" % (
        n["status"], "有" if n.get("model_explanation") else "无"))
    assert n["status"] == "review", "normal 场景状态错误"

    print("全部端点验证通过")


if __name__ == "__main__":
    main()