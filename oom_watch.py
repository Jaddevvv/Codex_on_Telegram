#!/usr/bin/env python3
"""Independent cgroup watcher for the Telegram bridge.

It reports memory kills to Telegram, and it stops tool commands that agents
left behind:
- a shell command whose agent is gone, after CODEX_TOOL_ORPHAN_GRACE_MINUTES
  (default 15);
- any command running longer than CODEX_TOOL_MAX_AGE_HOURS (default 6).
A rule set to 0 is off. The bridge and the agent CLIs are never stopped.
"""

import json
import logging
import os
import signal
import time
import urllib.parse
import urllib.request
from pathlib import Path


CGROUP_ROOT = Path("/sys/fs/cgroup")
SERVICE_CGROUP = os.environ.get(
    "CODEX_SERVICE_CGROUP",
    "/user.slice/user-0.slice/user@0.service/app.slice/codex-telegram.service",
)
STATE_FILE = Path(os.environ.get("CODEX_OOM_WATCH_STATE", "/root/codex-telegram/oom_watch.state"))
LOG_FILE = Path(os.environ.get("CODEX_OOM_WATCH_LOG", "/root/codex-telegram/oom_watch.log"))
POLL_SECONDS = 2


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
)
LOG = logging.getLogger("codex-telegram-oom-watch")


def read_events():
    path = CGROUP_ROOT / SERVICE_CGROUP.lstrip("/") / "memory.events"
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None

    events = {}
    for line in lines:
        key, separator, value = line.partition(" ")
        if separator:
            try:
                events[key] = int(value)
            except ValueError:
                continue
    return events


def read_state():
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError, TypeError):
        return {"oom": 0, "oom_kill": 0, "oom_group_kill": 0}
    return {
        key: int(state.get(key, 0))
        for key in ("oom", "oom_kill", "oom_group_kill")
    }


def write_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True) + "\n")
    temporary.replace(STATE_FILE)


def load_dotenv(path):
    """Load only simple KEY=VALUE entries when systemd did not provide them."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key, value.strip().strip("\"'"))


def send_alert(events):
    send_text(
        "⚠️ Codex memory guard triggered.\n\n"
        "A high-memory worker was stopped before it could exhaust the VPS.\n"
        f"cgroup OOM events: {events.get('oom', 0)}; "
        f"killed workers: {events.get('oom_kill', 0) + events.get('oom_group_kill', 0)}.\n\n"
        "The current Codex task may be incomplete. The Telegram bridge is protected and remains available."
    )


AGENT_PREFIXES = ("claude", "codex")
SHELL_NAMES = {"sh", "bash", "dash", "zsh"}
REAP_INTERVAL_SECONDS = 60
TERM_GRACE_SECONDS = 10


def env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def tool_limits():
    """(max_age_seconds, orphan_grace_seconds); 0 disables a rule."""
    max_age = env_float("CODEX_TOOL_MAX_AGE_HOURS", 6) * 3600
    orphan_grace = env_float("CODEX_TOOL_ORPHAN_GRACE_MINUTES", 15) * 60
    return max_age, orphan_grace


def cgroup_pids(cgroup=None):
    """Every PID in the service cgroup, nested cgroups included."""
    root = CGROUP_ROOT / (cgroup or SERVICE_CGROUP).lstrip("/")
    pids = set()
    for directory, _subdirs, files in os.walk(root):
        if "cgroup.procs" not in files:
            continue
        try:
            text = Path(directory, "cgroup.procs").read_text()
        except OSError:
            continue
        pids.update(int(line) for line in text.split() if line.isdigit())
    return pids


def read_proc(pid, proc_root=Path("/proc")):
    """Return {pid, ppid, start, argv, comm} or None if the process is gone.

    `start` is the kernel start time in clock ticks since boot; it identifies
    the process instance, so a recycled PID is never mistaken for it.
    """
    base = proc_root / str(pid)
    try:
        stat = (base / "stat").read_text()
        argv = [part for part in (base / "cmdline").read_bytes().decode(errors="replace").split("\0") if part]
    except OSError:
        return None
    # comm sits in parentheses and may itself contain spaces or ')'.
    comm = stat[stat.index("(") + 1:stat.rindex(")")]
    fields = stat[stat.rindex(")") + 2:].split()
    return {
        "pid": pid,
        "ppid": int(fields[1]),
        "start": int(fields[19]),
        "argv": argv,
        "comm": comm,
    }


def is_agent(proc):
    """The bridge, the agent CLIs and their helpers (codex-code-mode-host...)."""
    names = {proc["comm"]}
    if proc["argv"]:
        names.add(os.path.basename(proc["argv"][0]))
    if any(name.startswith(AGENT_PREFIXES) for name in names):
        return True
    return any(os.path.basename(arg) == "bot.py" for arg in proc["argv"][:3])


def is_shell(proc):
    return proc["comm"] in SHELL_NAMES or (
        bool(proc["argv"]) and os.path.basename(proc["argv"][0]) in SHELL_NAMES
    )


def find_stale_trees(procs, now_ticks, ticks_per_second, max_age, orphan_grace):
    """Pick tool process trees to stop.

    `procs` maps pid -> read_proc() for every process in the service cgroup.
    A tool tree is rooted at a non-agent process whose parent is an agent or
    lies outside the cgroup. The root's parent being outside the cgroup means
    the agent that started it is gone (orphan). Returns a list of
    (root, [procs in the tree], reason).
    """
    children = {}
    for proc in procs.values():
        children.setdefault(proc["ppid"], []).append(proc)

    stale = []
    for proc in procs.values():
        if is_agent(proc):
            continue
        parent = procs.get(proc["ppid"])
        if parent is not None and not is_agent(parent):
            continue  # not a root; handled with its root
        age = (now_ticks - proc["start"]) / ticks_per_second
        # Only a shell left behind is reaped early: a daemon an agent started on
        # purpose (nohup server &) is reparented too, and only the age cap applies.
        orphan = parent is None and is_shell(proc)
        if orphan and orphan_grace > 0 and age >= orphan_grace:
            reason = f"orphaned (its agent is gone), running {format_age(age)}"
        elif max_age > 0 and age >= max_age:
            reason = f"running {format_age(age)}, over the {format_age(max_age)} limit"
        else:
            continue
        tree, todo = [], [proc]
        while todo:
            node = todo.pop()
            if is_agent(node):
                continue
            tree.append(node)
            todo.extend(children.get(node["pid"], []))
        stale.append((proc, tree, reason))
    return stale


def format_age(seconds):
    seconds = int(seconds)
    if seconds >= 86400:
        return f"{seconds // 86400}d {seconds % 86400 // 3600}h"
    if seconds >= 3600:
        return f"{seconds // 3600}h {seconds % 3600 // 60}m"
    return f"{seconds // 60}m"


def still_same(proc):
    current = read_proc(proc["pid"])
    return current is not None and current["start"] == proc["start"]


def stop_tree(tree, grace=TERM_GRACE_SECONDS):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive = [proc for proc in tree if still_same(proc)]
        if not alive:
            return
        for proc in alive:
            try:
                os.kill(proc["pid"], sig)
            except (ProcessLookupError, PermissionError):
                pass
        if sig == signal.SIGTERM:
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline and any(still_same(p) for p in alive):
                time.sleep(0.5)


def describe(proc, limit=200):
    text = " ".join(proc["argv"]) or proc["comm"]
    return text if len(text) <= limit else text[:limit] + "…"


def send_text(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("ALLOWED_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN or ALLOWED_CHAT_ID is missing")
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        result = json.loads(response.read().decode())
    if not result.get("ok"):
        raise RuntimeError(f"Telegram error: {result}")


def reap_stale_tools():
    max_age, orphan_grace = tool_limits()
    if max_age <= 0 and orphan_grace <= 0:
        return []
    procs = {}
    for pid in cgroup_pids():
        proc = read_proc(pid)
        if proc is not None:
            procs[pid] = proc
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return []
    ticks = os.sysconf("SC_CLK_TCK")
    stale = find_stale_trees(procs, uptime * ticks, ticks, max_age, orphan_grace)
    for root, tree, reason in stale:
        LOG.warning("Stopping tool process %s (%s, %d procs): %s", root["pid"], reason, len(tree), describe(root))
        stop_tree(tree)
        try:
            send_text(
                "⏱ Codex tool timeout.\n\n"
                f"Stopped a command that was {reason}:\n{describe(root)}\n\n"
                "It was holding the bot's resources. The bot itself keeps running."
            )
        except Exception:
            LOG.exception("Could not deliver the tool-timeout notice to Telegram")
    return stale


def main():
    load_dotenv(Path(os.environ.get("CODEX_ENV_FILE", "/root/codex-telegram/.env")))
    last_warned = read_state()
    missing_logged_at = 0.0
    next_reap = 0.0

    while True:
        if time.monotonic() >= next_reap:
            next_reap = time.monotonic() + REAP_INTERVAL_SECONDS
            try:
                reap_stale_tools()
            except Exception:
                LOG.exception("Tool process timeout check failed")

        events = read_events()
        if events is None:
            now = time.monotonic()
            if now - missing_logged_at >= 60:
                LOG.warning("Telegram service cgroup memory.events is unavailable: %s", SERVICE_CGROUP)
                missing_logged_at = now
            time.sleep(POLL_SECONDS)
            continue

        current = {
            key: events.get(key, 0)
            for key in ("oom", "oom_kill", "oom_group_kill")
        }
        kills_increased = any(
            current[key] > last_warned.get(key, 0)
            for key in ("oom_kill", "oom_group_kill")
        )
        oom_increased = current["oom"] > last_warned.get("oom", 0)
        if kills_increased or oom_increased:
            try:
                send_alert(current)
            except Exception:
                LOG.exception("Could not deliver the cgroup OOM alert to Telegram")
                time.sleep(15)
                continue
            LOG.error("Reported cgroup OOM event to Telegram: %s", current)
            last_warned = current
            write_state(last_warned)
        elif any(current[key] < last_warned.get(key, 0) for key in last_warned):
            # systemd may recreate the service cgroup after a restart.
            last_warned = current
            write_state(last_warned)

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
