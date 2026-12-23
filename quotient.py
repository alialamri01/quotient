#!/usr/bin/env python3
"""Spend leftover Claude quota on your own queued coding tasks.

    python3 quotient.py add ~/Github/myproject "Write tests for the parser"
    python3 quotient.py list
    python3 quotient.py remove 1
    python3 quotient.py                   # dry run: would the next task run right now?
    python3 quotient.py run               # run the next task, if the rule allows it and you say yes
    python3 quotient.py run --hours 48    # same, with a wider window

Rule: run the next task only if the weekly reset is under --hours away (default 12)
and more than --keep percent is left (default 20) in both the weekly and 5-hour windows.
If a reading is missing, the answer is always no.

What a run does:
  - works in a temporary copy (a git worktree) of your last commit, so your folder is untouched
  - lets Claude read and edit files there, with no shell, web or connectors
  - stops at --budget (estimated API-price dollars, default 1) or --minutes (default 30)
  - commits the result to a new quotient/... branch, and never pushes or merges

Tasks live in ~/quotient-tasks.txt, one per line: folder | task
Lines starting with # are skipped. Keep claude_usage.py in the same folder as this file.
Exit code: 0 = would run / ran, 1 = did not run, 2 = something needs fixing.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

import claude_usage

TASKS = os.path.expanduser("~/quotient-tasks.txt")
COPIES = os.path.expanduser("~/.quotient/copies")
TOOLS = "Read,Glob,Grep,Edit,Write"
RULES = ("You are running unattended in a temporary copy of a git repository. You can read and edit files "
         "but cannot run commands, so never claim that you ran or tested anything. Make the smallest change "
         "that completes the task. Do not commit. If the task is unclear or unsafe, change nothing and say why. "
         "Finish with a short summary of what you changed and what still needs checking.")


class Problem(Exception):
    pass


def load_tasks():
    """Read the task file and return a list of (folder, task) pairs, skipping blanks and comments."""
    if not os.path.exists(TASKS):
        return []
    tasks = []
    with open(TASKS, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            folder, bar, task = (part.strip() for part in line.partition("|"))
            if not (folder and bar and task):
                raise Problem("%s line %d should look like: folder | task" % (TASKS, number))
            tasks.append((os.path.expanduser(folder), task))
    return tasks


def check_folder(folder):
    """Raise Problem unless folder exists and is the top folder of a git repository."""
    if not os.path.isdir(folder):
        raise Problem("folder not found: %s" % folder)
    if not os.path.exists(os.path.join(folder, ".git")):
        raise Problem("not the top folder of a git repository: %s\n"
                      "Tasks need git so their changes can go on a separate branch." % folder)


def add_task(folder, task):
    """Validate the folder and task, then append them to the task file."""
    folder = os.path.abspath(os.path.expanduser(folder))
    task = " ".join(task.split())
    if not task:
        raise Problem("the task is empty")
    if "|" in folder:
        raise Problem("the folder name can't contain |")
    check_folder(folder)
    needs_newline = False
    if os.path.exists(TASKS):
        with open(TASKS, encoding="utf-8") as f:
            text = f.read()
        needs_newline = bool(text) and not text.endswith("\n")
    with open(TASKS, "a", encoding="utf-8") as f:
        f.write("%s%s | %s\n" % ("\n" if needs_newline else "", folder, task))


def close_task(number, note):
    """Turn the numbered task into a comment, so it is not picked again."""
    with open(TASKS, encoding="utf-8") as f:
        lines = f.readlines()
    seen = 0
    for i, line in enumerate(lines):
        if line.strip() and not line.strip().startswith("#"):
            seen += 1
            if seen == number:
                lines[i] = "# %s: %s\n" % (note, line.strip())
                break
    else:
        raise Problem("there is no task %d" % number)
    with open(TASKS + ".new", "w", encoding="utf-8") as f:
        f.writelines(lines)
    os.replace(TASKS + ".new", TASKS)


def decide(usage, hours, keep, now):
    """(True or False, reason). Any missing reading means False."""
    weekly, session = usage.get("weekly"), usage.get("five_hour")
    if not weekly or not weekly["resets_at"]:
        return False, "the weekly reading is unknown"
    if not session:
        return False, "the 5-hour reading is unknown"
    away = (weekly["resets_at"] - now).total_seconds() / 3600
    if away <= 0:
        return False, "the weekly reading is out of date"
    if away >= hours:
        return False, "the weekly reset is %.1f hours away (limit: under %g)" % (away, hours)
    for label, w in (("weekly", weekly), ("5-hour", session)):
        left = round(100 - w["used_percent"], 1)
        if left <= keep:
            return False, "only %g%% of the %s limit is left (keeping %g%%)" % (max(left, 0), label, keep)
    return True, "the weekly reset is %.1f hours away and %g%% is left" % (
        away, round(100 - weekly["used_percent"], 1))


def read_usage():
    """The usage reading, plus whether paid usage credits are switched on."""
    now = datetime.now(timezone.utc)
    claude = claude_usage.find_claude()
    claude_usage.check_login(claude)
    stream = list(claude_usage.events(claude, "/usage"))
    usage = claude_usage.from_report(stream, now)
    credits = any((((e.get("usage_report") or {}).get("rate_limits") or {}).get("extra_usage") or {})
                  .get("is_enabled") for e in stream)
    return claude, usage, credits


def check(hours, keep):
    """Print the reading and the decision for the next task. Returns what a run needs."""
    tasks = load_tasks()
    if not tasks:
        print('No tasks yet. Add one: python3 quotient.py add FOLDER "what to do"')
        return False, None
    folder, task = tasks[0]
    check_folder(folder)
    claude, usage, credits = read_usage()
    print(claude_usage.describe("weekly", usage.get("weekly")))
    print(claude_usage.describe("5-hour", usage.get("five_hour")))
    go, reason = decide(usage, hours, keep, datetime.now(timezone.utc))
    print("\n%s: %s." % ("WOULD RUN" if go else "WOULD WAIT", reason))
    print("Next task: %s\nFolder:    %s" % (task, folder))
    return go, (claude, folder, task, usage, credits)


def git(folder, *args):
    """Run a git command in folder and return its stripped output; raise Problem on failure."""
    # Hooks are off: the copy may hold hook scripts that Claude has just edited.
    p = subprocess.run(["git", "-C", folder, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
                       + list(args), stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if p.returncode:
        raise Problem("git %s failed: %s" % (args[0], (p.stderr or p.stdout).strip()))
    return p.stdout.strip()


def ask_claude(claude, copy, task, model, budget, minutes):
    """Returns (finished, summary, estimated cost or None)."""
    args = [claude, "-p", "Task: " + task, "--output-format", "json", "--model", model,
            "--tools", TOOLS, "--permission-mode", "acceptEdits", "--append-system-prompt", RULES,
            "--max-budget-usd", "%g" % budget, "--setting-sources", "", "--strict-mcp-config",
            "--no-session-persistence"]
    try:
        p = subprocess.run(args, cwd=copy, env=claude_usage.clean_env(), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=minutes * 60)
    except subprocess.TimeoutExpired:
        return False, "Stopped after %g minutes." % minutes, None
    except KeyboardInterrupt:
        return False, "Stopped by you.", None
    try:
        result = json.loads(p.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        return False, "Claude Code failed: %s" % ((p.stderr or p.stdout).strip()[-500:] or "no output"), None
    finished = p.returncode == 0 and result.get("subtype") == "success" and not result.get("is_error")
    summary = result.get("result") or "; ".join(map(str, result.get("errors") or []))
    if result.get("subtype") == "error_max_budget_usd":
        summary = "Stopped at the $%g cap." % budget
    return finished, summary or "Claude gave no summary.", result.get("total_cost_usd")


def run_task(claude, folder, task, before, model, budget, minutes):
    """Run the task in a new worktree branch, commit any changes, and report. Returns the exit code."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", task.lower())[:40].strip("-") or "task"
    branch = "quotient/%s-%s" % (stamp, slug)
    copy = os.path.join(COPIES, "%s-%s" % (os.path.basename(folder.rstrip("/")), stamp))
    base = git(folder, "rev-parse", "--short", "HEAD")
    os.makedirs(COPIES, exist_ok=True)
    git(folder, "worktree", "add", "-b", branch, copy, "HEAD")
    # Closed before starting: a task that fails or crashes must not run again every night.
    close_task(1, "started %s on %s" % (stamp, branch))
    print("\nRunning on branch %s. Press Ctrl-C to stop." % branch, flush=True)
    finished, summary, cost = ask_claude(claude, copy, task, model, budget, minutes)
    try:
        git(copy, "add", "-A")
        changed = bool(git(copy, "status", "--porcelain"))
        if changed:
            title = "Quotient%s: %s" % ("" if finished else " (unfinished)", task[:60])
            git(copy, "commit", "-m", title, "-m", "Task: " + task, "-m", summary)
        git(folder, "worktree", "remove", "--force", copy)
        if not changed:
            git(folder, "branch", "-D", branch)
    except Problem as e:
        raise Problem("%s\nThe work is still in %s" % (e, copy))

    print("\n%s\n\n%s" % ("FINISHED" if finished else "DID NOT FINISH", summary))
    if cost is not None:
        print("\nEstimated size: $%.2f at API prices (not a bill)" % cost)
    try:
        after = read_usage()[1]
        for name, label in (("weekly", "weekly"), ("five_hour", "5-hour")):
            if before.get(name) and after.get(name):
                print("%s: %g%% -> %g%% used" % (label, before[name]["used_percent"], after[name]["used_percent"]))
    except claude_usage.Unavailable as e:
        print("Usage after the task is unknown: %s" % e)
    if changed:
        print("\nReview:  git -C '%s' diff %s %s" % (folder, base, branch))
        print("Discard: git -C '%s' branch -D %s" % (folder, branch))
    else:
        print("\nNo files were changed.")
    return 0 if finished else 2


def run(a):
    """Check the rule, ask for confirmation, and run the next task. Returns the exit code."""
    go, plan = check(a.hours, a.keep)
    if not go:
        print("Nothing was started.")
        return 1
    claude, folder, task, usage, credits = plan
    if git(folder, "status", "--porcelain"):
        print("Note: this folder has uncommitted changes. The task won't see them.")
    if credits:
        print("Warning: usage credits are ON. If your plan runs out mid-task, this could cost real money.")
    print("Limits:    %s, about $%g of usage at API prices, %g minutes" % (a.model, a.budget, a.minutes))
    try:
        answer = input("\nRun this task now? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Nothing was started.")
        return 1
    return run_task(claude, folder, task, usage, a.model, a.budget, a.minutes)


def percent(text):
    """argparse type: a number from 0 to 100."""
    value = float(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("must be from 0 to 100")
    return value


def positive(text):
    """argparse type: a number above 0 and below 10000."""
    value = float(text)
    if not 0 < value < 10000:
        raise argparse.ArgumentTypeError("must be above 0")
    return value


def main():
    """Parse the command line and dispatch the command. Returns the exit code."""
    ap = argparse.ArgumentParser(description="Spend leftover Claude quota on your own queued tasks.")
    ap.set_defaults(hours=12, keep=20)
    sub = ap.add_subparsers(dest="command")
    add = sub.add_parser("add", help="add a task")
    add.add_argument("folder")
    add.add_argument("task")
    sub.add_parser("list", help="show the tasks in order")
    remove = sub.add_parser("remove", help="take a task off the list")
    remove.add_argument("number", type=int)
    runner = sub.add_parser("run", help="run the next task, after asking you")
    runner.add_argument("--budget", type=positive, default=1, help="cap per task, in estimated API-price dollars")
    runner.add_argument("--minutes", type=positive, default=30, help="time limit per task")
    runner.add_argument("--model", default="sonnet")
    for p in (ap, runner):
        p.add_argument("--hours", type=positive, default=argparse.SUPPRESS,
                       help="start only this close to the weekly reset (default 12)")
        p.add_argument("--keep", type=percent, default=argparse.SUPPRESS,
                       help="never start with this percent or less left (default 20)")
    a = ap.parse_args()
    try:
        if a.command == "add":
            add_task(a.folder, a.task)
            print("Added. Tasks are in %s" % TASKS)
        elif a.command == "list":
            for i, (folder, task) in enumerate(load_tasks(), 1):
                print("%d. %s  (%s)" % (i, task, folder))
        elif a.command == "remove":
            if not 1 <= a.number <= len(load_tasks()):
                raise Problem("there is no task %d" % a.number)
            close_task(a.number, "removed")
            print("Removed.")
        elif a.command == "run":
            return run(a)
        else:
            go, _ = check(a.hours, a.keep)
            print("(Dry run: nothing was started or changed.)")
            return 0 if go else 1
        return 0
    except (Problem, claude_usage.Unavailable) as e:
        print("Problem: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
