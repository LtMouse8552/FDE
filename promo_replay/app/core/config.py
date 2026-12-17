"""配置加载模块：统一从 config.yaml 读取配置，任何环境信息禁止写死在代码里。"""
import os
from pathlib import Path  # 路径处理，跨平台定位项目根目录
import yaml               # 解析 config.yaml（MVP 指定配置载体）

_CONFIG: dict | None = None  # 模块级缓存，进程内只读一次盘
_ENV_LOADED = False          # .env.local 只加载一次（幂等标志）


def _load_env_local() -> None:
    """加载 .env.local 到环境变量（JWT_SECRET 等密钥的本地持久化方案）。

    设计：本地开发用 .env.local 存密钥（gitignore 不入库），重启服务自动加载——
    避免每次启动手动 export JWT_SECRET（临时 secret 导致重启后旧 token 全失效）。
    红线：仅 KEY=VALUE 行格式；已存在的环境变量不覆盖（外部注入优先）；文件缺失静默跳过。
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    env_path = Path(__file__).resolve().parents[2] / ".env.local"   # 项目根/promo_replay/.env.local
    if not env_path.exists():
        return                              # 无本地密钥文件：依赖外部环境变量（生产部署路径）
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue                    # 跳过注释/空行/非法行
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip("'\"")
            if key and key not in os.environ:   # 外部注入优先，不覆盖
                os.environ[key] = value


def _load_secrets() -> None:
    """从 Streamlit Secrets 加载密钥到环境变量（方案 A：云端部署密钥方案）。

    设计：Streamlit Cloud 的 Secrets（.streamlit/secrets.toml 或云端控制台配置）
    注入为 st.secrets，但本模块读的是环境变量——此处做桥接：st.secrets 的键值
    写入 os.environ（仅当环境变量不存在时，外部注入优先）。
    红线：st 导入失败（非 Streamlit 环境，如 pytest/CLI）静默跳过，不影响本地路径。
    """
    try:
        import streamlit as st               # 延迟导入：非 Streamlit 环境无此模块
        if not hasattr(st, "secrets"):
            return                          # 旧版 Streamlit 无 secrets 属性
        for key in st.secrets:               # 遍历 Secrets 键（toml 顶层键）
            if key not in os.environ:        # 外部注入/.env.local 优先，不覆盖
                os.environ[key] = str(st.secrets[key])
    except Exception:                       # 导入失败/读取异常：静默跳过（本地路径不受影响）
        pass


def _anchor_paths(cfg: dict, base: Path) -> dict:
    """把配置里的相对路径锚定到项目根（base），修云端工作目录不一致问题。

    根因：config.yaml 的 db_path/sample_dir/snapshots_dir 是相对路径（data/...），
    本地工作目录恰好在 promo_replay/ 能解析；云端 Streamlit 工作目录是仓库根
    （/mount/src/fde/），相对路径解析到错误位置 → FileNotFoundError。
    方案：在 load_config 源头统一锚定——所有消费点（15+ 处）自动修复，无需逐处改；
    绝对路径原样保留（外部指定时不受影响）；仅改副本不动 yaml 源文件。
    """
    anchored = {"app": dict(cfg.get("app", {})), "data": dict(cfg.get("data", {}))}
    for section in ("app", "data"):
        for key, val in list(anchored[section].items()):
            if isinstance(val, str) and val and not Path(val).is_absolute():
                anchored[section][key] = str(base / val)   # 相对路径 → 锚定到项目根
    cfg = dict(cfg)
    cfg.update(anchored)
    return cfg


def load_config(root: str | None = None) -> dict:
    """加载并缓存 config.yaml。

    入参：root——项目根目录（调试用），缺省按本文件位置自动定位。
    出参：配置字典（相对路径已锚定到项目根，云端/本地工作目录无关）。
    失败行为：配置文件缺失时抛 FileNotFoundError，立即失败不静默。
    """
    global _CONFIG                                   # 声明使用模块级缓存
    _load_env_local()                               # 先加载本地密钥（.env.local，JWT_SECRET 等）
    _load_secrets()                                 # 再桥接 Streamlit Secrets（方案 A：云端密钥回退）
    if _CONFIG is not None:                          # 已加载则直接命中缓存
        return _CONFIG
    base = Path(root) if root else Path(__file__).resolve().parents[2]  # 项目根 = core/ 上两级
    cfg_path = base / "config.yaml"                  # 配置固定放项目根目录
    if not cfg_path.exists():                        # 缺配置属系统边界校验，属致命错误
        raise FileNotFoundError(f"缺少配置文件: {cfg_path}")  # 立即失败，不降级
    with open(cfg_path, "r", encoding="utf-8") as f:  # 显式 UTF-8，规避 Windows 默认编码
        _CONFIG = _anchor_paths(yaml.safe_load(f) or {}, base)  # 解析 + 相对路径锚定（修云端路径）
    return _CONFIG                                   # 返回解析结果
