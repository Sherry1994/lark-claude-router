# lark-claude-router

> English | [简体中文](README.zh-CN.md)

A zero-dependency (Python 3 stdlib) security guardrail, multi-agent orchestrator wrapper, and preflight-gated cutover tool for [lark-channel-bridge](https://www.npmjs.com/package/lark-channel-bridge) + **Claude Code CLI**.

Turn a single Feishu/Lark bot into a local **Claude Code orchestrator** that can automatically delegate tasks to local worker CLIs (such as Codex CLI, code-review CLIs, or `lark-cli`), while enforcing **host-level, fail-closed tool isolation** in shared chats and for non-owners—without modifying upstream `lark-channel-bridge` source code or copying any credentials.

---

## Why This Exists

Running a local coding agent behind a Feishu/Lark bot creates two immediate problems:

1. **Shared-chat safety**: Prompt instructions alone are not an access boundary. If any group member can trigger shell or file tools on the host machine, indirect prompt injection or casual requests can expose local files or execute unintended commands.
2. **Multi-agent orchestration**: You may want one bot entrypoint where Claude handles analysis, architecture, and coordination, while dispatching specialized local CLIs (e.g., Codex for coding/browser automation, review CLIs for code review/API tests) only when authorized.

`lark-claude-router` solves this by placing a hardened `0500` `claude` launcher at the front of the bridge's `LaunchAgent` `PATH`:

```text
Feishu / Lark Message (DM or Group)
        │
        ▼  WebSocket event
lark-channel-bridge (Node >= 20.12, macOS LaunchAgent)
        │  stdin: <bridge_context>{senderId, chatId, chatType, ...}</bridge_context> + <user_input>
        │  execs `claude` from LaunchAgent PATH
        ▼
~/.local/share/lark-claude-router/claude-bin/claude  (Python -IS, mode 0500)
        ├─ 1. Parses ONLY a leading <bridge_context> JSON block (ignores spoofed tags in user text)
        ├─ 2. Fail-closed 4-tier classification (senderId + chatType + chatId allowlist)
        ├─ 3. Enforces CLI-level tool isolation (--tools "", --strict-mcp-config, --permission-mode)
        ├─ 4. Rejects privilege-escalating flags & scrubs sensitive host env vars
        ├─ 5. Injects static routing policy (--append-system-prompt) & logs 0600 metadata audit
        └─ 6. Zero-buffered stream-json passthrough → writes redacted 0600 run state for local dashboard
        │
        ▼
Claude Code CLI (Orchestrator)
        ├─ Analysis / planning / docs / summary ──▶ Claude handles directly
        ├─ Coding / browser & UI verification   ──▶ Dispatches local Codex CLI (optional)
        └─ Code review / API tests / Feishu CLI ──▶ Dispatches local worker CLIs (optional)

Local Observability (Loopback Only)
        ├─ `lark-claude-router dashboard` (127.0.0.1:8788, 2s live refresh + `--cli` summary)
        └─ `lark-claude-router menubar install` (Native macOS Swift/AppKit menu bar app + system notifications)
```

---

## 4-Tier Security Model (Fail-Closed)

| Tier | Match Condition | Mode | Local Tools & MCP | Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **`owner_p2p`** | Verified `owner_open_id` in private IM (`p2p`) | `acceptEdits` | Configured `owner_tools` + optional `readonly_add_dirs` | Full orchestrator mode; can run tools & dispatch local workers |
| **`owner_allowed_group`** | Verified `owner_open_id` in an allowlisted `group` (`allowed_exec_group_ids`) | `acceptEdits` | Configured `owner_tools` + group anti-injection guardrail | Can run authorized tasks (e.g., read-only regression tests); refuses destructive/deploy/push/credential actions in group chats |
| **`owner_group`** | Verified `owner_open_id` in any **non-allowlisted** group | `plan` | **None** (`--tools ""`, empty MCP) | Read-only planning & Q&A only |
| **`guest_readonly`** | Any non-owner (including colleagues inside allowlisted groups), bots, comments, unknown/malformed context | `plan` | **None** (`--tools ""`, empty MCP) | Read-only Q&A strictly from message text; zero host access |

### Key Hardening Details
- **Zero credential handling**: Never reads, copies, prints, or migrates Feishu secrets, keystores, or Claude API tokens. Claude loads its own existing `~/.claude/settings.json` / auth directly.
- **Anti-spoofing parser**: Only parses `<bridge_context>{...}</bridge_context>` at byte offset 0 via `json.JSONDecoder().raw_decode`. Any `<bridge_context>` pasted inside `<user_input>` is ignored.
- **Strict runtime config check**: The launcher opens `runtime.json` with `O_NOFOLLOW`, verifies file ownership, and refuses to run if permissions are group- or world-accessible.
- **Adaptive CLI hardening**: Automatically detects your installed Claude Code CLI version's supported flags (`--restricted`, `--safe-mode`, `--permission-prompts`, `--system-prompt-snapshot`, `--disable-slash-commands`) during `install`, while always enforcing `--permission-mode`, `--strict-mcp-config`, `--mcp-config`, `--no-chrome`, and `--tools`.
- **Preflight-gated cutover & safe rollback**: `switch` runs a local synthetic zero-tool group test first (never sends a Feishu message). If auth or isolation fails, the live bridge is untouched. Original non-secret profile fields and `PATH` are snapshotted (`0600`) for one-command `rollback`.

---

## Prerequisites

- **macOS** (LaunchAgent support; Linux users can still use `init`, `install`, `check`, and wire `claude-bin` into their own service `PATH`)
- **Python 3.9+** (standard library only, no `pip install` needed)
- **Node.js >= 20.12** (required by `lark-channel-bridge` for `node:util.styleText`)
- **`lark-channel-bridge`** installed and already paired with a Feishu/Lark bot profile
- **Claude Code CLI** installed and authenticated (verify `claude -p "Reply OK"` works in a standalone terminal)
- *(Optional)* Local worker CLIs such as `codex`, `agy`, or `lark-cli` on your `PATH`

---

## Quickstart

```bash
git clone https://github.com/Sherry1994/lark-claude-router.git
cd lark-claude-router
```

### Option A: One-Command Guided Setup (Recommended for First-Time Users)

If you haven't installed `lark-channel-bridge` or paired a Feishu/Lark bot yet, run:

```bash
./bin/lark-claude-router setup
```

`setup` automatically guides you through all 6 steps:
1. Checks Node.js `>= 20.12`
2. Checks `lark-channel-bridge` — if missing, offers to run `npm install -g lark-channel-bridge`
3. Checks paired bot profiles — if none exist, offers to launch `lark-channel-bridge profile create` (QR code or existing app credentials)
4. Checks Claude Code CLI
5. Runs interactive `init` → `install` → local zero-tool `check` (no Feishu messages sent)
6. Asks before cutting over the live bridge (`switch`) and prints your one-command `rollback`

> Tip: Preview what `setup` would do without changing anything:
> ```bash
> ./bin/lark-claude-router setup --dry-run
> ```

### Option B: Step-by-Step Manual Setup

#### 1. Check your environment
```bash
./bin/lark-claude-router doctor
```

#### 2. Create your local config (`0600`)
```bash
./bin/lark-claude-router init
```
You will be prompted for:
- Your `lark-channel-bridge` profile name
- Your Feishu/Lark `owner_open_id` (`ou_...`)
- Optional allowlisted group `chat_id`s (`oc_...`, leave blank for DM-only execution)
- Default workspace directory and optional read-only extra directories (e.g., `~/.claude/skills`)

> Non-interactive mode is also supported:
> ```bash
> ./bin/lark-claude-router init --non-interactive \
>   --profile my-bot \
>   --owner-open-id ou_xxxxxxxx \
>   --allowed-groups oc_xxxxxxxx \
>   --workspace ~/workspace
> ```

#### 3. Install hardened artifacts & run local preflight
```bash
./bin/lark-claude-router install
./bin/lark-claude-router check
```
`check` runs a local synthetic zero-tool group prompt (no Feishu messages sent) and verifies:
- Claude authentication succeeds (no HTTP 401 / login failure)
- Group `permissionMode` is `plan`, `tools` is `[]`, and `mcp_servers` is `[]`
- Model replies `OK`

#### 4. Switch your bridge to Claude (and rollback anytime)
```bash
# Cut over (re-runs preflight automatically before touching the running service)
./bin/lark-claude-router switch

# Inspect live status & LaunchAgent PATH
./bin/lark-claude-router status

# Restore original agentKind, workspace, permissions, and LaunchAgent PATH
./bin/lark-claude-router rollback
```

---

## Live Task Monitoring & Stage Progress

Starting in `v0.2.0`, `lark-claude-router` includes built-in real-time observability with zero extra dependencies:

1. **Transparent Stream-JSON Run Tracker**:
   - The `0500` launcher passes Claude's `stream-json` stdout through byte-for-byte without buffering (so Feishu streaming cards remain instant), while recording sanitized run state (tier, model, PID, duration, workers invoked, tool timeline, and stage updates) to `~/.lark-channel/profiles/<profile>/runs/<run_id>.json` (`0600`, auto-pruned to the latest 200 runs).
   - Common token/password/cookie patterns are automatically redacted before writing to disk. Set `"run_tracking_enabled": false` in your config if you prefer direct `os.execv`.
2. **Loopback Web Dashboard & Terminal Quick-View (`127.0.0.1` only)**:
   ```bash
   # Foreground Web dashboard (auto-refreshes every 2s at http://127.0.0.1:8788)
   ./bin/lark-claude-router dashboard

   # Terminal one-shot status summary
   ./bin/lark-claude-router dashboard --cli

   # Optional: run as an always-on macOS LaunchAgent (loopback 127.0.0.1 only)
   ./bin/lark-claude-router dashboard-service install
   ./bin/lark-claude-router dashboard-service status
   ./bin/lark-claude-router dashboard-service uninstall
   ```
   - Displays Bot daemon health (PID & uptime), active running tasks with live child process trees (`codex`, `agy`, `lark-cli`, etc.), daily KPI counts, filter tabs (`All / Running / Group / DM / Error`), and per-step execution timelines.
   - Add friendly group names in your config via `"chat_labels": {"oc_...": "My Project Group"}`.
3. **Native macOS Menu Bar App & System Notifications (`v0.3.0`, no browser needed)**:
   ```bash
   # Compiles macos/LarkBridgeMonitor.swift via swiftc (LSUIElement=true, no Dock icon),
   # auto-installs the loopback dashboard LaunchAgent if needed, and starts at login:
   ./bin/lark-claude-router menubar install

   ./bin/lark-claude-router menubar status
   ./bin/lark-claude-router menubar uninstall
   ```
   - Shows a live status pill in the top-right macOS menu bar (`● 0` when idle, `⚡ 1 · 34s` with live ticking seconds while tasks run, red warning if the bot is offline).
   - Click the icon to inspect running steps, live child processes, and the 6 most recent runs without opening a browser; sends native macOS notifications automatically when tasks finish or fail (toggleable from the menu).
4. **Feishu Streaming Card Stage Updates**:
   - `templates/router_policy.md` instructs Claude to emit brief stage lines (`⏳ [1/4] ...`) before heavy multi-step tool or worker runs so Feishu streaming cards refresh live instead of staying silent.

---

## Customizing Routing Policy

After `install`, customize `~/.local/share/lark-claude-router/router_policy.md` (chmod `0600` before editing, `0400` after) to describe your team's worker CLIs, project directories, or skill paths. Because the launcher runs in `--setting-sources ""` / safe mode, list any local Markdown skill paths explicitly in `router_policy.md` and add their parent skill directory (never `~/.claude` root!) to `readonly_add_dirs`.

---

## Security Caveats & Operational Notes

1. **Group indirect prompt injection**: Enabling `allowed_exec_group_ids` gives `owner_allowed_group` local tool access when *you* trigger the bot in that group. Quoted messages or chat history from other group members may still enter the prompt context. Keep `allowed_exec_group_ids` minimal (or empty for DM-only execution) and never approve destructive/deploy actions from group threads.
2. **Do not run bare `lark-channel-bridge restart`**: Running `restart` under a plain shell `PATH` overwrites the LaunchAgent's `PATH` and bypasses the hardened launcher. Use `./bin/lark-claude-router switch` or `./bin/lark-claude-router status` to verify `LaunchAgent PATH ok: True`.
3. **Never add `~/.claude` root to `readonly_add_dirs`**: Only add specific non-secret subdirectories such as `~/.claude/skills`.
4. **Audit log**: Metadata-only JSONL records (`policy_tier`, `chat_id`, `sender_id`, `effective_mode`, `local_tools`, `cwd`—never prompts or credentials) are written with `0600` permissions to `~/.lark-channel/profiles/<profile>/logs/guardrail-audit.jsonl`.

---

## Running Tests

All unit tests run completely offline with zero credentials, network calls, or live bridge changes:

```bash
python3 -I -m unittest discover -s tests -v
```

---

## License

[MIT](LICENSE)
