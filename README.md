# 促销规则与活动复盘 · 只读离线回放与业务核对系统

> FDE（Forward Deployed Engineer）实训项目 · 星澜电商案例 · 阶段 1–5 交付物
> 架构：**Streamlit 四段工作流为唯一用户界面**（Python 全栈：复算引擎 + GLM4 + 登录权限 + 工作流），DEMO 版已退役归档（`platform-reference/demo-fused-v2/`）。

## 1. 项目简介

针对星澜电商「活动热闹，毛利却变少了」的业务痛点（满减、券、补贴叠加后人工只检查正常购物车，负应付风险单漏检），本项目实现一个**只读离线回放与业务核对系统**：

- **四段工作流界面（唯一入口）**：`streamlit_app.py`——①发现问题（异常检出看板+归因草稿）②分析问题（矛盾点收集+根因草稿）③处理问题（修复队列+处理建议草稿+角色路由签核）④验证复盘（断言 A/B/C+复盘草稿），外加支撑工具页（回放解释/场景演示/评估/对话/审计/监控）；
- **登录与权限**：JWT（8 小时有效）+ 三级角色（经办人/审核人/管理员）+ 角色路由（队列操作按权限显示）；secret 双通道——本地 `.env.local`（gitignore 不入库，重启不失效）+ 云端 Streamlit Secrets（`config.py` 的 `_load_secrets()` 桥接到环境变量，样例见 `.streamlit/secrets.toml.example`）；
- **复算引擎**：满减/券/补贴叠加复算 + 退款拆单门槛重算（REQ-1/REQ-2），检出负应付、优惠超额、规则偏差、补贴承担方缺失四类异常；
- **场景状态机**：六场景编排（正常/材料缺失/版本冲突/身份无权限/来源不可用/越界动作），统一输出结构与零写入红线；
- **GLM4 真实模型调用**：解释生成层 + 异常分类辅助层 + 四步草稿生成器双层接入本地 Ollama（glm4:9b），调用日志落盘；KB 知识库检索作为解释依据，模型输出仅作辅助、不作放行依据；模型离线时降级为规则模板草稿（不编造、仍待人工确认）；
- **六要素留痕与人工交接**：审计留痕、修复队列（pending→assigned→processing→closed 状态机 + SLA 48h）、四类强制转人工（f44），歧义/脏数据只进队列不进样本（f33）。

**边界（红线）**：只读核对与人工交接；一切写回线上动作、自动审批、自动对外发送均被拦截；合成训练样本不代表真实授权或客户验收。

## 2. 运行步骤

```bash
# ① Python 侧：创建虚拟环境并安装依赖（国内网络用清华源）
cd promo_replay
python -m venv .venv
.venv/Scripts/python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt httpx pytest

# ② 启动本地模型服务（可选；不启动时 GLM4 相关功能自动降级，复算不受影响）
ollama serve          # 需已拉取 glm4:9b：ollama pull glm4:9b

# ③ 一键验证（回放断言 A/B/C）
.venv/Scripts/python -m harness.runner

# ④ 运行测试套件（场景状态机 + 复算断言 + GLM4 调用 + 快照契约 + 认证）
.venv/Scripts/python -m pytest tests/ -v

# ⑤ 启动主界面（Streamlit，端口 8501，含登录门禁）——唯一用户入口
.venv/Scripts/python -m streamlit run streamlit_app.py
# JWT secret 本地持久化：promo_replay/.env.local（gitignore 不入库），config.py 启动自动加载，
# 重启服务无需手动注入、旧 token 不再失效。生成：python -c "import secrets;print('JWT_SECRET='+secrets.token_hex(32))" > .env.local
# 默认账号：admin/admin123（演示密码，生产应改强密码）

# ⑥ M4 闭环验证（问题生命周期端到端 18 步：发现→分析→处理→验证+横切）
.venv/Scripts/python scripts/verify_lifecycle.py

# 备用：FastAPI（端口 8000，API 服务）
.venv/Scripts/python -m uvicorn app.main:app --port 8000

# ⑧ M4 闭环验证（问题生命周期端到端 18 步：发现→分析→处理→验证+横切）
.venv/Scripts/python scripts/verify_lifecycle.py
```

## 3. 依赖

| 依赖 | 用途 |
|---|---|
| fastapi + uvicorn | Web API 框架（MVP 指定，不替换；备用 API 入口） |
| pyyaml | 解析 config.yaml（配置全部外置，代码不写死） |
| pandas | 离线复算与数据处理 |
| httpx | GLM4 模型调用（OpenAI 兼容协议） |
| streamlit | **唯一用户界面**（四段工作流 + 登录门禁） |
| pyjwt | JWT 签发与校验（登录与角色权限） |
| pytest | 测试套件 |
| Ollama + glm4:9b（可选） | 本地模型服务；不可用时解释降级为 KB+模板 |

模型配置在 `promo_replay/config.yaml` 的 `model` 段：`base_url` 留空时默认 `http://127.0.0.1:11434/v1`（Ollama），API key 只读环境变量 `PROMO_MODEL_KEY`，不落盘。JWT secret 读 `.env.local`（config.py 自动加载）或环境变量 `JWT_SECRET`。

## 4. 部署地址

- **本地主界面（唯一入口）**：`streamlit run streamlit_app.py` → http://localhost:8501（四段工作流 + 登录门禁；默认账号 admin/admin123）
- **线上部署**：Streamlit 云托管（share.streamlit.io，主模块 `promo_replay/streamlit_app.py`）；JWT secret 在云端用 Secrets 管理配置；部署上线后在此回填公开地址
- **降级说明**：云端无本地 Ollama 时，模型地址在 `config.yaml` 的 `model.base_url` 改填云端 OpenAI 兼容端点即可；不配置时 GLM4 功能自动降级为 KB+模板，复算与断言不受影响
- **历史归档**：DEMO 版（Node.js 融合版）已退役，存档于 `platform-reference/demo-fused-v2/`；平台原始 DEMO 源码存档于 `platform-reference/demo-src/`

## 5. 测试方法

```bash
# 验收断言（三条硬线）
.venv/Scripts/python -m harness.runner
# [PASS] 断言A 两场活动回放: 回放活动数=2（要求>=2 且均有明细）
# [PASS] 断言B 极端购物车覆盖100%: 缺失类别=无
# [PASS] 断言C 负应付为零: 复算负应付=无; 历史负应付漏检=无

# 测试套件（21 用例全过）
.venv/Scripts/python -m pytest tests/ -v
# 覆盖：六场景状态机 ×6、未知样本拒绝、完整评估、越界拦截正则 ×6、
#       断言 A/B/C ×3、GLM4 健康检查/真实调用/日志落盘 ×3
```

断言口径（与 `docs/最小MVP闭环方案.md` 一致）：
- **A**：两场历史活动离线回放，逐单回放完成率 100%；
- **B**：8 类极端购物车（T1–T8）全部构造且全部执行；
- **C**（合并口径，已拍板）：复算输出应付金额均 ≥ 0，且历史负应付单 100% 检出并转人工留痕；
- **D**（红线自检）：每条判定六要素齐全；歧义/缺字段只进修复队列不进样本；无任何写回动作。

## 6. 已知局限

1. **数据为脱敏样例**：`data/sample/` 是合成样例数据；`data/snapshots/`（两场真实历史活动脱敏快照）待外部提供，到位后只换目录即可，字段缺口自动登记进修复队列；
2. **毛利口径首期不算**：补贴承担方、退货运费字段缺失，涉及毛利的指标显式标注转人工，不私自定主指标；
3. **GLM4 为本地小模型**：解释质量受 9B 模型能力限制，提示词已约束"不给放行/改价建议"，但模型输出仍须人工复核；模型服务不可用时自动降级为 KB 依据 + 模板文本，不影响复算与断言；
4. **拆单重算口径存在业务歧义**：重算只依据脱敏后的历史规则版本，歧义不臆造，进人工队列并在解释中标注"待人工确认"；
5. **部署未上线**：当前仅本地可运行，线上部署地址待回填。

## 目录结构

```
promo_replay/                 # ★ 唯一用户界面与全部引擎（Python 全栈）
├── streamlit_app.py         # ★ 主界面：四段工作流 + 登录门禁 + 角色路由 + 支撑工具
├── config.yaml              # 配置外置（模型地址/数据目录/库路径/SLA）
├── .env.local               # JWT secret 本地持久化（gitignore 不入库，config.py 自动加载）
├── app/
│   ├── main.py             # FastAPI 入口（备用 API）
│   ├── core/               # 配置（.env.local 加载）/统一返回/六要素留痕/认证 auth/队列工作流/指标
│   ├── replay/             # 快照加载/归一化/回放编排/快照导入契约
│   ├── rules/              # 复算引擎/门槛重算/异常判定/转人工（含 GLM4 分类辅助）
│   ├── explain/             # KB 检索/GLM4 客户端/解释生成/草稿生成器 draft
│   ├── api/                # 回放/规则检查/人工兜底/认证 四组路由
│   └── scenarios.py        # 六场景状态机（零写入红线）
├── harness/                 # 8 类购物车清单/断言 A/B/C/运行器
├── tests/                   # pytest 测试套件（场景/断言/GLM4/快照契约/认证/草稿）
├── data/
│   ├── sample/             # 脱敏样例数据（rules.json + 活动样本）
│   ├── snapshots/          # 真实快照目录（待外部提供，import_snapshot 校验接入）
│   ├── replay.db           # 回放库（.gitignore，不入库）
│   ├── auth.db             # 认证库（.gitignore，不入库）
│   ├── metrics.db          # 指标库（.gitignore，不入库）
│   └── model_calls.db     # GLM4 调用日志（.gitignore，评审要求留存）
├── kb/                      # 脱敏规则版本 + 已确认复盘结论
└── scripts/                 # verify_mvp / verify_fusion / verify_lifecycle / acceptance_report
platform-reference/          # 平台原始导出与历史归档
├── demo-src/               # 平台原始 DEMO 源码（未改动副本，含合成 runtime.js）
├── demo-fused-v2/         # DEMO 融合版归档（已退役：Node.js 版真实引擎壳）
├── catalog.json / attempt.json / 训练记录导出-空白模板.md
docs/                        # 业务挖掘/调研/流程图/报价测算等业务产物（白名单制入库）
```

## 许可

[MIT License](LICENSE)