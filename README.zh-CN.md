# lark-claude-router

> [English](README.md) | 简体中文

面向 [lark-channel-bridge](https://www.npmjs.com/package/lark-channel-bridge) + **Claude Code CLI** 的零依赖（纯 Python 3 标准库）**安全护栏启动器、多 Agent 自动总控包装层与预检切换/回滚工具**。

让一个飞书 / Lark 机器人直接对接你本机的 **Claude Code 总控**：由 Claude 自动识别任务类型并在授权范围内派工给本机子 Agent（如 Codex CLI、代码审查 CLI、`lark-cli` 等），同时在共享群和非机主场景下从**宿主进程层（Fail-Closed）**彻底剥夺本地工具和 MCP 权限——无需修改 `lark-channel-bridge` 上游源码，也绝不读取或复制任何密钥。

---

## 核心架构

通过把 `0500` 权限的安全启动器放到 `LaunchAgent` 的 `PATH` 最前面，零侵入拦截每次 `claude` 调用：

```text
飞书私聊 / 群聊消息
        │
        ▼  WebSocket 长连接事件
lark-channel-bridge（Node >= 20.12，macOS LaunchAgent 常驻）
        │  stdin: <bridge_context>{senderId, chatId, chatType...}</bridge_context> + <user_input>
        │  按 LaunchAgent PATH 调用 `claude`
        ▼
~/.local/share/lark-claude-router/claude-bin/claude（Python -IS，权限 0500）
        ├─ 1. 仅解析 stdin 最开头的 <bridge_context> JSON（无视正文里伪造的标签）
        ├─ 2. Fail-closed 四级权限判定（senderId + chatType + 白名单 chatId）
        ├─ 3. CLI 底层硬隔离（--tools ""、--strict-mcp-config、--permission-mode）
        ├─ 4. 参数白名单（拒绝 bypass/plugin-dir/settings/tools）+ 敏感环境变量清洗
        ├─ 5. 注入静态路由策略（--append-system-prompt）+ 仅元数据 0600 审计日志
        └─ 6. 零缓冲透传 stream-json → 脱敏落盘 0600 运行状态供本机实时看板读取
        │
        ▼
Claude Code CLI（总控 / 总设计师）
        ├─ 分析 / 需求 / 架构 / 汇总 ──▶ Claude 直接处理
        ├─ 开发 / 联调 / 浏览器与 UI 验收 ──▶ 按需调用本机 Codex CLI（可选）
        └─ 代码审查 / 接口集成测试 / 飞书表同步 ──▶ 按需调用其他本地 CLI（可选）

本机实时监控（仅监听 127.0.0.1 回环地址）
        ├─ `lark-claude-router dashboard`（http://127.0.0.1:8788，2s 自动刷新 + `--cli` 终端速查）
        └─ `lark-claude-router menubar install`（macOS 原生顶部菜单栏常驻图标 + 完成/异常系统通知）
```

---

## 四级安全隔离模型（Fail-Closed）

| 档位 | 命中条件 | 模式 | 本机工具与 MCP | 行为说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`owner_p2p`** | 机主本人私聊（`p2p`） | `acceptEdits` | 配置的 `owner_tools` + 可选只读目录 `readonly_add_dirs` | 完整总控模式，可操作本地工具并派工子 Agent |
| **`owner_allowed_group`** | 机主本人在**白名单群**（`allowed_exec_group_ids`） | `acceptEdits` | 同上 + 群聊防间接提示词注入护栏 | 可执行常规只读回归/验收等任务；群内拒绝 `git push`/发布/删文件/改配置/读凭证 |
| **`owner_group`** | 机主本人在**非白名单群** | `plan` | **无**（`--tools ""`，空 MCP） | 仅计划与只读问答 |
| **`guest_readonly`** | 所有非机主成员（**含白名单群内同事**）、机器人、未知/畸形上下文 | `plan` | **无**（`--tools ""`，空 MCP） | 仅基于消息文字回答，零本机权限 |

---

## 一键开箱部署（推荐新手）

### 前置准备
- **macOS**（支持 LaunchAgent；Linux 用户也可运行 `init` / `install` / `check` 并将 `claude-bin` 放到自己服务的 `PATH` 最前）
- **Python 3.9+**（系统自带标准库即可，无需 `pip install`）
- **Node.js `>= 20.12`**（`lark-channel-bridge` 运行必需）
- **Claude Code CLI**（需先在独立终端完成登录/网关配置，确保 `claude -p "Reply OK"` 能正常回复）

### 一条命令走完安装、配对、预检与切换

```bash
git clone https://github.com/Sherry1994/lark-claude-router.git
cd lark-claude-router
./bin/lark-claude-router setup
```

`setup` 会按顺序自动引导你完成全部 6 步：
1. 检查 Node.js `>= 20.12`
2. 检查 `lark-channel-bridge`——如未安装，询问后自动执行 `npm install -g lark-channel-bridge`
3. 检查是否已有飞书机器人 profile——如未配对，询问后自动拉起 `lark-channel-bridge profile create`（扫码或已有应用凭证配对，本工具不接触任何密钥）
4. 检查 Claude Code CLI
5. 自动串联 `init`（填你的飞书 `open_id`、可选白名单群与工作目录）→ `install`（生成 `0500` 启动器与 `0600` 运行时配置）→ `check`（本地零工具预检，不发飞书消息）
6. 预检通过后询问是否切换现网桥接服务（`switch`），并保留一键回滚快照

> 先预览将执行哪些步骤（不改动本机任何状态）：
> ```bash
> ./bin/lark-claude-router setup --dry-run
> ```

---

## 分步命令速查（进阶用户）

```bash
# 1. 环境体检（Node / bridge / Claude CLI 加固参数 / 可选子 Agent）
./bin/lark-claude-router doctor

# 2. 生成本机 0600 配置（支持 --non-interactive 参数化）
./bin/lark-claude-router init

# 3. 安装 0500 启动器、0600 runtime.json、0400 路由策略
./bin/lark-claude-router install

# 4. 本地合成零工具群聊预检（不向飞书发送任何消息）
./bin/lark-claude-router check

# 5. 正式切换（先自动复跑预检，成功才停旧启新）
./bin/lark-claude-router switch

# 6. 查看运行状态与 LaunchAgent PATH 是否命中安全启动器
./bin/lark-claude-router status

# 7. 一键回滚到原 agentKind、工作目录、权限和 LaunchAgent PATH
./bin/lark-claude-router rollback
```

---

## 实时任务进度监控与飞书阶段播报（v0.2.0 新增）

解决飞书下发耗时任务后看不到执行进度与子 Agent 状态的痛点，同样零外部依赖：

1. **透明流式任务追踪器**
   - `0500` 启动器以零缓冲逐行透传 Claude 的 `stream-json` 输出（不延迟飞书流式卡片），同时解析权限档位、模型、PID、耗时、参与执行方（`claude` / `codex` / `agy` / `lark-cli`）、工具调用明细与阶段播报。
   - 自动对常见 Token / 密码 / Cookie 脱敏后，以 `0600` 权限落盘到 `~/.lark-channel/profiles/<profile>/runs/<run_id>.json`（自动保留最近 200 条）。如需关闭可在配置中设置 `"run_tracking_enabled": false`。
2. **本机 Web 实时看板 & 终端速查（仅绑定 `127.0.0.1`）**
   ```bash
   # 前台启动 Web 看板（默认 http://127.0.0.1:8788，每 2 秒自动刷新）
   ./bin/lark-claude-router dashboard

   # 终端一行速查 Bot 状态与最近 10 条任务进度
   ./bin/lark-claude-router dashboard --cli

   # 可选：安装为 macOS 常驻 LaunchAgent（开机自启，仅本机回环可访问）
   ./bin/lark-claude-router dashboard-service install
   ./bin/lark-claude-router dashboard-service status
   ./bin/lark-claude-router dashboard-service uninstall
   ```
   - 展示 Bot 在线状态与运行时长、运行中任务卡片（含活跃子进程树）、今日统计 KPI、群聊/私聊/异常筛选以及完整步骤时间线。
   - 可在配置中用 `"chat_labels": {"oc_...": "我的项目群"}` 为常用群聊设置友好展示名称。
3. **macOS 原生顶部菜单栏监控 + 系统通知（v0.3.0 新增，无需开浏览器）**
   ```bash
   # 使用本机 swiftc 编译 macos/LarkBridgeMonitor.swift（无 Dock 图标），
   # 自动确保回环看板服务就绪并注册 macOS 开机自启：
   ./bin/lark-claude-router menubar install

   ./bin/lark-claude-router menubar status
   ./bin/lark-claude-router menubar uninstall
   ```
   - 屏幕右上角抬头即见：空闲显示绿色 `● 0`，有任务执行时显示蓝色 `⚡ 1 · 34s`（实时跳秒），Bot 离线红色告警。
   - 点击下拉菜单直接查看运行中步骤、活跃子进程与最近 6 条任务结果；任务完成或异常中断时自动弹出 macOS 系统通知（菜单内可一键开关与测试）。
4. **飞书流式卡片阶段播报**
   - `templates/router_policy.md` 内置阶段播报规范：执行多步骤或耗时子 Agent 任务前，先输出一行简短进度（如 `⏳ [1/4] 正在读取项目配置…`），触发飞书流式卡片实时刷新。

---

## 安全与运维注意事项

1. **群聊间接提示词注入风险**：启用 `allowed_exec_group_ids` 后，你在白名单群 `@` 机器人时，同群其他成员的历史消息或引用文本可能进入上下文。建议仅把受控项目群加入白名单（或留空，仅在私聊触发执行），且高危操作一律在私聊确认。
2. **不要在普通 Shell 下直接执行 `lark-channel-bridge restart`**：会用普通 `PATH` 覆盖 LaunchAgent 配置导致绕过护栏启动器。请始终用 `./bin/lark-claude-router switch` 或 `./bin/lark-claude-router status` 检查 `LaunchAgent PATH ok: True`。
3. **不要把 `~/.claude` 根目录加入 `readonly_add_dirs`**：只添加不含凭证的子目录（例如 `~/.claude/skills`）。
4. **审计日志**：仅记录元数据（档位、`chat_id`、`sender_id`、`effective_mode`、`local_tools`、`cwd`，不记正文与凭证），以 `0600` 写入 `~/.lark-channel/profiles/<profile>/logs/guardrail-audit.jsonl`。

---

## 运行离线单元测试

全量测试完全离线运行，不访问网络、不触碰凭证、不修改现网服务：

```bash
python3 -I -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](LICENSE)
