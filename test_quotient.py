#!/usr/bin/env python3
"""Tests for quotient.py. A simulated Claude stands in for the real one, so they use none of your plan."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import quotient

HERE = os.path.dirname(os.path.abspath(__file__))

# Answers like Claude Code. state.json holds the readings to give, one per /usage call (the last repeats).
FAKE = '''#!%s
import json, os, signal, sys
home = os.environ["HOME"]
path = os.path.join(home, "state.json")
state = json.load(open(path))
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))
elif args[1] == "/usage":
    r = state["readings"].pop(0) if len(state["readings"]) > 1 else state["readings"][0]
    json.dump(state, open(path, "w"))
    if r:
        limits = [{"kind": "weekly_all", "percent": r["weekly"], "resets_at": r["resets_at"]},
                  {"kind": "session", "percent": r["session"], "resets_at": None}]
        print(json.dumps({"usage_report": {"rate_limits": {
            "limits": limits, "extra_usage": {"is_enabled": r["credits"]}}}}))
else:
    task = args[1]
    with open(os.path.join(home, "ran.txt"), "a") as f:
        f.write(task + "\\n")
    if "REMOVE-NEXT" in task:
        tasks = os.path.join(home, "quotient-tasks.txt")
        lines = open(tasks).read().splitlines()
        open(tasks, "w").write("\\n".join(l for l in lines if "second" not in l) + "\\n")
    if "ADD-MORE" in task:
        with open(os.path.join(home, "quotient-tasks.txt"), "a") as f:
            f.write(os.getcwd() + " | sneaked in\\n")
    if "INTERRUPT" in task:
        os.kill(os.getppid(), signal.SIGINT)
        import time; time.sleep(5)
    if "CRASH" in task:
        sys.exit("limit reached")
    open("result.txt", "w").write(task)
    capped = "CAP" in task
    print(json.dumps({"subtype": "error_max_budget_usd" if capped else "success", "is_error": capped,
                      "result": "did it", "total_cost_usd": 0.07}))
    sys.exit(1 if capped else 0)
''' % sys.executable


def reading(weekly=50, session=10, hours=6.0, credits=False):
    reset = datetime.now(timezone.utc) + timedelta(hours=hours)
    return {"weekly": weekly, "session": session, "resets_at": reset.isoformat(), "credits": credits}


class Reserve(unittest.TestCase):
    def test_shrinks_to_the_lowest_reserve(self):
        for away, expected in ((12, 20), (6, 10), (3, 5), (1, 3), (0.1, 3)):
            self.assertEqual(quotient.weekly_reserve(12, 20, away, False), expected)

    def test_a_smaller_keep_is_respected(self):
        self.assertEqual(quotient.weekly_reserve(12, 1, 0.5, False), 1)
        self.assertEqual(quotient.weekly_reserve(12, 0, 6, False), 0)

    def test_credits_keep_the_full_reserve(self):
        self.assertEqual(quotient.weekly_reserve(12, 20, 1, True), 20)


class Run(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = os.path.realpath(temp.name)
        self.repo = os.path.join(self.home, "repo")
        self.env = dict(os.environ, HOME=self.home, PATH=self.home + "/bin:" + os.environ["PATH"],
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        os.makedirs(self.home + "/bin")
        with open(self.home + "/bin/claude", "w") as f:
            f.write(FAKE)
        os.chmod(self.home + "/bin/claude", 0o755)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.git("commit", "-q", "--allow-empty", "-m", "start")

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo] + list(args), env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def run_tasks(self, tasks, readings, *args, answer="y\n"):
        with open(self.home + "/quotient-tasks.txt", "w") as f:
            f.writelines("%s | %s\n" % (self.repo, t) for t in tasks)
        with open(self.home + "/state.json", "w") as f:
            json.dump({"readings": readings}, f)
        p = subprocess.run([sys.executable, os.path.join(HERE, "quotient.py")] + (list(args) or ["run"]),
                           env=self.env, input=answer, capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", p.stderr)
        self.out = p.stdout + p.stderr
        return p.returncode

    def ran(self):
        path = self.home + "/ran.txt"
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [line[len("Task: "):].strip() for line in f]

    def left(self):
        with open(self.home + "/quotient-tasks.txt") as f:
            return [line.split(" | ")[1].strip() for line in f if not line.startswith("#")]

    def branches(self):
        return self.git("branch", "--list", "quotient/*").split()

    def test_runs_all_after_one_yes_on_separate_branches(self):
        self.assertEqual(self.run_tasks(["first", "second", "third"], [reading()]), 0)
        self.assertEqual(self.ran(), ["first", "second", "third"])
        self.assertEqual(self.left(), [])
        self.assertEqual(self.out.count("[y/N]"), 1)
        contents = {self.git("show", b + ":result.txt") for b in self.branches()}
        self.assertEqual(contents, {"Task: first", "Task: second", "Task: third"})
        self.assertEqual(self.git("worktree", "list").count("\n"), 1)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("$0.21", self.out)

    def test_same_task_twice(self):
        self.assertEqual(self.run_tasks(["same", "same"], [reading()]), 0)
        self.assertEqual(len(self.branches()), 2)

    def test_no_means_nothing_runs(self):
        self.assertEqual(self.run_tasks(["first", "second"], [reading()], answer="\n"), 1)
        self.assertEqual((self.ran(), self.left()), ([], ["first", "second"]))

    def test_dry_run_starts_nothing(self):
        self.assertEqual(self.run_tasks(["first"], [reading()], "--tasks", "3"), 0)
        self.assertEqual((self.ran(), self.left()), ([], ["first"]))

    def test_stops_at_the_reserve_and_keeps_the_rest(self):
        # Readings: the first screen, before task 1, before task 2. At 6 hours the reserve is 10%.
        self.assertEqual(self.run_tasks(["first", "second"], [reading(80), reading(80), reading(91)]), 0)
        self.assertEqual((self.ran(), self.left()), (["first"], ["second"]))
        self.assertIn("only 9% of the weekly limit is left (keeping 10%)", self.out)

    def test_five_hour_reserve_does_not_shrink(self):
        self.assertEqual(self.run_tasks(["first", "second"], [reading(), reading(), reading(session=85)]), 0)
        self.assertEqual(self.ran(), ["first"])

    def test_missing_reading_stops(self):
        self.assertEqual(self.run_tasks(["first", "second"], [reading(), reading(), None]), 0)
        self.assertEqual((self.ran(), self.left()), (["first"], ["second"]))

    def test_new_week_stops(self):
        week = [reading(), reading(), reading(0, hours=170)]
        self.run_tasks(["first", "second"], week, "run", "--hours", "200")
        self.assertEqual(self.ran(), ["first"])
        self.assertIn("the week has reset", self.out)

    def test_credits_switched_on_stops(self):
        self.run_tasks(["first", "second"], [reading(), reading(), reading(credits=True)])
        self.assertEqual(self.ran(), ["first"])

    def test_only_tasks_on_screen_run(self):
        self.run_tasks(["ADD-MORE", "second", "third"], [reading()], "run", "--tasks", "2")
        self.assertEqual(self.ran(), ["ADD-MORE", "second"])
        self.assertEqual(self.left(), ["third", "sneaked in"])
        self.assertIn("1 more on the list", self.out)

    def test_task_removed_during_the_run_is_skipped(self):
        self.assertEqual(self.run_tasks(["REMOVE-NEXT", "second", "third"], [reading()]), 0)
        self.assertEqual(self.ran(), ["REMOVE-NEXT", "third"])

    def test_failure_stops_but_a_cap_does_not(self):
        self.assertEqual(self.run_tasks(["CAP", "CRASH", "third"], [reading()]), 2)
        self.assertEqual((self.ran(), self.left()), (["CAP", "CRASH"], ["third"]))
        self.assertEqual(len(self.branches()), 1)
        self.assertIn("plus 1 of unknown size", self.out)

    def test_ctrl_c_stops_everything(self):
        self.assertEqual(self.run_tasks(["INTERRUPT", "second"], [reading()]), 2)
        self.assertEqual((self.ran(), self.left()), (["INTERRUPT"], ["second"]))
        self.assertEqual(self.git("worktree", "list").count("\n"), 1)


if __name__ == "__main__":
    unittest.main()
