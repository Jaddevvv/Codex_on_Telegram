"""Offline tests for the tool-process timeout in oom_watch."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault(
    "CODEX_OOM_WATCH_LOG", os.path.join(tempfile.gettempdir(), "codex-oom-watch-tests.log")
)
os.environ.setdefault(
    "CODEX_OOM_WATCH_STATE", os.path.join(tempfile.gettempdir(), "codex-oom-watch-tests.state")
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import oom_watch  # noqa: E402

HZ = 100


def proc(pid, ppid, age_s, argv, comm=None, now=1_000_000):
    return {
        "pid": pid,
        "ppid": ppid,
        "start": now - int(age_s * HZ),
        "argv": argv,
        "comm": comm or os.path.basename(argv[0]),
    }


def table(*procs):
    return {p["pid"]: p for p in procs}


BOT = proc(10, 1, 10 * 86400, ["/root/codex-telegram/.venv/bin/python", "/root/codex-telegram/bot.py"], comm="python")
CODEX = proc(20, 10, 86400, ["/root/.local/bin/codex", "app-server"])
CLAUDE = proc(30, 10, 3600, ["claude", "-p"])


def stale(procs, max_age=6 * 3600, grace=15 * 60):
    return oom_watch.find_stale_trees(procs, 1_000_000, HZ, max_age, grace)


class FindStaleTreesTest(unittest.TestCase):
    def test_agents_are_never_stale(self):
        self.assertEqual(stale(table(BOT, CODEX, CLAUDE), max_age=60, grace=60), [])

    def test_young_tool_under_live_agent_is_kept(self):
        bash = proc(40, 30, 3600, ["/usr/bin/bash", "-c", "pytest"])
        self.assertEqual(stale(table(BOT, CLAUDE, bash)), [])

    def test_tool_over_max_age_is_stopped_with_children(self):
        bash = proc(40, 30, 7 * 3600, ["/usr/bin/bash", "-c", "python job.py"])
        py = proc(41, 40, 7 * 3600, ["python", "job.py"])
        result = stale(table(BOT, CLAUDE, bash, py))
        self.assertEqual(len(result), 1)
        root, tree, reason = result[0]
        self.assertEqual(root["pid"], 40)
        self.assertEqual({p["pid"] for p in tree}, {40, 41})
        self.assertIn("limit", reason)

    def test_orphan_is_stopped_after_grace(self):
        # Parent 999 is outside the cgroup: the agent that ran it exited.
        bash = proc(40, 999, 20 * 60, ["/usr/bin/bash", "-c", "load_bars"])
        py = proc(41, 40, 20 * 60, ["python", "-c", "load_bars"])
        result = stale(table(BOT, CODEX, bash, py))
        self.assertEqual([r[0]["pid"] for r in result], [40])
        self.assertIn("orphaned", result[0][2])

    def test_young_orphan_is_kept(self):
        bash = proc(40, 999, 5 * 60, ["/usr/bin/bash", "-c", "x"])
        self.assertEqual(stale(table(BOT, bash)), [])

    def test_orphaned_daemon_waits_for_age_cap(self):
        server = proc(40, 999, 2 * 3600, ["python", "-m", "http.server"])
        self.assertEqual(stale(table(BOT, server)), [])
        self.assertEqual(len(stale(table(BOT, server), max_age=3600)), 1)

    def test_codex_helpers_are_agents(self):
        helper = proc(40, 20, 9 * 86400, ["/root/.codex/packages/bin/codex-code-mode-host", "--listen"],
                      comm="codex-code-mode")
        self.assertEqual(stale(table(BOT, CODEX, helper)), [])

    def test_zero_disables_rules(self):
        old = proc(40, 999, 9 * 86400, ["/usr/bin/bash", "-c", "x"])
        self.assertEqual(stale(table(BOT, old), max_age=0, grace=0), [])

    def test_agent_nested_under_tool_is_not_stopped(self):
        bash = proc(40, 30, 7 * 3600, ["/usr/bin/bash", "-c", "claude -p hi"])
        nested = proc(41, 40, 7 * 3600, ["claude", "-p", "hi"])
        _root, tree, _reason = stale(table(BOT, CLAUDE, bash, nested))[0]
        self.assertEqual([p["pid"] for p in tree], [40])


class LiveProcessTest(unittest.TestCase):
    def test_read_and_stop_real_process_tree(self):
        child = subprocess.Popen(
            ["sh", "-c", "sleep 300; true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.3)
            info = oom_watch.read_proc(child.pid)
            self.assertEqual(info["ppid"], os.getpid())
            self.assertFalse(oom_watch.is_agent(info))
            self.assertTrue(oom_watch.is_shell(info))
            kids = Path(f"/proc/{child.pid}/task/{child.pid}/children").read_text().split()
            tree = [info] + [oom_watch.read_proc(int(pid)) for pid in kids]
            self.assertEqual(len(tree), 2)
            oom_watch.stop_tree(tree, grace=2)
            child.wait(timeout=5)
            for proc in tree:
                self.assertFalse(oom_watch.still_same(proc))
        finally:
            if child.poll() is None:
                child.kill()

    def test_recycled_pid_is_not_signalled(self):
        info = oom_watch.read_proc(os.getpid())
        info = dict(info, start=info["start"] - 1)
        with patch("os.kill") as kill:
            oom_watch.stop_tree([info], grace=0)
        kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
