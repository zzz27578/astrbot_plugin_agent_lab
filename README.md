# AstrBot Plugin: Agent Lab (`v1.2.1`)

**Agent Lab** 是面向 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（`>= 4.30.0`）打造的**隐藏式隔离长任务工具箱**插件。它将日常闲聊与复杂多步工程任务彻底解耦：日常对话几乎零上下文负担，一旦触发复杂长任务，即在独立隔离会话与项目空间内完成自主探索、计划审批、安全执行、进度播报与成果验收交付。

---

## 一、核心功能与解决的问题

在直接通过聊天机器人执行长周期、多步骤任务（如代码重构、日志排查、批量文件处理、项目调研）时，传统 Agent 插件普遍面临五大痛点，Agent Lab `v1.2.1` 针对性地给出了工程级解决方案：

| 常见痛点 | Agent Lab `v1.2.1` 的解法 |
|---|---|
| **日常聊天上下文注水与人设稀释** | 采用**隐藏式工具箱（渐进式披露）**：空闲态仅暴露 1 个极简立项工具 + 约 50 字提示，绝不向 AstrBot 全局 `SkillManager` 注入技能；有活跃任务时动态浮现控制工具，任务结束即刻收回。后台默认开启 `core_tools_only` 削减无关工具 Schema，同时保留来源 Bot 完整原人设（锁定在静态缓存前缀中）确保一致干活。 |
| **长任务上下文暴涨与 Prompt Cache 击穿** | **静态前缀锁死 + 单快照增量唤醒 + 先归档后压缩**：`system_prompt` 仅保留静态人设与精简核心协议；可变项目摘要与状态通过单快照 `last_wake_snapshot.json`（`full` / `delta` / `minimal` 三态）放入用户消息并自动省略零值/冗余字段；小输出（`< 1024 B`）免落盘，超大输出入站一次性截断（默认 12 KiB 并附磁盘指针），大文件读取自动降级为前 150 行分段引导；结合 `min_handoff_ratio` 保护 KV Cache，达到水位（默认 55%）时先完整归档再压缩。 |
| **立项盲猜计划、反复打断与繁琐审批** | **工作区优先 + 三档审批策略（`lightweight` / `standard` / `strict`）**：优先尊重项目 `workspace_dir` 与 `execution_cwd`，消除重复范围审批；支持传统“先只读规划 → 批准同会话续跑”，也支持 `lightweight` 轻量策略（同轮自动批准并原地刷新护栏、工具集命名零抖动）与 `tool_batch` 单次批量审批，减少无谓往返与“手工备份”冗余步骤。 |
| **越权操作、死循环卡死与密钥泄露** | **多层运行时护栏 + 零暴露加密保险箱**：权限守卫覆盖路径边界、高危命令、Python AST 检查、`/dev/null` 与安全只读命令白名单以及方案硬禁用工具；审批单精确绑定标准化参数实现“批准一次执行一次”；`ProgressGuard` 识别连续报错与无效重复读取；超时调用标记 `unknown` 禁止盲目重放；不可逆终态围栏兜底；密钥经 Fernet 加密并在子进程执行时直接注入环境变量，全程不进入模型上下文且自动多编码脱敏。 |
| **配置散乱、统计失真与工具难管理** | **单一归属架构 + 精确计量 + 经典工程风 WebUI**：在「方案管理」集中勾选插件与单工具开关、审批策略、上下文精简开关与预算上限；精确统计输入/输出/缓存命中 Token（`cached_tokens`）与去重工具调用分类（成功/失败/拦截/控制），并支持系统提示词预览及任务/项目安全删除。 |

---

## 二、核心优势与设计亮点

- **日常零污染**：相比常规常驻十几项工具的插件，闲聊态静态 Token 税降低 **85% 以上**；升级自旧版 `v0.4.x` 时自动停用遗留的全局 `agent-mode` 技能。
- **单一事实源与 O(1) 存储**：任务核心状态保存为轻量 `meta.json`（`< 5 KB`），工具调用日志、消息时间线与 Token 用量按行追加至 `events.jsonl`，彻底告别每次工具调用反复重写整份大 JSON 与 Markdown 的磁盘 I/O 风暴。
- **人设原味延续**：后台隔离任务自动解析来源 Bot 的配置人设（`persona_manager`），不拷贝日常聊天历史，进展播报、提问与交付自然保持原 Bot 语气。
- **双入口统一 WebUI**：原生兼容 AstrBot 管理后台插件面板（`pages/agent-lab/`）与可选独立 Quart 端口（Token 鉴权），全接口严格使用 `GET` / `POST`；支持 10 秒静默轮询且严格保护未保存表单与输入焦点。
- **私人保险箱（凭证 + 个人资料）**：本地 Fernet 加密托管两类私密条目——`密钥与令牌`（如 `GITHUB_TOKEN`、SSH 口令，仅子进程环境注入不过手并阻断 `echo $VAR`/`env`/`os.environ` 渗漏）与 `个人私密资料`（如常用 Git 署名邮箱、备忘信息，绝不误注入环境变量）。

---

## 三、架构概览

```text
astrbot_plugin_agent_lab/
├── main.py                      # 薄壳插件入口：2 个日常工具（动态 1→2）、5 个内部控制工具、/al 命令与快捷拦截
├── agent_lab/
│   ├── models.py                # 核心数据模型（Profile 方案 / Project 项目 / TaskMeta / CredentialMeta）
│   ├── store.py                 # 单一事实源存储（meta.json + events.jsonl + 终态围栏 + Fernet 保险箱 + 多编码脱敏）
│   ├── permissions.py           # 权限与安全守卫（路径边界 / Shell 与 Python AST / 密钥防渗漏 / 审批单签名绑定）
│   ├── context_engine.py        # 缓存友好上下文引擎（静态前缀 / 单快照增量唤醒 / 入站截断 / 归档压缩）
│   ├── guards.py                # 死循环守卫（ProgressGuard）、轻量交付核验（DeliveryVerifier）与人设/技能解析
│   ├── engine.py                # 两阶段任务状态机、三档审批策略（lightweight/standard/strict）与终态围栏调度
│   ├── bridge.py                # AstrBot ToolLoopAgentRunner / MeteredProvider（含缓存Token计量）与独立会话桥接层
│   └── webui_api.py             # 统一 GET/POST WebUI API 控制器、提示词预览与独立 Quart 服务
├── pages/agent-lab/             # 极简统一经典风 WebUI（AstrBot 原生面板 + 独立端口共用）
├── scripts/preview_webui.py     # 零 AstrBot 依赖的本地交互式仿真预览服务
└── tests/                       # 8 大对抗与回归测试套件（68 项测试）
```

---

## 四、环境要求与安装

### 环境要求
- **AstrBot**：`>= 4.30.0, < 5.0.0`
- **Python**：`>= 3.12`
- **依赖包**（见 [`requirements.txt`](requirements.txt)）：`cryptography>=41.0.0`、`quart>=0.19.0`

### 安装方式
1. 在 AstrBot 插件市场搜索并安装 `astrbot_plugin_agent_lab`，或将本仓库克隆至 AstrBot 的 `data/plugins/astrbot_plugin_agent_lab` 目录。
2. 安装依赖并重启 AstrBot：
   ```bash
   pip install -r requirements.txt
   ```
3. 在 AstrBot 插件配置中确认权限开关（默认 `private_only=true`、`admin_only=true`）。

---

## 五、快速上手

### 1. 日常私聊自然触发
直接向你的 Bot 提出多步复杂任务（例如：*“帮我排查这个仓库的超时问题，修复后补齐单元测试并汇报结果”*）：
1. Bot 自动调用唯一的立项工具 `agent_lab_start_task`，在独立会话启动后台任务。
2. 后台首先以**只读权限**探索工作区并提交具体执行计划，私信发送给你审批。
3. 你直接回复 **`批准`**（或使用 `/al approve` / WebUI 按钮），后台在同一会话解锁写权限继续执行并阶段汇报。
4. 如遇高危或越界操作，任务自动暂停并发起审批单（支持单次 `tool_batch` 批量审批）；任务完成后核验未决项与步骤状态并交付归档。

### 2. 常用指令与自然语言快捷词
- **斜杠命令**（`/al` 或 `/agentlab`）：
  - `/al start <目标>` — 新建并启动隔离后台任务
  - `/al status` — 查看当前活跃任务进度与 Token 用量
  - `/al approve` / `/al reject [理由]` — 批准或拒绝待处理计划/高危操作
  - `/al answer <内容>` — 回答任务提问
  - `/al steer <补充要求>` — 运行中途追加新指引
  - `/al pause` / `/al resume` — 暂停或恢复任务
  - `/al deliver [备注]` — 按现状立即交付归档
  - `/al stop [理由]` — 立即强制停止任务
  - `/al projects` / `/al profiles` — 查看项目或方案列表
- **私聊快捷词**（存在活跃任务时自动优先拦截，忽略疑问句与引用句）：`批准`、`拒绝`、`暂停任务`、`继续任务`、`任务状态`、`按现状交付`、`停止任务`。

---

## 六、WebUI 控制台

WebUI 采用统一克制的工程控制台风格，包含三大核心分区：

1. **项目与任务**：按项目隔离任务与 `SUMMARY.md` 交接摘要；展示项目与单任务累计 Token 及缓存命中率；支持查看计划清单、审批参数 JSON、回答提问、核对 `unknown` 中断调用、脱敏只读预览任务文件、中途引导、调整单任务预算以及安全删除任务/项目与双步存储清理。
2. **方案管理**：以长条卡片概览所有预设方案，点击进入详情页可按插件市场卡片样式勾选整组插件或展开单独控制具体工具与风险等级，并集中配置权限模式、`approval_policy` 审批策略、`core_tools_only` / `include_host_skills` 上下文隔离开关、连续性阈值、默认预算上限、实时系统提示词预览与授权密钥。
3. **系统设置**：
   - **机器人与通知**：切换默认 Bot 身份、配置进展私信节流间隔。
   - **私人保险箱**：统一管理 Fernet 加密的 `密钥与令牌` 与 `个人私密资料`。
   - **连接与存储**：配置独立端口访问令牌，查看各项目磁盘占用并执行安全清理。

### 访问方式
- **AstrBot 原生面板**：在 AstrBot Dashboard 的插件页面直接打开即可使用（复用后台登录态）。
- **独立 Quart 端口**：在插件配置中设置 `standalone_webui_token`（非空才会启动，保障安全），随后访问 `http://<host>:<port>/`。
- **本地无 AstrBot 仿真预览**（用于界面调试与体验）：
  ```bash
  python scripts/preview_webui.py --port 8799 --reset
  ```
  浏览器打开 `http://127.0.0.1:8799`。

---

## 七、主要配置项（`_conf_schema.json`）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `private_only` | `true` | 仅允许私聊使用任务模式与管理工具 |
| `admin_only` | `true` | 仅允许 AstrBot 管理员使用 |
| `inject_daily_hint` | `true` | 在管理员私聊提示词末尾追加一行极简入口提示（约 50 字） |
| `cleanup_legacy_global_skill` | `true` | 启动时自动停用旧版 `v0.4.x` 遗留的全局 `agent-mode` 技能 |
| `standalone_webui_enabled` | `true` | 是否启用独立 Quart WebUI 端口 |
| `standalone_webui_host` / `port` | `127.0.0.1` / `8788` | 独立 WebUI 监听地址与端口 |
| `standalone_webui_token` | `""` | 独立端口访问令牌（留空时不启动独立端口，原生面板不受影响） |
| `max_concurrent_tasks` | `3` | 全局后台任务并发上限 |
| `tool_call_timeout_seconds` | `180` | 单次宿主工具调用超时秒数 |

---

## 八、测试与质量保障

项目内置 **8 组、68 项测试**，覆盖日常隔离、权限安全与密钥防渗漏、终态并发竞态、死循环与中断核对、30 轮上下文与缓存压测、两阶段全生命周期、WebUI 接口安全、v1.0.1 崩溃与规划修复，以及 v1.1.0 的工作区优先、精确计量、上下文精简与低摩擦审批流回归。

```bash
python -m pytest -v tests
```

---

宿主机管理员还应配合完成以下运维措施：

- 为容器设置内存与 CPU 限额，预留宿主机维护资源；参考配置为 2–2.5 GiB 内存，并至少留出 1 个 CPU 核供宿主机使用。
- 按需配置 2–4 GB Swap，清理或移出历史测试工作区的巨型 `node_modules`。
- 检查宿主配置文件的 UTF-8 BOM，转为无 BOM UTF-8；核对方案注册表及默认方案，避免误删标准或只读方案。插件 BOM 容错仅覆盖插件自身存储。
- 跟进 AstrBot 上游 GrepTool 修复；插件侧的有界搜索防护不依赖宿主升级。

---

## 九、版本说明与开源协议

- **v1.2.1**（2026-12-04）：遵循 AstrBot 插件商店上架规范，将全仓日志统一切换为 `from astrbot.api import logger`（移除内置 `logging` 模块导入），同时保持本地独立 WebUI 预览兼容并更新日志单测；详见 [`CHANGELOG.md`](CHANGELOG.md)。
- **v1.2.0**（2026-12-02）：纯净适配 AstrBot `4.30.0`（迁移至 `astrbot.core.astr_agent_runtime.*` 运行时与工具路径、对齐 `_get_runtime_computer_tools` 新签名与角色化本地权限策略、移除已弃用的 `@register` 装饰器、完善 `metadata.yaml` 4.30 规范字段）；详见 [`CHANGELOG.md`](CHANGELOG.md)。
- **v1.1.1**（2026-12-02）：紧急移除背离「原 Bot 一致性干活」初衷的 `compact_persona`（300 字硬截断精简人设）前后端功能与开关，后台隔离任务默认完整保留来源 Bot 人设（依托静态前缀缓存低成本复用），并将「无人设纯执行 + 主 Bot 转述」方案纳入 `v2.0.0` 双层主从协作路线图；详见 [`CHANGELOG.md`](CHANGELOG.md)。
- **v1.1.0**（2026-12-01）：工作区优先与路径去重、Token/缓存命中与工具调用精确统计、上下文体积与单快照增量唤醒精简、三档审批策略（`lightweight` / `standard` / `strict`）与 `tool_batch` 批量审批、WebUI 任务/项目删除与提示词预览，并移除过度防御的刚性核验与冗余落盘；详见 [`CHANGELOG.md`](CHANGELOG.md)。
- **v1.0.1**（2026-11-30，热修复）：硬拒绝退化搜索与危险大目录扫描，本地 grep 采用有界流式执行和无 `rg` 兜底；规划阶段支持跨目录普通只读调研并下发真实工作区与目录边界。立项新增 `scope_roots` / `brief`，候选目录经审批才授予写权限；显式未知方案返回错误与可用方案，修复 BOM 读取、崩溃后用量对账及私信失败告警。新增 17 项回归测试，总计 59 项。
- **v1.0.0**（2026-11-29）：全面架构重构版本，移除画布工作流引擎与外置自定义 HTTP API，全面转向隐藏式隔离工具箱、方案系统、零暴露加密保险箱与统一极简 WebUI。
- 旧版带画布代码保留在历史提交及备份归档中。
- 本项目遵循仓库根目录 [`LICENSE`](LICENSE) 开源协议。
