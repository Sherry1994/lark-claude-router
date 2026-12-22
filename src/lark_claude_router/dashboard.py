"""Zero-dependency local loopback task monitor dashboard & CLI for lark-claude-router.

Binds strictly to 127.0.0.1 (never exposed to LAN/WAN). Merges real-time
sanitized `runs/<run_id>.json` state from the streaming launcher with today's
`bridge-YYYYMMDD.jsonl` events and live `/bin/ps` process trees.
"""
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import urllib.parse

HOST = "127.0.0.1"
DEFAULT_PORT = 8788


class DashboardContext:
    def __init__(self, profile, lark_home, runs_dir=None, chat_labels=None):
        self.profile = str(profile)
        self.lark_home = Path(lark_home).expanduser()
        profile_dir = self.lark_home / "profiles" / self.profile
        self.runs_dir = Path(runs_dir).expanduser() if runs_dir else (profile_dir / "runs")
        self.logs_dir = profile_dir / "logs"
        self.chat_labels = dict(chat_labels) if isinstance(chat_labels, dict) else {}

    @classmethod
    def from_config(cls, cfg):
        return cls(
            profile=cfg["profile"],
            lark_home=cfg["lark_channel_home"],
            runs_dir=cfg.get("runs_dir"),
            chat_labels=cfg.get("chat_labels"),
        )


def _parse_iso_ts(value):
    if not value:
        return None
    try:
        s = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_today_local(iso_str):
    dt = _parse_iso_ts(iso_str)
    if not dt:
        return False
    return dt.astimezone().date() == datetime.now().astimezone().date()


def snapshot_processes():
    """Return {pid: {pid, ppid, etime, comm, args}} using /bin/ps."""
    procs = {}
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-ax", "-o", "pid=,ppid=,etime=,comm=,args="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        return procs
    for line in out.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        etime = parts[2]
        comm = Path(parts[3]).name
        args = parts[4] if len(parts) > 4 else comm
        procs[pid] = {"pid": pid, "ppid": ppid, "etime": etime, "comm": comm, "args": args}
    return procs


def find_descendants(procs, root_pid):
    if not root_pid or root_pid not in procs:
        return []
    children_map = {}
    for p in procs.values():
        children_map.setdefault(p["ppid"], []).append(p["pid"])
    result = []
    queue = list(children_map.get(root_pid, []))
    seen = {root_pid}
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        info = procs.get(pid)
        if info:
            low = info["args"].lower()
            tag = None
            for cand in ("codex", "agy", "lark-cli", "ego-browser", "playwright", "node", "python"):
                if cand in low:
                    tag = cand
                    break
            result.append({
                "pid": pid,
                "comm": info["comm"],
                "etime": info["etime"],
                "tag": tag,
                "args": info["args"][:140],
            })
        queue.extend(children_map.get(pid, []))
    return result


def detect_bridge_daemon(procs, profile):
    marker = f"--profile {profile}"
    for p in procs.values():
        args = p["args"]
        if "lark-channel-bridge" in args and (marker in args or f"--profile={profile}" in args):
            return {"online": True, "pid": p["pid"], "etime": p["etime"]}
    return {"online": False, "pid": None, "etime": None}


def load_tracked_runs(ctx, procs, limit=100):
    runs = []
    seen_pids = set()
    if ctx.runs_dir.is_dir():
        files = sorted(ctx.runs_dir.glob("*.json"), reverse=True)[:limit]
        for f in files:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict) or not data.get("run_id"):
                continue
            pid = data.get("pid")
            if pid:
                seen_pids.add(pid)
            wpid = data.get("wrapper_pid")
            if wpid:
                seen_pids.add(wpid)
            data["source"] = "tracker"
            if data.get("status") == "running":
                alive = bool(pid and pid in procs)
                data["process_alive"] = alive
                data["child_processes"] = find_descendants(procs, pid) if alive else []
                if not alive:
                    data["status"] = "killed"
                    data["current_step"] = "Process ended unexpectedly"
                else:
                    dt = _parse_iso_ts(data.get("started_at"))
                    if dt:
                        data["duration_ms"] = int(
                            (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() * 1000
                        )
            else:
                data["process_alive"] = False
                data["child_processes"] = []
            runs.append(data)
    return runs, seen_pids


def load_bridge_log_runs(ctx, procs, seen_pids, today_str=None):
    """Parse today's bridge-YYYYMMDD.jsonl for runs not already tracked in runs/."""
    today = today_str or datetime.now().strftime("%Y%m%d")
    log_path = ctx.logs_dir / f"bridge-{today}.jsonl"
    if not log_path.is_file():
        return []
    by_trace = {}
    try:
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                o = json.loads(line)
            except Exception:
                continue
            tid = o.get("traceId")
            if not tid:
                continue
            ev = o.get("event")
            chat_id = str(o.get("chatId") or "")
            rec = by_trace.setdefault(tid, {
                "run_id": f"bridge-{tid}",
                "source": "bridge_log",
                "status": "running",
                "started_at": o.get("ts"),
                "updated_at": o.get("ts"),
                "finished_at": None,
                "duration_ms": 0,
                "pid": None,
                "profile": ctx.profile,
                "agent": "claude",
                "policy_tier": "unknown",
                "effective_mode": "-",
                "local_tools": True,
                "chat_id": chat_id,
                "chat_type": "unknown",
                "chat_label": ctx.chat_labels.get(chat_id, chat_id or "Unknown Chat"),
                "sender_id": "",
                "is_resume": False,
                "cwd": "",
                "model": None,
                "prompt_preview": "(Legacy bridge log summary)",
                "current_step": "Running…",
                "tool_count": 0,
                "workers_used": ["claude"],
                "steps": [],
                "last_message_preview": "",
                "result_preview": "",
                "usage": None,
                "exit_code": None,
                "error": None,
                "process_alive": False,
                "child_processes": [],
            })
            rec["updated_at"] = o.get("ts") or rec["updated_at"]
            if chat_id and not rec["chat_id"]:
                rec["chat_id"] = chat_id
                rec["chat_label"] = ctx.chat_labels.get(chat_id, chat_id)
            if ev == "spawn":
                rec["pid"] = o.get("pid")
                rec["is_resume"] = bool(o.get("hasSession"))
                rec["current_step"] = f"Spawned PID {o.get('pid')}"
            elif ev == "model":
                rec["model"] = o.get("actual") or o.get("requested")
            elif ev == "tool-in-flight":
                rec["tool_count"] += 1
                tname = str(o.get("tool") or "Tool")
                rec["current_step"] = f"Running {tname} (#{rec['tool_count']})"
                if len(rec["steps"]) < 120:
                    rec["steps"].append({
                        "seq": len(rec["steps"]) + 1,
                        "type": "tool",
                        "name": tname,
                        "worker": None,
                        "summary": "bridge log event",
                        "status": "done",
                        "started_at": o.get("ts"),
                        "finished_at": o.get("ts"),
                        "duration_ms": None,
                        "is_error": False,
                        "output_preview": "",
                    })
            elif ev == "final":
                rec["status"] = "killed" if o.get("interrupted") else "done"
                rec["finished_at"] = o.get("ts")
                rec["current_step"] = "Interrupted" if o.get("interrupted") else "Done"
            elif ev == "exit":
                code = o.get("code")
                rec["exit_code"] = code
                rec["finished_at"] = o.get("ts")
                if code == 0 and rec["status"] != "killed":
                    rec["status"] = "done"
                    rec["current_step"] = "Done"
                elif rec["status"] != "done":
                    rec["status"] = "error" if code not in (0, None) else "killed"
                    rec["current_step"] = f"Exit (code={code})"
    except Exception:
        return []

    out = []
    for rec in by_trace.values():
        pid = rec.get("pid")
        # Ignore bridge debounce traces that never spawned an agent process or duplicate tracked runs.
        if not pid or pid in seen_pids:
            continue
        dt_start = _parse_iso_ts(rec.get("started_at"))
        dt_end = _parse_iso_ts(rec.get("finished_at") or rec.get("updated_at"))
        if rec["status"] == "running":
            alive = bool(pid and pid in procs)
            rec["process_alive"] = alive
            rec["child_processes"] = find_descendants(procs, pid) if alive else []
            if alive and dt_start:
                rec["duration_ms"] = int(
                    (datetime.now(timezone.utc) - dt_start.astimezone(timezone.utc)).total_seconds() * 1000
                )
            elif not alive:
                rec["status"] = "done" if rec.get("exit_code") == 0 else "killed"
                rec["current_step"] = "Process exited"
                if dt_start and dt_end:
                    rec["duration_ms"] = max(0, int((dt_end - dt_start).total_seconds() * 1000))
        elif dt_start and dt_end:
            rec["duration_ms"] = max(0, int((dt_end - dt_start).total_seconds() * 1000))
        out.append(rec)
    return out


def build_overview(ctx, procs=None):
    procs = snapshot_processes() if procs is None else procs
    daemon = detect_bridge_daemon(procs, ctx.profile)
    tracked, seen_pids = load_tracked_runs(ctx, procs)
    legacy = load_bridge_log_runs(ctx, procs, seen_pids)
    all_runs = tracked + legacy
    all_runs.sort(
        key=lambda r: (_parse_iso_ts(r.get("started_at")).timestamp() if _parse_iso_ts(r.get("started_at")) else 0.0),
        reverse=True,
    )

    today_runs = [r for r in all_runs if _is_today_local(r.get("started_at"))]
    stats = {
        "running": sum(1 for r in all_runs if r.get("status") == "running"),
        "today_total": len(today_runs),
        "today_done": sum(1 for r in today_runs if r.get("status") == "done"),
        "today_error": sum(1 for r in today_runs if r.get("status") in ("error", "killed")),
    }

    compact_runs = []
    for r in all_runs[:80]:
        item = dict(r)
        item["recent_steps"] = (item.get("steps") or [])[-6:] if item.get("status") == "running" else []
        item["step_count"] = len(item.get("steps") or [])
        item.pop("steps", None)
        compact_runs.append(item)

    return {
        "profile": ctx.profile,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "daemon": daemon,
        "stats": stats,
        "runs": compact_runs,
    }


def get_run_detail(ctx, run_id, procs=None):
    procs = snapshot_processes() if procs is None else procs
    if run_id.startswith("bridge-"):
        _tracked, seen_pids = load_tracked_runs(ctx, procs)
        for r in load_bridge_log_runs(ctx, procs, seen_pids):
            if r["run_id"] == run_id:
                return r
        return None
    if not re.fullmatch(r"[0-9A-Za-z_-]{4,64}", run_id):
        return None
    target = ctx.runs_dir / f"{run_id}.json"
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None
    pid = data.get("pid")
    data["source"] = "tracker"
    if data.get("status") == "running":
        alive = bool(pid and pid in procs)
        data["process_alive"] = alive
        data["child_processes"] = find_descendants(procs, pid) if alive else []
        if alive:
            dt = _parse_iso_ts(data.get("started_at"))
            if dt:
                data["duration_ms"] = int(
                    (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() * 1000
                )
        else:
            data["status"] = "killed"
            data["current_step"] = "Process ended unexpectedly"
    else:
        data["process_alive"] = False
        data["child_processes"] = []
    return data


HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%23165dff'/%3E%3Ccircle cx='16' cy='16' r='6' fill='%23fff'/%3E%3C/svg%3E" />
<title>lark-claude-router · Task Monitor</title>
<style>
  :root {
    --primary: #165dff;
    --primary-bg: #eef4ff;
    --bg: #f5f7fa;
    --card: #ffffff;
    --border: #e5e7eb;
    --text: #1d2129;
    --text-2: #4e5969;
    --text-3: #86909c;
    --green: #00b42a;
    --green-bg: #e8ffea;
    --orange: #ff7d00;
    --red: #f53f3f;
    --red-bg: #ffece8;
    --radius: 8px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "SF Pro Text", "Segoe UI", sans-serif;
    font-size: 13px; line-height: 1.5;
  }
  header {
    background: var(--card); border-bottom: 1px solid var(--border); padding: 12px 20px;
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    position: sticky; top: 0; z-index: 20;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 600; }
  .brand .sub { color: var(--text-3); font-size: 12px; }
  .header-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 500;
    border: 1px solid var(--border); background: #fff;
  }
  .pill.online { background: var(--green-bg); color: #007e1c; border-color: #aff0b5; }
  .pill.offline { background: var(--red-bg); color: #cb2634; border-color: #fdcdc5; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
  .dot.pulse { animation: pulse 1.4s infinite; }
  @keyframes pulse { 0%,100% { opacity: 1; transform: scale(1); } 50% { opacity: .4; transform: scale(1.25); } }
  button {
    cursor: pointer; border: 1px solid var(--border); background: #fff; color: var(--text);
    padding: 5px 11px; border-radius: 6px; font-size: 12px; font-weight: 500;
  }
  button:hover { border-color: var(--primary); color: var(--primary); }
  button.active { background: var(--primary); border-color: var(--primary); color: #fff; }
  main { max-width: 1440px; margin: 0 auto; padding: 16px 20px 28px; }
  .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
  .kpi { background: var(--card); border: 1px solid var(--border); border-radius: var(--radius); padding: 14px 16px; }
  .kpi .label { color: var(--text-3); font-size: 12px; }
  .kpi .val { font-size: 26px; font-weight: 600; margin-top: 4px; font-variant-numeric: tabular-nums; }
  .kpi.running .val { color: var(--primary); }
  .kpi.done .val { color: var(--green); }
  .kpi.err .val { color: var(--red); }
  .section-title { font-size: 13px; font-weight: 600; color: var(--text-2); margin: 0 0 10px; display: flex; align-items: center; gap: 8px; }
  #running-section { margin-bottom: 16px; }
  .running-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 12px; }
  .run-card {
    background: var(--card); border: 1px solid #bcd0ff; border-left: 4px solid var(--primary);
    border-radius: var(--radius); padding: 14px 16px; cursor: pointer;
    box-shadow: 0 1px 3px rgba(22, 93, 255, .06);
  }
  .run-card:hover { border-color: var(--primary); }
  .run-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
  .run-title { font-weight: 600; font-size: 13px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .timer { font-variant-numeric: tabular-nums; font-weight: 600; color: var(--primary); font-size: 13px; }
  .prompt-text { color: var(--text-2); font-size: 12px; margin-bottom: 8px; word-break: break-word; }
  .current-step-box { background: var(--primary-bg); color: #0e42d2; border-radius: 6px; padding: 7px 10px; font-size: 12px; font-weight: 500; margin-bottom: 8px; word-break: break-word; }
  .chip-row { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 6px; }
  .chip { display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 4px; font-size: 11px; background: #f2f3f5; color: var(--text-2); }
  .chip.worker { background: #ede9fe; color: #5b21b6; font-weight: 500; }
  .chip.proc { background: #e8ffea; color: #007e1c; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .chip.tier-owner { background: var(--primary-bg); color: #0e42d2; }
  .chip.tier-guest { background: #f2f3f5; color: var(--text-3); }
  .chip.status-running { background: var(--primary-bg); color: var(--primary); font-weight: 600; }
  .chip.status-done { background: var(--green-bg); color: #007e1c; font-weight: 600; }
  .chip.status-error, .chip.status-killed { background: var(--red-bg); color: #cb2634; font-weight: 600; }
  .workspace { display: grid; grid-template-columns: minmax(420px, 1.05fr) minmax(460px, 1.25fr); gap: 14px; align-items: start; }
  @media (max-width: 1024px) { .kpi-grid { grid-template-columns: repeat(2, 1fr); } .workspace { grid-template-columns: 1fr; } }
  .panel { background: var(--card); border: 1px solid var(--border); border-radius: var(--radius); overflow: hidden; }
  .panel-head { padding: 10px 14px; border-bottom: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .tabs { display: flex; gap: 4px; flex-wrap: wrap; }
  .tab { padding: 4px 9px; border-radius: 5px; font-size: 12px; border: none; background: transparent; color: var(--text-2); }
  .tab:hover { background: #f2f3f5; color: var(--text); }
  .tab.active { background: var(--primary-bg); color: var(--primary); font-weight: 600; }
  .search { border: 1px solid var(--border); border-radius: 6px; padding: 4px 9px; font-size: 12px; width: 170px; }
  .run-list { max-height: 68vh; overflow-y: auto; }
  .run-row { padding: 10px 14px; border-bottom: 1px solid #f0f2f5; cursor: pointer; transition: background .12s; }
  .run-row:hover { background: #fafbfd; }
  .run-row.selected { background: var(--primary-bg); }
  .run-row-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .run-row-meta { color: var(--text-3); font-size: 11px; margin-top: 3px; display: flex; gap: 10px; flex-wrap: wrap; }
  .run-row-prompt { color: var(--text-2); font-size: 12px; margin-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .detail-body { padding: 14px 16px; max-height: 68vh; overflow-y: auto; }
  .meta-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 12px; background: #f9fafb; border: 1px solid #eef0f3; border-radius: 6px; padding: 10px 12px; margin-bottom: 12px; font-size: 12px; }
  .meta-k { color: var(--text-3); font-size: 11px; }
  .meta-v { color: var(--text); font-weight: 500; word-break: break-all; }
  .box { border: 1px solid #eef0f3; border-radius: 6px; padding: 9px 11px; margin-bottom: 12px; background: #fff; font-size: 12px; white-space: pre-wrap; word-break: break-word; }
  .box.err { border-color: #fdcdc5; background: var(--red-bg); color: #a11a26; }
  .timeline { display: flex; flex-direction: column; gap: 7px; }
  .step { border: 1px solid #eef0f3; border-radius: 6px; padding: 8px 10px; background: #fff; }
  .step.running { border-color: #94bfff; background: #f7faff; }
  .step.stage { border-left: 3px solid var(--orange); background: #fffdf8; }
  .step.error { border-color: #fdcdc5; background: #fffafa; }
  .step-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .step-name { font-weight: 600; font-size: 12px; display: flex; align-items: center; gap: 6px; }
  .step-time { color: var(--text-3); font-size: 11px; font-variant-numeric: tabular-nums; }
  .step-summary { color: var(--text-2); font-size: 12px; margin-top: 4px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; word-break: break-all; }
  .step-out { color: var(--text-3); font-size: 11px; margin-top: 4px; padding-top: 4px; border-top: 1px dashed #eef0f3; word-break: break-word; }
  .empty { padding: 36px 16px; text-align: center; color: var(--text-3); }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>lark-claude-router 任务监控看板</h1>
    <span id="brand-sub" class="sub">Claude Code Orchestrator · 127.0.0.1 loopback only</span>
  </div>
  <div class="header-right">
    <span id="daemon-pill" class="pill"><span class="dot"></span><span>检查中…</span></span>
    <span id="updated-at" class="sub"></span>
    <button id="toggle-auto" class="active">2s 自动刷新：开</button>
    <button id="btn-refresh">立即刷新</button>
  </div>
</header>
<main>
  <div class="kpi-grid">
    <div class="kpi running"><div class="label">运行中任务</div><div class="val" id="kpi-running">0</div></div>
    <div class="kpi"><div class="label">今日下发任务</div><div class="val" id="kpi-today">0</div></div>
    <div class="kpi done"><div class="label">今日已完成</div><div class="val" id="kpi-done">0</div></div>
    <div class="kpi err"><div class="label">今日异常 / 中断</div><div class="val" id="kpi-err">0</div></div>
  </div>
  <section id="running-section" style="display:none;">
    <h2 class="section-title"><span class="dot pulse" style="color:var(--primary)"></span>正在执行中的任务（实时）</h2>
    <div id="running-grid" class="running-grid"></div>
  </section>
  <div class="workspace">
    <section class="panel">
      <div class="panel-head">
        <div class="tabs" id="filter-tabs">
          <button class="tab active" data-filter="all">全部</button>
          <button class="tab" data-filter="running">运行中</button>
          <button class="tab" data-filter="group">群聊</button>
          <button class="tab" data-filter="p2p">私聊</button>
          <button class="tab" data-filter="error">异常</button>
        </div>
        <input id="search-input" class="search" type="search" placeholder="筛选会话 / 指令 / 模型…" />
      </div>
      <div id="run-list" class="run-list"><div class="empty">加载中…</div></div>
    </section>
    <section class="panel">
      <div class="panel-head">
        <strong id="detail-title">任务执行详情</strong>
        <span id="detail-sub" class="sub">点击左侧任意任务查看完整步骤时间线</span>
      </div>
      <div id="detail-body" class="detail-body"><div class="empty">请选择一条任务记录</div></div>
    </section>
  </div>
</main>
<script>
const state = { overview: null, selectedId: null, selectedDetail: null, filter: 'all', query: '', autoRefresh: true };
function fmtDur(ms) {
  if (ms == null || ms < 0) return '-';
  if (ms < 1000) return ms + 'ms';
  const s = Math.floor(ms / 1000);
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return m + 'm ' + String(rem).padStart(2, '0') + 's';
  return Math.floor(m / 60) + 'h ' + String(m % 60).padStart(2, '0') + 'm';
}
function fmtTime(iso) { if (!iso) return '-'; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleTimeString('zh-CN', { hour12: false }); }
function fmtDateTime(iso) { if (!iso) return '-'; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleString('zh-CN', { hour12: false }); }
function statusLabel(st) { return ({ running: '运行中', done: '已完成', error: '失败', killed: '已中断', interrupted: '中断' }[st]) || st; }
function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined && text !== null) n.textContent = String(text); return n; }

function renderDaemon(d) {
  const pill = document.getElementById('daemon-pill');
  pill.innerHTML = '';
  pill.className = 'pill ' + (d && d.online ? 'online' : 'offline');
  pill.appendChild(el('span', 'dot' + (d && d.online ? ' pulse' : '')));
  pill.appendChild(el('span', '', d && d.online ? `Bot 在线 · PID ${d.pid} (${d.etime})` : 'Bot 未运行'));
}
function renderRunning(runs) {
  const sec = document.getElementById('running-section');
  const grid = document.getElementById('running-grid');
  const running = runs.filter(r => r.status === 'running');
  if (!running.length) { sec.style.display = 'none'; grid.innerHTML = ''; return; }
  sec.style.display = 'block'; grid.innerHTML = '';
  for (const r of running) {
    const card = el('div', 'run-card');
    card.onclick = () => selectRun(r.run_id);
    const head = el('div', 'run-head');
    const title = el('div', 'run-title');
    title.appendChild(el('span', '', r.chat_label || r.chat_id));
    title.appendChild(el('span', 'chip ' + (r.local_tools ? 'tier-owner' : 'tier-guest'), r.policy_tier));
    head.appendChild(title);
    head.appendChild(el('span', 'timer', '⏱ ' + fmtDur(r.duration_ms)));
    card.appendChild(head);
    if (r.prompt_preview) card.appendChild(el('div', 'prompt-text', r.prompt_preview));
    card.appendChild(el('div', 'current-step-box', r.current_step || '执行中…'));
    const chips = el('div', 'chip-row');
    chips.appendChild(el('span', 'chip', `PID ${r.pid || '-'}`));
    chips.appendChild(el('span', 'chip', `工具调用 ${r.tool_count || 0} 次`));
    for (const w of (r.workers_used || [])) chips.appendChild(el('span', 'chip worker', w.toUpperCase()));
    for (const cp of (r.child_processes || []).slice(0, 5)) chips.appendChild(el('span', 'chip proc', `↳ ${cp.tag || cp.comm} (${cp.etime})`));
    card.appendChild(chips);
    grid.appendChild(card);
  }
}
function renderList(runs) {
  const container = document.getElementById('run-list');
  const q = state.query.trim().toLowerCase();
  const filtered = runs.filter(r => {
    if (state.filter === 'running' && r.status !== 'running') return false;
    if (state.filter === 'group' && r.chat_type !== 'group') return false;
    if (state.filter === 'p2p' && r.chat_type !== 'p2p') return false;
    if (state.filter === 'error' && !['error', 'killed'].includes(r.status)) return false;
    if (q) {
      const hay = `${r.chat_label} ${r.chat_id} ${r.prompt_preview} ${r.current_step} ${r.model} ${(r.workers_used||[]).join(' ')}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
  if (!filtered.length) {
    container.innerHTML = '<div class="empty">暂无符合条件的任务记录</div>';
    if (state.selectedId) { state.selectedId = null; state.selectedDetail = null; renderDetail(null); }
    return;
  }
  if (!filtered.some(r => r.run_id === state.selectedId)) {
    state.selectedId = filtered[0].run_id;
    selectRun(state.selectedId);
    return;
  }
  container.innerHTML = '';
  for (const r of filtered) {
    const row = el('div', 'run-row' + (r.run_id === state.selectedId ? ' selected' : ''));
    row.onclick = () => selectRun(r.run_id);
    const top = el('div', 'run-row-top');
    const left = el('div', 'run-title');
    left.appendChild(el('span', 'chip status-' + r.status, statusLabel(r.status)));
    left.appendChild(el('span', '', r.chat_label || r.chat_id));
    top.appendChild(left);
    top.appendChild(el('span', 'step-time', `${fmtTime(r.started_at)} · ${fmtDur(r.duration_ms)}`));
    row.appendChild(top);
    row.appendChild(el('div', 'run-row-prompt', r.prompt_preview || r.current_step || '(无指令摘要)'));
    const meta = el('div', 'run-row-meta');
    meta.appendChild(el('span', '', `档位: ${r.policy_tier}`));
    meta.appendChild(el('span', '', `工具: ${r.tool_count || 0}`));
    if (r.workers_used && r.workers_used.length > 1) meta.appendChild(el('span', '', `参与: ${r.workers_used.join(' + ')}`));
    if (r.source === 'bridge_log') meta.appendChild(el('span', '', '来源: 桥接旧日志'));
    row.appendChild(meta);
    container.appendChild(row);
  }
}
function renderDetail(r) {
  const title = document.getElementById('detail-title');
  const sub = document.getElementById('detail-sub');
  const body = document.getElementById('detail-body');
  if (!r) {
    title.textContent = '任务执行详情';
    sub.textContent = '点击左侧任意任务查看完整步骤时间线';
    body.innerHTML = '<div class="empty">请选择一条任务记录</div>';
    return;
  }
  title.textContent = `${r.chat_label || r.chat_id} · ${statusLabel(r.status)}`;
  sub.textContent = `Run ID: ${r.run_id}`;
  body.innerHTML = '';
  const grid = el('div', 'meta-grid');
  for (const [k, v] of [
    ['开始时间', fmtDateTime(r.started_at)],
    ['总耗时', fmtDur(r.duration_ms)],
    ['权限档位 / 模式', `${r.policy_tier} / ${r.effective_mode}`],
    ['模型 / PID', `${r.model || '-'} / PID ${r.pid || '-'}`],
    ['参与执行方', (r.workers_used || ['claude']).join(' → ')],
    ['工具调用次数', String(r.tool_count || 0)],
  ]) {
    const cell = el('div'); cell.appendChild(el('div', 'meta-k', k)); cell.appendChild(el('div', 'meta-v', v)); grid.appendChild(cell);
  }
  body.appendChild(grid);
  if (r.child_processes && r.child_processes.length) {
    body.appendChild(el('div', 'section-title', '活跃子进程树（实时）'));
    const row = el('div', 'chip-row');
    for (const cp of r.child_processes) row.appendChild(el('span', 'chip proc', `PID ${cp.pid} · ${cp.comm} (${cp.etime}) · ${cp.args}`));
    body.appendChild(row);
  }
  if (r.prompt_preview) { body.appendChild(el('div', 'section-title', '下发任务摘要')); body.appendChild(el('div', 'box', r.prompt_preview)); }
  if (r.error) { body.appendChild(el('div', 'section-title', '异常信息')); body.appendChild(el('div', 'box err', r.error)); }
  if (r.result_preview || r.last_message_preview) {
    body.appendChild(el('div', 'section-title', r.status === 'running' ? '最新输出预览' : '最终回复摘要'));
    body.appendChild(el('div', 'box', r.result_preview || r.last_message_preview));
  }
  const steps = r.steps || [];
  body.appendChild(el('div', 'section-title', `执行步骤时间线（共 ${steps.length} 步）`));
  if (!steps.length) { body.appendChild(el('div', 'empty', '本轮未调用本地工具（纯问答或尚在分析阶段）')); return; }
  const tl = el('div', 'timeline');
  for (const s of steps) {
    const cls = ['step'];
    if (s.type === 'stage') cls.push('stage');
    if (s.status === 'running') cls.push('running');
    if (s.is_error || s.status === 'error') cls.push('error');
    const node = el('div', cls.join(' '));
    const sh = el('div', 'step-head');
    const nm = el('div', 'step-name');
    nm.appendChild(el('span', 'chip', `#${s.seq}`));
    if (s.worker) nm.appendChild(el('span', 'chip worker', s.worker.toUpperCase()));
    nm.appendChild(el('span', '', s.type === 'stage' ? '阶段播报' : s.name));
    nm.appendChild(el('span', 'chip status-' + (s.status || 'done'), statusLabel(s.status || 'done')));
    sh.appendChild(nm);
    sh.appendChild(el('span', 'step-time', `${fmtTime(s.started_at)} · ${fmtDur(s.duration_ms)}`));
    node.appendChild(sh);
    if (s.summary) node.appendChild(el('div', 'step-summary', s.summary));
    if (s.output_preview) node.appendChild(el('div', 'step-out', '输出: ' + s.output_preview));
    tl.appendChild(node);
  }
  body.appendChild(tl);
}
async function selectRun(runId) {
  state.selectedId = runId;
  if (state.overview) renderList(state.overview.runs);
  try {
    const res = await fetch('/api/runs/' + encodeURIComponent(runId), { cache: 'no-store' });
    if (res.ok) { state.selectedDetail = await res.json(); renderDetail(state.selectedDetail); }
  } catch (e) {}
}
async function refresh() {
  try {
    const res = await fetch('/api/overview', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    state.overview = data;
    if (data.profile) document.getElementById('brand-sub').textContent = `${data.profile} · Claude Code 总控 · 仅本机 127.0.0.1 可访问`;
    renderDaemon(data.daemon);
    document.getElementById('updated-at').textContent = '更新于 ' + fmtTime(data.generated_at);
    document.getElementById('kpi-running').textContent = data.stats.running;
    document.getElementById('kpi-today').textContent = data.stats.today_total;
    document.getElementById('kpi-done').textContent = data.stats.today_done;
    document.getElementById('kpi-err').textContent = data.stats.today_error;
    renderRunning(data.runs);
    if (!state.selectedId && data.runs.length) state.selectedId = data.runs[0].run_id;
    renderList(data.runs);
    if (state.selectedId) {
      const dres = await fetch('/api/runs/' + encodeURIComponent(state.selectedId), { cache: 'no-store' });
      if (dres.ok) { state.selectedDetail = await dres.json(); renderDetail(state.selectedDetail); }
    }
  } catch (e) {}
}
document.getElementById('btn-refresh').onclick = refresh;
document.getElementById('toggle-auto').onclick = (e) => {
  state.autoRefresh = !state.autoRefresh;
  e.target.classList.toggle('active', state.autoRefresh);
  e.target.textContent = '2s 自动刷新：' + (state.autoRefresh ? '开' : '关');
};
document.getElementById('filter-tabs').onclick = (e) => {
  const btn = e.target.closest('button[data-filter]');
  if (!btn) return;
  state.filter = btn.dataset.filter;
  document.querySelectorAll('#filter-tabs .tab').forEach(b => b.classList.toggle('active', b === btn));
  if (state.overview) renderList(state.overview.runs);
};
document.getElementById('search-input').oninput = (e) => {
  state.query = e.target.value;
  if (state.overview) renderList(state.overview.runs);
};
refresh();
setInterval(() => { if (state.autoRefresh) refresh(); }, 2000);
</script>
</body>
</html>
"""


def make_handler(ctx):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def _send(self, code, content_type, body_bytes):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body_bytes)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
                return
            if path == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                return
            if path == "/api/overview":
                payload = json.dumps(build_overview(ctx), ensure_ascii=False).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                return
            if path.startswith("/api/runs/"):
                run_id = urllib.parse.unquote(path[len("/api/runs/"):])
                detail = get_run_detail(ctx, run_id)
                if detail is None:
                    self._send(HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", b'{"error":"not_found"}')
                    return
                payload = json.dumps(detail, ensure_ascii=False).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")

    return DashboardHandler


def print_cli_status(ctx):
    ov = build_overview(ctx)
    d = ov["daemon"]
    s = ov["stats"]
    print(f"Profile:    {ctx.profile}")
    print(f"Bot Daemon: {'ONLINE' if d['online'] else 'OFFLINE'} (PID={d['pid']}, uptime={d['etime']})")
    print(f"Tasks:      running={s['running']} | today={s['today_total']} (done={s['today_done']}, err/killed={s['today_error']})")
    print("-" * 72)
    for r in ov["runs"][:10]:
        dur_s = f"{(r.get('duration_ms') or 0) / 1000:.1f}s"
        print(f"[{r['status']:7s}] {r['run_id']}  {r['chat_label']}  ({r['policy_tier']}, tools={r.get('tool_count', 0)}, {dur_s})")
        print(f"          {r.get('current_step') or r.get('prompt_preview')}")


def serve_dashboard(ctx, port=DEFAULT_PORT):
    server = ThreadingHTTPServer((HOST, int(port)), make_handler(ctx))
    print(f"Dashboard listening at http://{HOST}:{port} (loopback only, profile={ctx.profile})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
