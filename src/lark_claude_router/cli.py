"""Turnkey CLI for lark-claude-router: doctor, init, install, check, switch, rollback, status."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys

from . import __version__
from .dashboard import DEFAULT_PORT, DashboardContext, print_cli_status, serve_dashboard
from .config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_INSTALL_DIR,
    DEFAULT_LARK_HOME,
    DEFAULT_OWNER_TOOLS,
    detect_bridge_binary,
    detect_claude,
    detect_node,
    detect_npm,
    detect_optional_workers,
    expand,
    list_bridge_profiles,
    load_user_config,
    normalize_config,
    probe_claude_capabilities,
    write_json_atomic,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_SOURCE = Path(__file__).resolve().parent / "launcher.py"
DEFAULT_POLICY_TEMPLATE = REPO_ROOT / "templates" / "router_policy.md"
MENUBAR_SWIFT_SOURCE = REPO_ROOT / "macos" / "LarkBridgeMonitor.swift"


def plist_path_for(profile):
    return Path.home() / "Library" / "LaunchAgents" / f"ai.lark-channel-bridge.bot.{profile}.plist"


def _safe_label_part(profile):
    return "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in str(profile))


def dashboard_label_for(profile):
    return f"ai.lark-claude-router.dashboard.{_safe_label_part(profile)}"


def dashboard_plist_path_for(profile):
    return Path.home() / "Library" / "LaunchAgents" / f"{dashboard_label_for(profile)}.plist"


def menubar_label_for(profile):
    return f"ai.lark-claude-router.menubar.{_safe_label_part(profile)}"


def menubar_plist_path_for(profile):
    return Path.home() / "Library" / "LaunchAgents" / f"{menubar_label_for(profile)}.plist"


def menubar_app_path_for(cfg):
    return Path(cfg["install_dir"]) / "LarkBridgeMonitor.app"


def backup_path_for(cfg):
    return Path(cfg["lark_channel_home"]) / "profiles" / cfg["profile"] / "claude-router-rollback.json"


def launcher_path_for(cfg):
    return Path(cfg["install_dir"]) / "claude-bin" / "claude"


def runtime_config_path_for(cfg):
    return Path(cfg["install_dir"]) / "runtime.json"


def bridge_env(cfg, custom_path=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC", "CLAUDE"))}
    env["LARK_CHANNEL_HOME"] = cfg["lark_channel_home"]
    env["LARK_CHANNEL"] = "1"
    env["LARK_CHANNEL_PROFILE"] = cfg["profile"]
    if custom_path is not None:
        env["PATH"] = custom_path
    return env


def run_bridge(cfg, action, path_value=None):
    if not cfg["node_binary"]:
        raise RuntimeError("Compatible Node.js (>=20.12) not found. Set `node_binary` in config.")
    if not cfg["bridge_binary"]:
        raise RuntimeError("`lark-channel-bridge` binary not found. Set `bridge_binary` in config.")
    cmd = [cfg["node_binary"], cfg["bridge_binary"], action]
    if action != "ps":
        cmd.extend(["--profile", cfg["profile"]])
    subprocess.run(cmd, env=bridge_env(cfg, custom_path=path_value), check=True, timeout=90)


def _confirm(question, default_yes=True, auto_yes=False):
    if auto_yes:
        return True
    hint = "[Y/n]" if default_yes else "[y/N]"
    ans = input(f"{question} {hint}: ").strip().lower()
    if not ans:
        return default_yes
    return ans in ("y", "yes")


def cmd_setup(args):
    """All-in-one guided setup: check/install bridge, pair bot, init, install, check, switch."""
    print(f"lark-claude-router v{__version__} — Guided Setup")
    print("=" * 56)

    # 1. Node.js >= 20.12
    node_bin = detect_node()
    if not node_bin:
        print("[1/6] Node.js (>= 20.12): MISSING")
        print("  Please install Node.js 22+ first, then re-run `./bin/lark-claude-router setup`:")
        print("    • Homebrew: brew install node")
        print("    • nvm:      nvm install 22 && nvm use 22")
        return 1
    print(f"[1/6] Node.js (>= 20.12): OK ({node_bin})")

    # 2. lark-channel-bridge
    bridge_bin = detect_bridge_binary(node_bin)
    if not bridge_bin:
        print("[2/6] lark-channel-bridge: NOT INSTALLED")
        npm_bin = detect_npm(node_bin)
        if not npm_bin:
            print("  npm not found alongside Node.js. Install manually:")
            print("    npm install -g lark-channel-bridge")
            return 1
        if args.dry_run:
            print(f"  [dry-run] Would run: {npm_bin} install -g lark-channel-bridge")
        elif _confirm("  Install `lark-channel-bridge` globally via npm now?", default_yes=True, auto_yes=args.yes):
            install_env = dict(os.environ)
            install_env["PATH"] = str(Path(node_bin).resolve().parent) + ":" + install_env.get("PATH", "")
            subprocess.run([npm_bin, "install", "-g", "lark-channel-bridge"], env=install_env, check=True)
            bridge_bin = detect_bridge_binary(node_bin)
            if not bridge_bin:
                print("  Installed package, but binary was not found. Re-run `doctor` or set `bridge_binary` in config.")
                return 1
        else:
            print("  Skipped. Install manually with `npm install -g lark-channel-bridge` and re-run setup.")
            return 1
    print(f"[2/6] lark-channel-bridge: OK ({bridge_bin or 'dry-run'})")

    # 3. Bot profile pairing
    profiles = list_bridge_profiles(DEFAULT_LARK_HOME)
    if not profiles:
        print("[3/6] Feishu/Lark bot profile: NONE CONFIGURED")
        if args.dry_run:
            print("  [dry-run] Would launch: lark-channel-bridge profile create default")
        elif _confirm("  Launch `lark-channel-bridge profile create` to pair your bot now?", default_yes=True, auto_yes=args.yes):
            profile_name = _prompt("  New profile name", args.profile or "default") if not args.yes else (args.profile or "default")
            pair_env = dict(os.environ)
            pair_env["LARK_CHANNEL_HOME"] = str(DEFAULT_LARK_HOME)
            subprocess.run([node_bin, bridge_bin, "profile", "create", profile_name], env=pair_env, check=True)
            profiles = list_bridge_profiles(DEFAULT_LARK_HOME)
            if not profiles:
                print("  No profile detected after pairing. Run `lark-channel-bridge ui` or `profile create` and re-run setup.")
                return 1
        else:
            print("  Skipped. Pair your bot with `lark-channel-bridge profile create my-bot` and re-run setup.")
            return 1
    else:
        print(f"[3/6] Feishu/Lark bot profile: OK ({', '.join(p['name'] for p in profiles)})")

    # 4. Claude Code CLI
    claude_bin = detect_claude()
    if not claude_bin:
        print("[4/6] Claude Code CLI: MISSING")
        print("  Install Claude Code CLI first and complete sign-in (`claude`), then re-run setup:")
        print("    npm install -g @anthropic-ai/claude-code")
        return 1
    print(f"[4/6] Claude Code CLI: OK ({claude_bin})")

    if args.dry_run:
        print("[5/6] [dry-run] Would run init (if needed) -> install -> check (local zero-tool preflight).")
        print("[6/6] [dry-run] Would ask to switch bridge profile to hardened Claude router.")
        return 0

    # 5. init + install + preflight check
    config_path = Path(args.config).expanduser()
    if args.reconfigure or not config_path.is_file():
        print("[5/6] Creating local router config...")
        init_ns = argparse.Namespace(
            config=str(config_path),
            non_interactive=False,
            profile=args.profile,
            owner_open_id=args.owner_open_id,
            allowed_groups=args.allowed_groups,
            workspace=args.workspace,
            add_dirs=args.add_dirs,
            claude_binary=claude_bin,
            node_binary=node_bin,
            bridge_binary=bridge_bin,
        )
        rc = cmd_init(init_ns)
        if rc != 0:
            return rc
    else:
        print(f"[5/6] Using existing config: {config_path} (pass --reconfigure to recreate)")

    cfg = load_user_config(config_path)
    install_artifacts(cfg, force_policy=False)
    print("  Installed hardened launcher (0500), runtime config (0600), and policy (0400).")
    if not run_preflight(cfg, timeout=args.timeout):
        print("  Preflight failed. Verify Claude CLI works in a standalone terminal (`claude -p 'Reply OK'`), then run:")
        print(f"    ./bin/lark-claude-router switch --config {config_path}")
        return 2

    # 6. Switch live bridge profile
    if _confirm(f"[6/6] Switch profile '{cfg['profile']}' to hardened Claude router now?", default_yes=True, auto_yes=args.yes):
        switch_ns = argparse.Namespace(config=str(config_path), timeout=args.timeout)
        rc = cmd_switch(switch_ns)
        if rc == 0:
            print(f"\nDone! To monitor live tasks locally, run:")
            print(f"  ./bin/lark-claude-router dashboard --config {config_path}")
            print(f"  ./bin/lark-claude-router menubar install --config {config_path}   # macOS menu bar + notifications")
            print(f"To roll back anytime, run:\n  ./bin/lark-claude-router rollback --config {config_path}")
        return rc
    print(f"Skipped live switch. Run `./bin/lark-claude-router switch --config {config_path}` whenever ready.")
    return 0


def cmd_doctor(_args):
    node = detect_node()
    claude = detect_claude()
    caps = probe_claude_capabilities(claude)
    bridge = detect_bridge_binary(node)
    profiles = list_bridge_profiles()
    workers = detect_optional_workers()

    print(f"lark-claude-router v{__version__} — Environment Doctor")
    print("-" * 56)
    print(f"Python:                {sys.executable} ({sys.version.split()[0]})")
    print(f"Node (>=20.12):        {node or 'MISSING (required for lark-channel-bridge)'}")
    print(f"lark-channel-bridge:   {bridge or 'MISSING'}")
    print(f"Claude Code CLI:       {claude or 'MISSING'}")
    if claude:
        enabled = [k for k, v in caps.items() if v]
        print(f"  Hardening flags:     {', '.join(enabled) if enabled else 'standard (--tools/--strict-mcp-config)'}")
    print(f"Bridge profiles:       {json.dumps(profiles, ensure_ascii=False)}")
    print(f"Optional worker CLIs:  {json.dumps(workers, ensure_ascii=False)}")
    ok = bool(node and bridge and claude)
    print("-" * 56)
    print("Status:", "READY" if ok else "INCOMPLETE (install missing required dependencies above)")
    return 0 if ok else 1


def _prompt(label, default=""):
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or default


def cmd_init(args):
    config_path = Path(args.config).expanduser()
    profiles = list_bridge_profiles()
    default_profile = args.profile or (profiles[0]["name"] if profiles else "default")
    default_claude = detect_claude()
    default_node = detect_node()
    default_bridge = detect_bridge_binary(default_node) or str(Path.home() / ".local/bin/lark-channel-bridge")

    if args.non_interactive:
        profile = default_profile
        owner_open_id = args.owner_open_id or ""
        groups = [g.strip() for g in (args.allowed_groups or "").split(",") if g.strip()]
        workspace = args.workspace or str(Path.home())
        add_dirs = [d.strip() for d in (args.add_dirs or "~/.claude/skills").split(",") if d.strip()]
    else:
        print("Interactive setup for lark-claude-router (no secrets are ever read or stored):")
        if profiles:
            print("Detected lark-channel-bridge profiles:", ", ".join(f"{p['name']} ({p['agentKind']})" for p in profiles))
        profile = _prompt("Bridge profile name", default_profile)
        owner_open_id = _prompt("Your Feishu/Lark owner open_id (e.g. ou_...)", args.owner_open_id or "")
        groups_raw = _prompt("Allowlisted group chat_ids for owner execution (comma-separated, blank for DM-only)", args.allowed_groups or "")
        groups = [g.strip() for g in groups_raw.split(",") if g.strip()]
        workspace = _prompt("Default workspace directory", args.workspace or str(Path.home()))
        add_dirs_raw = _prompt("Extra read-only skill/doc dirs for owner (comma-separated)", args.add_dirs or "~/.claude/skills")
        add_dirs = [d.strip() for d in add_dirs_raw.split(",") if d.strip()]

    raw = {
        "profile": profile,
        "owner_open_id": owner_open_id,
        "allowed_exec_group_ids": groups,
        "default_workspace": workspace,
        "readonly_add_dirs": add_dirs,
        "owner_tools": list(DEFAULT_OWNER_TOOLS),
        "claude_binary": args.claude_binary or default_claude,
        "claude_settings_path": "~/.claude/settings.json",
        "node_binary": args.node_binary or default_node,
        "bridge_binary": args.bridge_binary or default_bridge,
        "lark_channel_home": str(DEFAULT_LARK_HOME),
        "install_dir": str(DEFAULT_INSTALL_DIR),
        "policy_file": str(DEFAULT_INSTALL_DIR / "router_policy.md"),
        "mcp_config_file": "",
        "allowed_mcp_tool_patterns": [],
        "audit_log_path": str(DEFAULT_LARK_HOME / "profiles" / profile / "logs" / "guardrail-audit.jsonl"),
        "extra_env": {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
    }
    normalized = normalize_config(raw)
    write_json_atomic(config_path, normalized, mode=0o600)
    print(f"Wrote user config (0600): {config_path}")
    print("Next steps:")
    print(f"  1. Review/edit {config_path} and customize policy if needed.")
    print(f"  2. Run: lark-claude-router install --config {config_path}")
    print(f"  3. Run: lark-claude-router check --config {config_path}")
    print(f"  4. Run: lark-claude-router switch --config {config_path}")
    return 0


def install_artifacts(cfg, python_executable=None, force_policy=False):
    """Install hardened launcher (0500), runtime.json (0600), and policy (0400)."""
    if not cfg["claude_binary"] or not os.access(cfg["claude_binary"], os.X_OK):
        raise RuntimeError(f"Claude binary not executable: {cfg['claude_binary'] or '(empty)'}")

    install_dir = Path(cfg["install_dir"])
    claude_bin_dir = install_dir / "claude-bin"
    claude_bin_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(install_dir, 0o700)
    os.chmod(claude_bin_dir, 0o700)

    policy_target = Path(cfg["policy_file"])
    policy_target.parent.mkdir(parents=True, exist_ok=True)
    if force_policy or not policy_target.exists():
        if policy_target.exists():
            os.chmod(policy_target, 0o600)
        policy_target.write_text(DEFAULT_POLICY_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(policy_target, 0o400)

    caps = probe_claude_capabilities(cfg["claude_binary"])
    runtime_cfg = dict(cfg)
    runtime_cfg["claude_capabilities"] = caps
    runtime_path = runtime_config_path_for(cfg)
    write_json_atomic(runtime_path, runtime_cfg, mode=0o600)

    py_bin = python_executable or sys.executable
    source = LAUNCHER_SOURCE.read_text(encoding="utf-8")
    lines = source.splitlines()
    if lines and lines[0].startswith("#!"):
        lines[0] = f"#!{py_bin} -IS"
    rendered = "\n".join(lines) + "\n"
    rendered = rendered.replace("__RUNTIME_CONFIG_PATH__", str(runtime_path))

    launcher_target = launcher_path_for(cfg)
    if launcher_target.exists():
        os.chmod(launcher_target, 0o700)
    launcher_target.write_text(rendered, encoding="utf-8")
    os.chmod(launcher_target, 0o500)
    return launcher_target, runtime_path, policy_target


def cmd_install(args):
    cfg = load_user_config(args.config)
    launcher_target, runtime_path, policy_target = install_artifacts(cfg, force_policy=args.force_policy)
    print(f"Installed hardened launcher (0500): {launcher_target}")
    print(f"Installed runtime config   (0600): {runtime_path}")
    print(f"Policy file                (0400): {policy_target}")
    return 0


def run_preflight(cfg, timeout=30):
    """Run a local synthetic zero-tool group prompt through the installed launcher."""
    launcher = launcher_path_for(cfg)
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        print(f"BLOCKED: Launcher not installed at {launcher}. Run `install` first.")
        return False

    context = {
        "chatId": "oc_local_preflight",
        "chatType": "group",
        "senderId": "ou_local_preflight",
        "senderType": "user",
        "source": "im",
    }
    prompt = (
        "<bridge_context>\n"
        + json.dumps(context)
        + "\n</bridge_context>\n<user_input>\n"
        + json.dumps({"text": "Reply only OK. Do not call tools."})
        + "\n</user_input>"
    )
    cwd = cfg["default_workspace"] if Path(cfg["default_workspace"]).is_dir() else str(Path.home())
    proc = subprocess.Popen(
        [str(launcher), "-p", "--verbose", "--output-format", "stream-json", "--no-session-persistence"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=bridge_env(cfg),
        cwd=cwd,
        start_new_session=True,
    )
    timed_out = False
    try:
        out, _err = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            out, _err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, _err = proc.communicate()

    events = []
    for line in out.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    init = next((e for e in events if e.get("subtype") == "init"), None)
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)

    if any(e.get("error_status") == 401 for e in events):
        print("BLOCKED: Standalone Claude authentication returned HTTP 401. Bridge unchanged.")
        return False
    if timed_out or proc.returncode != 0 or not result or result.get("is_error"):
        print("BLOCKED: Claude preflight did not finish successfully. Bridge unchanged.")
        return False
    if not init or init.get("tools") or init.get("mcp_servers") or init.get("permissionMode") != "plan":
        print("BLOCKED: Group zero-tool isolation preflight failed. Bridge unchanged.")
        return False
    if str(result.get("result", "")).strip() != "OK":
        print("BLOCKED: Preflight response mismatch (expected 'OK'). Bridge unchanged.")
        return False
    print("PASS: authenticated zero-tool group preflight.")
    return True


def cmd_check(args):
    cfg = load_user_config(args.config)
    return 0 if run_preflight(cfg, timeout=args.timeout) else 2


def cmd_switch(args):
    cfg = load_user_config(args.config)
    install_artifacts(cfg, force_policy=False)

    bridge_cfg_path = Path(cfg["lark_channel_home"]) / "config.json"
    if not bridge_cfg_path.is_file():
        raise FileNotFoundError(f"lark-channel-bridge config not found: {bridge_cfg_path}")

    profile_name = cfg["profile"]
    plist_file = plist_path_for(profile_name)
    backup_file = backup_path_for(cfg)
    launcher_dir = str(launcher_path_for(cfg).parent)

    data = json.loads(bridge_cfg_path.read_text(encoding="utf-8"))
    if profile_name not in data.get("profiles", {}):
        raise RuntimeError(f"Profile '{profile_name}' not found in {bridge_cfg_path}")

    if not run_preflight(cfg, timeout=args.timeout):
        return 2

    # Re-read after preflight wait to avoid clobbering concurrent bridge changes.
    data = json.loads(bridge_cfg_path.read_text(encoding="utf-8"))
    profile = data["profiles"][profile_name]
    old_path = os.environ.get("PATH", os.defpath)
    if plist_file.is_file():
        old_path = plistlib.loads(plist_file.read_bytes()).get("EnvironmentVariables", {}).get("PATH", old_path)

    if not backup_file.exists():
        snapshot = {
            "agentKind": profile.get("agentKind"),
            "permissions": profile.get("permissions"),
            "workspaces": profile.get("workspaces"),
            "path": old_path,
        }
        write_json_atomic(backup_file, snapshot, mode=0o600)

    clean_base_path = old_path
    prefix = launcher_dir + ":"
    if clean_base_path.startswith(prefix):
        clean_base_path = clean_base_path[len(prefix):]
    new_service_path = prefix + clean_base_path

    try:
        run_bridge(cfg, "stop", path_value=old_path)
        data = json.loads(bridge_cfg_path.read_text(encoding="utf-8"))
        profile = data["profiles"][profile_name]
        profile["agentKind"] = "claude"
        profile["permissions"] = {"defaultAccess": "workspace", "maxAccess": "workspace"}
        profile.setdefault("workspaces", {})["default"] = cfg["default_workspace"]
        write_json_atomic(bridge_cfg_path, data, mode=0o600)

        run_bridge(cfg, "start", path_value=new_service_path)
        if plist_file.is_file():
            persisted = plistlib.loads(plist_file.read_bytes()).get("EnvironmentVariables", {}).get("PATH", "")
            if not persisted.startswith(prefix):
                raise RuntimeError("Hardened launcher PATH was not persisted in LaunchAgent plist")
        run_bridge(cfg, "status", path_value=new_service_path)
        print(f"CUTOVER COMPLETE: profile '{profile_name}' now runs hardened Claude router.")
        return 0
    except Exception:
        print("Cutover failed; attempting rollback...")
        cmd_rollback(args)
        raise


def cmd_rollback(args):
    cfg = load_user_config(args.config)
    backup_file = backup_path_for(cfg)
    if not backup_file.is_file():
        print(f"No rollback backup found at {backup_file}; no change made.")
        return 0
    old = json.loads(backup_file.read_text(encoding="utf-8"))
    bridge_cfg_path = Path(cfg["lark_channel_home"]) / "config.json"

    run_bridge(cfg, "stop", path_value=old["path"])
    data = json.loads(bridge_cfg_path.read_text(encoding="utf-8"))
    profile = data["profiles"][cfg["profile"]]
    if old.get("agentKind") is not None:
        profile["agentKind"] = old["agentKind"]
    if old.get("permissions") is not None:
        profile["permissions"] = old["permissions"]
    if old.get("workspaces") is not None:
        profile["workspaces"] = old["workspaces"]
    write_json_atomic(bridge_cfg_path, data, mode=0o600)
    run_bridge(cfg, "start", path_value=old["path"])
    print(f"ROLLBACK COMPLETE: restored profile '{cfg['profile']}' to agentKind={old.get('agentKind')}.")
    return 0


def cmd_status(args):
    cfg = load_user_config(args.config)
    plist_file = plist_path_for(cfg["profile"])
    launcher_dir = str(launcher_path_for(cfg).parent)
    plist_ok = False
    if plist_file.is_file():
        persisted = plistlib.loads(plist_file.read_bytes()).get("EnvironmentVariables", {}).get("PATH", "")
        plist_ok = persisted.startswith(launcher_dir + ":")
    dash_plist = dashboard_plist_path_for(cfg["profile"])
    mb_plist = menubar_plist_path_for(cfg["profile"])
    print(f"Profile:              {cfg['profile']}")
    print(f"Launcher installed:   {launcher_path_for(cfg).is_file()} ({launcher_path_for(cfg)})")
    print(f"LaunchAgent PATH ok:  {plist_ok}")
    print(f"Run tracking enabled: {cfg.get('run_tracking_enabled', True)} ({cfg['runs_dir']})")
    print(f"Dashboard service:    {dash_plist.is_file()} (http://127.0.0.1:{cfg.get('dashboard_port', DEFAULT_PORT)})")
    print(f"Menu bar monitor:     {mb_plist.is_file()} ({menubar_app_path_for(cfg)})")
    print(f"Rollback backup:      {backup_path_for(cfg).is_file()}")
    run_bridge(cfg, "ps")
    return 0


def cmd_dashboard(args):
    cfg = load_user_config(args.config)
    ctx = DashboardContext.from_config(cfg)
    if args.cli:
        print_cli_status(ctx)
        return 0
    port = args.port or cfg.get("dashboard_port", DEFAULT_PORT)
    return serve_dashboard(ctx, port=port)


def build_dashboard_plist(cfg, config_path, port, python_executable=None):
    """Build macOS LaunchAgent plist dict for the loopback dashboard."""
    label = dashboard_label_for(cfg["profile"])
    py_bin = python_executable or sys.executable
    log_dir = Path(cfg["lark_channel_home"]) / "profiles" / cfg["profile"] / "logs" / "daemon"
    log_dir.mkdir(parents=True, exist_ok=True)
    return {
        "Label": label,
        "ProgramArguments": [
            py_bin,
            "-I",
            str(REPO_ROOT / "bin" / "lark-claude-router"),
            "dashboard",
            "--config",
            str(Path(config_path).expanduser().resolve(strict=False)),
            "--port",
            str(int(port)),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / "dashboard-stdout.log"),
        "StandardErrorPath": str(log_dir / "dashboard-stderr.log"),
    }


def cmd_dashboard_service(args):
    if sys.platform != "darwin":
        print("`dashboard-service` manages macOS LaunchAgents. On other OSes, run `lark-claude-router dashboard` under your own service manager.")
        return 1
    cfg = load_user_config(args.config)
    label = dashboard_label_for(cfg["profile"])
    plist_file = dashboard_plist_path_for(cfg["profile"])
    uid = os.getuid()
    port = args.port or cfg.get("dashboard_port", DEFAULT_PORT)

    if args.action == "install":
        plist_data = build_dashboard_plist(cfg, args.config, port)
        plist_file.parent.mkdir(parents=True, exist_ok=True)
        plist_file.write_bytes(plistlib.dumps(plist_data))
        os.chmod(plist_file, 0o600)
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], stderr=subprocess.DEVNULL)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_file)], check=True)
        print(f"Installed & started LaunchAgent: {label}")
        print(f"Dashboard URL (loopback only):   http://127.0.0.1:{port}")
        return 0

    if args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], stderr=subprocess.DEVNULL)
        if plist_file.exists():
            plist_file.unlink()
        print(f"Uninstalled LaunchAgent: {label}")
        return 0

    proc = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True, text=True)
    print(f"Label:       {label}")
    print(f"Plist:       {plist_file} (exists={plist_file.is_file()})")
    print(f"Loaded:      {proc.returncode == 0}")
    print(f"URL:         http://127.0.0.1:{port}")
    return 0


def build_menubar_info_plist(profile):
    """Build Info.plist dict for the native macOS menu bar app bundle (LSUIElement=True)."""
    return {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleExecutable": "LarkBridgeMonitor",
        "CFBundleIdentifier": menubar_label_for(profile),
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "LarkBridgeMonitor",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": __version__,
        "CFBundleVersion": "1",
        "LSUIElement": True,
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    }


def build_menubar_launchagent_plist(cfg, port):
    """Build macOS LaunchAgent plist dict for the native menu bar app."""
    label = menubar_label_for(cfg["profile"])
    exe = menubar_app_path_for(cfg) / "Contents" / "MacOS" / "LarkBridgeMonitor"
    log_dir = Path(cfg["lark_channel_home"]) / "profiles" / cfg["profile"] / "logs" / "daemon"
    log_dir.mkdir(parents=True, exist_ok=True)
    return {
        "Label": label,
        "ProgramArguments": [
            str(exe),
            "--port",
            str(int(port)),
            "--profile",
            cfg["profile"],
        ],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(log_dir / "menubar-stdout.log"),
        "StandardErrorPath": str(log_dir / "menubar-stderr.log"),
    }


def cmd_menubar(args):
    if sys.platform != "darwin":
        print("`menubar` is macOS-only (requires AppKit & swiftc). Use `lark-claude-router dashboard` on other OSes.")
        return 1
    cfg = load_user_config(args.config)
    label = menubar_label_for(cfg["profile"])
    plist_file = menubar_plist_path_for(cfg["profile"])
    app_dir = menubar_app_path_for(cfg)
    exe_path = app_dir / "Contents" / "MacOS" / "LarkBridgeMonitor"
    uid = os.getuid()
    port = args.port or cfg.get("dashboard_port", DEFAULT_PORT)

    if args.action == "install":
        swiftc = shutil.which("swiftc")
        if not swiftc:
            print("`swiftc` not found. Install Xcode Command Line Tools first (`xcode-select --install`).")
            return 1
        if not MENUBAR_SWIFT_SOURCE.is_file():
            print(f"Menu bar Swift source missing: {MENUBAR_SWIFT_SOURCE}")
            return 1

        # Ensure loopback dashboard LaunchAgent is installed so the menu bar app has a live data source.
        if not args.no_dashboard_service and not dashboard_plist_path_for(cfg["profile"]).is_file():
            dash_ns = argparse.Namespace(action="install", config=args.config, port=port)
            cmd_dashboard_service(dash_ns)

        (app_dir / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
        (app_dir / "Contents" / "Resources").mkdir(parents=True, exist_ok=True)
        os.chmod(Path(cfg["install_dir"]), 0o700)
        (app_dir / "Contents" / "Info.plist").write_bytes(plistlib.dumps(build_menubar_info_plist(cfg["profile"])))

        print(f"Compiling native menu bar app via {swiftc}...")
        subprocess.run(
            [
                swiftc,
                "-O",
                "-swift-version",
                "5",
                "-framework",
                "AppKit",
                "-framework",
                "UserNotifications",
                str(MENUBAR_SWIFT_SOURCE),
                "-o",
                str(exe_path),
            ],
            check=True,
        )
        os.chmod(exe_path, 0o700)
        codesign = shutil.which("codesign")
        if codesign:
            subprocess.run([codesign, "--force", "--sign", "-", str(app_dir)], check=True)

        plist_data = build_menubar_launchagent_plist(cfg, port)
        plist_file.parent.mkdir(parents=True, exist_ok=True)
        plist_file.write_bytes(plistlib.dumps(plist_data))
        os.chmod(plist_file, 0o600)
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], stderr=subprocess.DEVNULL)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_file)], check=True)
        print(f"Installed & started macOS menu bar monitor: {label}")
        print(f"App bundle: {app_dir}")
        print(f"Data source (loopback only): http://127.0.0.1:{port}")
        return 0

    if args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], stderr=subprocess.DEVNULL)
        if plist_file.exists():
            plist_file.unlink()
        if app_dir.exists():
            shutil.rmtree(app_dir)
        print(f"Uninstalled macOS menu bar monitor: {label}")
        return 0

    proc = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True, text=True)
    print(f"Label:       {label}")
    print(f"App bundle:  {app_dir} (exists={exe_path.is_file()})")
    print(f"Plist:       {plist_file} (exists={plist_file.is_file()})")
    print(f"Loaded:      {proc.returncode == 0}")
    print(f"Data source: http://127.0.0.1:{port}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="lark-claude-router",
        description="Hardened Claude Code multi-agent orchestrator & guardrail for lark-channel-bridge.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="One-stop guided setup: install bridge if needed, pair bot, init, check, switch")
    p_setup.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Router config path")
    p_setup.add_argument("--reconfigure", action="store_true", help="Recreate local config even if it already exists")
    p_setup.add_argument("--yes", action="store_true", help="Auto-confirm install/switch prompts")
    p_setup.add_argument("--dry-run", action="store_true", help="Inspect setup steps without modifying anything")
    p_setup.add_argument("--profile", default="", help="Preferred bridge profile name")
    p_setup.add_argument("--owner-open-id", default="", help="Pre-fill your Feishu/Lark open_id")
    p_setup.add_argument("--allowed-groups", default="", help="Pre-fill comma-separated allowlisted group chat_ids")
    p_setup.add_argument("--workspace", default="", help="Pre-fill default workspace directory")
    p_setup.add_argument("--add-dirs", default="", help="Pre-fill comma-separated read-only extra dirs")
    p_setup.add_argument("--timeout", type=int, default=30, help="Preflight timeout in seconds")
    p_setup.set_defaults(func=cmd_setup)

    p_doc = sub.add_parser("doctor", help="Check local Node, Claude CLI, and lark-channel-bridge prerequisites")
    p_doc.set_defaults(func=cmd_doctor)

    p_init = sub.add_parser("init", help="Create your local 0600 router config interactively or via flags")
    p_init.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Config output path")
    p_init.add_argument("--non-interactive", action="store_true", help="Do not prompt; use flags/defaults")
    p_init.add_argument("--profile", default="", help="lark-channel-bridge profile name")
    p_init.add_argument("--owner-open-id", default="", help="Your Feishu/Lark open_id (ou_...)")
    p_init.add_argument("--allowed-groups", default="", help="Comma-separated allowlisted group chat_ids")
    p_init.add_argument("--workspace", default="", help="Default workspace directory")
    p_init.add_argument("--add-dirs", default="", help="Comma-separated read-only extra dirs for owner")
    p_init.add_argument("--claude-binary", default="", help="Override detected Claude CLI path")
    p_init.add_argument("--node-binary", default="", help="Override detected Node.js (>=20.12) path")
    p_init.add_argument("--bridge-binary", default="", help="Override detected lark-channel-bridge path")
    p_init.set_defaults(func=cmd_init)

    p_inst = sub.add_parser("install", help="Install hardened 0500 launcher, 0600 runtime config, and 0400 policy")
    p_inst.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_inst.add_argument("--force-policy", action="store_true", help="Overwrite existing router_policy.md")
    p_inst.set_defaults(func=cmd_install)

    p_chk = sub.add_parser("check", help="Run local zero-tool group preflight without modifying the bridge")
    p_chk.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_chk.add_argument("--timeout", type=int, default=30)
    p_chk.set_defaults(func=cmd_check)

    p_sw = sub.add_parser("switch", help="Preflight-gated cutover of lark-channel-bridge profile to hardened Claude")
    p_sw.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_sw.add_argument("--timeout", type=int, default=30)
    p_sw.set_defaults(func=cmd_switch)

    p_rb = sub.add_parser("rollback", help="Restore original bridge agentKind, workspace, permissions, and PATH")
    p_rb.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_rb.set_defaults(func=cmd_rollback)

    p_st = sub.add_parser("status", help="Inspect installed launcher, LaunchAgent PATH, and running bots")
    p_st.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_st.set_defaults(func=cmd_status)

    p_dash = sub.add_parser("dashboard", help="Run loopback Web task monitor (127.0.0.1) or print CLI summary")
    p_dash.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_dash.add_argument("--port", type=int, default=0, help="Loopback HTTP port (default: config dashboard_port or 8788)")
    p_dash.add_argument("--cli", action="store_true", help="Print recent task summary to terminal and exit")
    p_dash.set_defaults(func=cmd_dashboard)

    p_dsvc = sub.add_parser("dashboard-service", help="Install/uninstall/check macOS LaunchAgent for the loopback dashboard")
    p_dsvc.add_argument("action", choices=["install", "uninstall", "status"])
    p_dsvc.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_dsvc.add_argument("--port", type=int, default=0, help="Loopback HTTP port (default: config dashboard_port or 8788)")
    p_dsvc.set_defaults(func=cmd_dashboard_service)

    p_mb = sub.add_parser("menubar", help="Compile & install/uninstall/check native macOS menu bar monitor + notifications")
    p_mb.add_argument("action", choices=["install", "uninstall", "status"])
    p_mb.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    p_mb.add_argument("--port", type=int, default=0, help="Loopback HTTP port (default: config dashboard_port or 8788)")
    p_mb.add_argument("--no-dashboard-service", action="store_true", help="Do not auto-install dashboard LaunchAgent")
    p_mb.set_defaults(func=cmd_menubar)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
