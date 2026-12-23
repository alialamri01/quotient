#!/usr/bin/env python3
"""Spend leftover Claude quota on your own queued coding tasks.

    python3 quotient.py add ~/Github/myproject "Write tests for the parser"
    python3 quotient.py list
    python3 quotient.py remove 1
    python3 quotient.py                   # dry run: would anything run right now?
    python3 quotient.py run               # show the next tasks, ask once, then run them in order
    python3 quotient.py run --tasks 2     # at most 2 tasks (default 5)
    python3 quotient.py run --hours 48    # start up to 48 hours before the reset

Rule, checked again before every task: start it only if the weekly reset is under --hours
away (default 12) and enough is left.
  - Weekly: the reserve is --keep percent (default 20) at the start of that window and shrinks
    evenly toward the reset, but never below 3. By default: 20% at 12 hours, 10% at 6, 5% at 3.
  - 5-hour: the reserve stays at --keep, so you can still use Claude yourself.
  - If paid usage credits are on, the weekly reserve doesn't shrink.
If a reading is missing, the answer is always no.

What a run does with each task:
  - works in a temporary copy (a git worktree) of your last commit, so your folder is untouched
  - lets Claude read and edit files there, with no shell, web or connectors
  - stops at --budget (estimated API-price dollars, default 1) or --minutes (default 30)
  - commits the result to a new quotient/... branch, and never pushes or merges
Your yes covers only the tasks on screen. Each one starts from your last commit and doesn't see
the others' changes. The run stops early if Claude fails, the week resets, or you press Ctrl-C.

Tasks live in ~/quotient-tasks.txt, one per line: folder | task
Lines starting with # are skipped. Keep claude_usage.py in the same folder as this file.
Exit code: 0 = would run / ran, 1 = nothing ran, 2 = a task didn't finish or something needs fixing.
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
LOWEST_RESERVE = 3  # readings are whole percents, and a task that has started can use a few more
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


def weekly_reserve(hours, keep, away, credits):
    """The weekly percent to leave unused: keep at the start of the window, shrinking toward the reset."""
    if credits:
        return keep  # running out could cost real money, so leave the full margin
    return round(max(keep * min(away / hours, 1), min(keep, LOWEST_RESERVE)), 1)


def decide(usage, hours, keep, now, credits=False):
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
    reserve = weekly_reserve(hours, keep, away, credits)
    for label, w, floor in (("weekly", weekly, reserve), ("5-hour", session, keep)):
        left = round(100 - w["used_percent"], 1)
        if left <= floor:
            return False, "only %g%% of the %s limit is left (keeping %g%%)" % (max(left, 0), label, floor)
    return True, "the weekly reset is %.1f hours away and %g%% is left (keeping %g%% for now)" % (
        away, round(100 - weekly["used_percent"], 1), reserve)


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


def check(hours, keep, most):
    """Print the reading, the decision and the next tasks. Returns what a run needs."""
    queue = load_tasks()
    if not queue:
        print('No tasks yet. Add one: python3 quotient.py add FOLDER "what to do"')
        return False, None
    tasks = queue[:most]
    for folder, _ in tasks:
        check_folder(folder)
    claude, usage, credits = read_usage()
    print(claude_usage.describe("weekly", usage.get("weekly")))
    print(claude_usage.describe("5-hour", usage.get("five_hour")))
    go, reason = decide(usage, hours, keep, datetime.now(timezone.utc), credits)
    print("\n%s: %s." % ("WOULD RUN" if go else "WOULD WAIT", reason))
    print("Next %s:" % ("task" if len(tasks) == 1 else "%d tasks, in order" % len(tasks)))
    for n, (folder, task) in enumerate(tasks, 1):
        print("  %d. %s\n     %s" % (n, task, folder))
    if len(queue) > most:
        print("  (%d more on the list, not part of this run)" % (len(queue) - most))
    return go, (claude, tasks, usage, credits)


def git(folder, *args):
    """Run a git command in folder and return its stripped output; raise Problem on failure."""
    # Hooks are off: the copy may hold hook scripts that Claude has just edited.
    p = subprocess.run(["git", "-C", folder, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
                       + list(args), stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if p.returncode:
        raise Problem("git %s failed: %s" % (args[0], (p.stderr or p.stdout).strip()))
    return p.stdout.strip()


def ask_claude(claude, copy, task, model, budget, minutes):
    """Returns (outcome, summary, estimated cost or None).

    The outcome is "finished", "capped" (hit the dollar or time cap), "failed" or "stopped" (Ctrl-C).
    """
    args = [claude, "-p", "Task: " + task, "--output-format", "json", "--model", model,
            "--tools", TOOLS, "--permission-mode", "acceptEdits", "--append-system-prompt", RULES,
            "--max-budget-usd", "%g" % budget, "--setting-sources", "", "--strict-mcp-config",
            "--no-session-persistence"]
    try:
        p = subprocess.run(args, cwd=copy, env=claude_usage.clean_env(), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=minutes * 60)
    except subprocess.TimeoutExpired:
        return "capped", "Stopped after %g minutes." % minutes, None
    except KeyboardInterrupt:
        return "stopped", "Stopped by you.", None
    try:
        result = json.loads(p.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        return "failed", "Claude Code failed: %s" % ((p.stderr or p.stdout).strip()[-500:] or "no output"), None
    finished = p.returncode == 0 and result.get("subtype") == "success" and not result.get("is_error")
    summary = result.get("result") or "; ".join(map(str, result.get("errors") or []))
    if result.get("subtype") == "error_max_budget_usd":
        return "capped", "Stopped at the $%g cap." % budget, result.get("total_cost_usd")
    return "finished" if finished else "failed", summary or "Claude gave no summary.", result.get("total_cost_usd")


def run_task(claude, folder, task, number, model, budget, minutes):
    """Run one task on its own branch. Returns (outcome, estimated cost or None, base commit, branch or None)."""
    # The number keeps names apart when two tasks start in the same second.
    stamp = "%s-%d" % (datetime.now().strftime("%Y%m%d-%H%M%S"), number)
    slug = re.sub(r"[^a-z0-9]+", "-", task.lower())[:40].strip("-") or "task"
    branch = "quotient/%s-%s" % (stamp, slug)
    copy = os.path.join(COPIES, "%s-%s" % (os.path.basename(folder.rstrip("/")), stamp))
    base = git(folder, "rev-parse", "--short", "HEAD")
    os.makedirs(COPIES, exist_ok=True)
    git(folder, "worktree", "add", "-b", branch, copy, "HEAD")
    # Closed before starting: a task that fails or crashes must not run again every night.
    close_task(load_tasks().index((folder, task)) + 1, "started %s on %s" % (stamp, branch))
    print("Running on branch %s. Press Ctrl-C to stop." % branch, flush=True)
    outcome, summary, cost = ask_claude(claude, copy, task, model, budget, minutes)
    finished = outcome == "finished"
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
    if not finished:
        print("This task is off the list now. Add it again to retry it.")
    return outcome, cost, base, branch if changed else None


def print_change(before, after):
    """Print how far each limit moved between two readings."""
    for name, label in (("weekly", "weekly"), ("five_hour", "5-hour")):
        if before.get(name) and after.get(name):
            print("%s: %g%% -> %g%% used" % (label, before[name]["used_percent"], after[name]["used_percent"]))


def may_start(usage, credits, first_usage, first_credits, hours, keep):
    """decide(), plus what must not have changed since you said yes."""
    now = datetime.now(timezone.utc)
    go, reason = decide(usage, hours, keep, now, credits)
    if go and credits and not first_credits:
        return False, "paid usage credits were switched on after you said yes"
    if go and (usage["weekly"]["resets_at"] - first_usage["weekly"]["resets_at"]).total_seconds() > 3600:
        return False, "the week has reset since you said yes"
    return go, reason


def run_all(claude, tasks, first_usage, first_credits, a, results):
    """Run the approved tasks in order, adding each to results. Returns why it stopped early, or None."""
    for n, (folder, task) in enumerate(tasks, 1):
        print("\n--- Task %d of %d: %s" % (n, len(tasks), task), flush=True)
        if (folder, task) not in load_tasks():
            print("Skipped: it is no longer on the list.")
            continue
        check_folder(folder)
        _, usage, credits = read_usage()
        go, reason = may_start(usage, credits, first_usage, first_credits, a.hours, a.keep)
        print("%s: %s." % ("OK to start" if go else "Not started", reason))
        if not go:
            return reason
        result = run_task(claude, folder, task, n, a.model, a.budget, a.minutes)
        results.append((folder, task) + result)
        if result[0] == "stopped":
            return "you pressed Ctrl-C"
        if result[0] == "failed":
            return "Claude failed on a task, so the next ones would probably fail too"
    return None


def run(a):
    """Show the next tasks, ask once, then run them until the rule says stop."""
    go, plan = check(a.hours, a.keep, a.tasks)
    if not go:
        print("Nothing was started.")
        return 1
    claude, tasks, usage, credits = plan
    folders = [folder for folder, _ in tasks]
    for folder in sorted(set(folders)):
        if git(folder, "status", "--porcelain"):
            print("Note: %s has uncommitted changes. Tasks won't see them." % folder)
        if folders.count(folder) > 1:
            print("Note: tasks in %s don't see each other's changes, so their branches may conflict." % folder)
    if credits:
        print("Warning: usage credits are ON. If your plan runs out mid-task, this could cost real money.")
    print("Limits:    %s, about $%g of usage at API prices and %g minutes per task" % (a.model, a.budget, a.minutes))
    if len(tasks) > 1:
        print("           so at most about $%g and %g minutes in all" % (a.budget * len(tasks), a.minutes * len(tasks)))
    try:
        answer = input("\nRun %s now? [y/N] " % ("this task" if len(tasks) == 1 else "these %d tasks" % len(tasks)))
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Nothing was started.")
        return 1

    results, broken = [], False
    try:
        stopped = run_all(claude, tasks, usage, credits, a, results)
    except KeyboardInterrupt:
        stopped = "you pressed Ctrl-C"
    except (Problem, claude_usage.Unavailable) as e:
        stopped, broken = str(e), True

    finished = sum(r[2] == "finished" for r in results)
    print("\n=== %d of %d tasks finished ===" % (finished, len(tasks)))
    if stopped:
        print("Stopped early: %s" % stopped)
    for folder, task, outcome, cost, base, branch in results:
        print("\n%s: %s" % (outcome.capitalize(), task))
        if branch:
            print("  Review:  git -C '%s' diff %s %s" % (folder, base, branch))
            print("  Discard: git -C '%s' branch -D %s" % (folder, branch))
        else:
            print("  No files were changed.")
    if results:
        costs = [r[3] for r in results if r[3] is not None]
        unknown = len(results) - len(costs)
        print("\nEstimated size: $%.2f at API prices (not a bill)%s" % (
            sum(costs), ", plus %d of unknown size" % unknown if unknown else ""))
        try:
            print_change(usage, read_usage()[1])
        except (claude_usage.Unavailable, KeyboardInterrupt) as e:
            print("Usage after the run is unknown: %s" % (e or "stopped by you"))
    if broken or finished < len(results):
        return 2
    return 0 if results else 1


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


def count(text):
    """An argparse type: a whole number, 1 or more."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def main():
    """Parse the command line and dispatch the command. Returns the exit code."""
    ap = argparse.ArgumentParser(description="Spend leftover Claude quota on your own queued tasks.")
    ap.set_defaults(hours=12, keep=20, tasks=5)
    sub = ap.add_subparsers(dest="command")
    add = sub.add_parser("add", help="add a task")
    add.add_argument("folder")
    add.add_argument("task")
    sub.add_parser("list", help="show the tasks in order")
    remove = sub.add_parser("remove", help="take a task off the list")
    remove.add_argument("number", type=int)
    runner = sub.add_parser("run", help="run the next tasks, after asking you once")
    runner.add_argument("--budget", type=positive, default=1, help="cap per task, in estimated API-price dollars")
    runner.add_argument("--minutes", type=positive, default=30, help="time limit per task")
    runner.add_argument("--model", default="sonnet")
    for p in (ap, runner):
        p.add_argument("--hours", type=positive, default=argparse.SUPPRESS,
                       help="start only this close to the weekly reset (default 12)")
        p.add_argument("--keep", type=percent, default=argparse.SUPPRESS,
                       help="percent to leave unused; the weekly part shrinks toward the reset (default 20)")
        p.add_argument("--tasks", type=count, default=argparse.SUPPRESS,
                       help="most tasks in one run (default 5)")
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
            go, _ = check(a.hours, a.keep, a.tasks)
            print("(Dry run: nothing was started or changed.)")
            return 0 if go else 1
        return 0
    except (Problem, claude_usage.Unavailable) as e:
        print("Problem: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
