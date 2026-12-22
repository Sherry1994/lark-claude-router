"""Configuration management and local environment discovery."""
import glob
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "lark-claude-router" / "config.json"
DEFAULT_INSTALL_DIR = Path.home() / ".local" / "share" / "lark-claude-router"
DEFAULT_LARK_HOME = Path.home() / ".lark-channel"
DEFAULT_OWNER_TOOLS = ["Bash", "Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit"]


def expand(path_str):
    if not path_str:
        return ""
    return str(Path(path_str).expanduser().resolve(strict=False))


def write_json_atomic(path, data, mode=0o600):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".tmp-")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def node_supports_bridge(node_path):
    """Check whether node supports node:util styleText (Node >= 20.12 / 22)."""
    if not node_path or not os.access(node_path, os.X_OK):
        return False
    try:
        proc = subprocess.run(
            [node_path, "-e", "import('node:util').then(m => process.exit(typeof m.styleText === 'function' ? 0 : 1))"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect_node():
    """Find a Node.js binary compatible with lark-channel-bridge."""
    candidates = []
    home = Path.home()
    candidates.append(str(home / ".hermes/node/bin/node"))
    for p in sorted(glob.glob(str(home / ".nvm/versions/node/v*/bin/node")), reverse=True):
        candidates.append(p)
    for fixed in ("/opt/homebrew/bin/node", "/usr/local/bin/node"):
        candidates.append(fixed)
    found = shutil.which("node")
    if found:
        candidates.append(found)

    seen = set()
    for cand in candidates:
        resolved = os.path.realpath(cand)
        if resolved in seen:
            continue
        seen.add(resolved)
        if node_supports_bridge(cand):
            return cand
    return ""


def detect_claude():
    """Find the best available local Claude Code CLI binary."""
    home = Path.home()
    candidates = [
        str(home / ".local/bin/claude"),
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ]
    found = shutil.which("claude")
    if found:
        candidates.append(found)
    for cand in candidates:
        if cand and os.access(cand, os.X_OK):
            # Avoid picking our own wrapper if already on PATH.
            if "lark-claude-router" in cand or "lark-bridge-tools" in cand:
                continue
            return cand
    return ""


def probe_claude_capabilities(claude_bin):
    """Inspect `claude --help` to detect supported hardening flags."""
    caps = {
        "restricted": False,
        "safe_mode": False,
        "permission_prompts": False,
        "system_prompt_snapshot": False,
        "disable_slash_commands": False,
    }
    if not claude_bin or not os.access(claude_bin, os.X_OK):
        return caps
    try:
        proc = subprocess.run([claude_bin, "--help"], capture_output=True, text=True, timeout=15)
        out = proc.stdout + "\n" + proc.stderr
    except (OSError, subprocess.SubprocessError):
        return caps
    caps["restricted"] = "--restricted" in out
    caps["safe_mode"] = "--safe-mode" in out
    caps["permission_prompts"] = "--permission-prompts" in out
    caps["system_prompt_snapshot"] = "--system-prompt-snapshot" in out
    caps["disable_slash_commands"] = "--disable-slash-commands" in out
    return caps


def detect_npm(node_bin=""):
    """Find npm matching the detected Node.js binary first, then PATH."""
    if node_bin:
        sibling = Path(node_bin).resolve().parent / "npm"
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
    return shutil.which("npm") or ""


def detect_bridge_binary(node_bin=""):
    home = Path.home()
    candidates = []
    if node_bin:
        candidates.append(str(Path(node_bin).resolve().parent / "lark-channel-bridge"))
    candidates.extend([
        str(home / ".local/bin/lark-channel-bridge"),
        "/opt/homebrew/bin/lark-channel-bridge",
        "/usr/local/bin/lark-channel-bridge",
        shutil.which("lark-channel-bridge") or "",
    ])
    for cand in candidates:
        if cand and os.path.exists(cand):
            return cand
    return ""


def list_bridge_profiles(lark_home=DEFAULT_LARK_HOME):
    """List profile names from ~/.lark-channel/config.json without exposing secrets."""
    cfg_path = Path(lark_home) / "config.json"
    if not cfg_path.is_file():
        return []
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        return []
    result = []
    for name, val in profiles.items():
        if isinstance(val, dict):
            result.append({"name": name, "agentKind": val.get("agentKind", "unknown")})
    return result


def detect_optional_workers():
    return {
        tool: bool(shutil.which(tool) or (Path.home() / ".local/bin" / tool).exists())
        for tool in ("codex", "agy", "lark-cli")
    }


def load_user_config(config_path=DEFAULT_CONFIG_PATH):
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}. Run `lark-claude-router init` first.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Config file must contain a JSON object")
    return normalize_config(data)


def normalize_config(raw):
    """Expand paths and fill safe defaults without mutating caller dict."""
    profile = str(raw.get("profile", "")).strip()
    owner_open_id = str(raw.get("owner_open_id", "")).strip()
    if not profile:
        raise ValueError("`profile` is required")
    if not owner_open_id or owner_open_id.startswith("ou_replace_with"):
        raise ValueError("`owner_open_id` must be set to your real Feishu/Lark open_id (e.g. ou_...)")

    lark_home = expand(raw.get("lark_channel_home") or str(DEFAULT_LARK_HOME))
    install_dir = expand(raw.get("install_dir") or str(DEFAULT_INSTALL_DIR))
    claude_bin = expand(raw.get("claude_binary") or detect_claude())
    node_bin = expand(raw.get("node_binary") or detect_node())
    bridge_bin = expand(raw.get("bridge_binary") or detect_bridge_binary(node_bin))
    settings_path = expand(raw.get("claude_settings_path") or "~/.claude/settings.json")
    default_workspace = expand(raw.get("default_workspace") or str(Path.home()))
    policy_file = expand(raw.get("policy_file") or str(Path(install_dir) / "router_policy.md"))
    audit_log_path = expand(
        raw.get("audit_log_path")
        or str(Path(lark_home) / "profiles" / profile / "logs" / "guardrail-audit.jsonl")
    )
    runs_dir = expand(
        raw.get("runs_dir")
        or str(Path(lark_home) / "profiles" / profile / "runs")
    )
    mcp_config_file = expand(raw.get("mcp_config_file") or "")

    groups = [
        str(g).strip()
        for g in (raw.get("allowed_exec_group_ids") or [])
        if str(g).strip() and not str(g).strip().startswith("oc_optional_")
    ]
    raw_labels = raw.get("chat_labels") or {}
    chat_labels = {
        str(k).strip(): str(v).strip()
        for k, v in (raw_labels.items() if isinstance(raw_labels, dict) else [])
        if str(k).strip() and str(v).strip() and not str(k).strip().startswith("oc_optional_")
    }
    add_dirs = [expand(d) for d in (raw.get("readonly_add_dirs") or []) if str(d).strip()]
    owner_tools = [str(t).strip() for t in (raw.get("owner_tools") or DEFAULT_OWNER_TOOLS) if str(t).strip()]
    allowed_mcp = [str(p).strip() for p in (raw.get("allowed_mcp_tool_patterns") or []) if str(p).strip()]
    extra_env = dict(raw.get("extra_env") or {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    run_tracking_enabled = bool(raw.get("run_tracking_enabled", True))
    try:
        dashboard_port = int(raw.get("dashboard_port") or 8788)
    except (TypeError, ValueError):
        dashboard_port = 8788
    if not (1024 <= dashboard_port <= 65535):
        dashboard_port = 8788

    return {
        "profile": profile,
        "owner_open_id": owner_open_id,
        "allowed_exec_group_ids": groups,
        "chat_labels": chat_labels,
        "default_workspace": default_workspace,
        "readonly_add_dirs": add_dirs,
        "owner_tools": owner_tools,
        "claude_binary": claude_bin,
        "claude_settings_path": settings_path,
        "node_binary": node_bin,
        "bridge_binary": bridge_bin,
        "lark_channel_home": lark_home,
        "install_dir": install_dir,
        "policy_file": policy_file,
        "mcp_config_file": mcp_config_file,
        "allowed_mcp_tool_patterns": allowed_mcp,
        "audit_log_path": audit_log_path,
        "runs_dir": runs_dir,
        "run_tracking_enabled": run_tracking_enabled,
        "dashboard_port": dashboard_port,
        "extra_env": extra_env,
    }
