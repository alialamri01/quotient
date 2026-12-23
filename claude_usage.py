#!/usr/bin/env python3
"""Print how much of your Claude plan is used and when it resets.

    python3 claude_usage.py           # free: asks Claude Code for its /usage report
    python3 claude_usage.py --json    # same reading, for other programs
    python3 claude_usage.py --probe   # backup: sends one tiny Haiku prompt (uses a little quota)

It runs your own signed-in Claude Code and never touches your login or cookies.
Anything it can't read is reported as unknown, never as 0%.
Exit code: 0 = weekly usage and reset are known, 1 = they are not.
"""
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

WINDOWS = {"five_hour": "5-hour", "weekly": "weekly"}
REPORT_KINDS = {"session": "five_hour", "weekly_all": "weekly"}
PROBE_KINDS = {"five_hour": "five_hour", "seven_day": "weekly"}


class Unavailable(Exception):
    pass


def find_claude(path=None):
    home = os.path.expanduser("~")
    for c in [path] if path else [shutil.which("claude"), home + "/.local/bin/claude",
                                  "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]:
        if c and os.access(c, os.X_OK) and os.path.isfile(c):
            return os.path.abspath(c)
    raise Unavailable("Claude Code was not found. Install it, then run: claude auth login")


def clean_env():
    """Drop API keys and inherited session settings, so only the plan login is used."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_")) and k != "CLAUDECODE"}


def run_claude(claude, args, timeout=90):
    # An empty folder keeps project hooks and MCP servers out of the run.
    with tempfile.TemporaryDirectory() as empty:
        try:
            p = subprocess.run([claude] + args, cwd=empty, env=clean_env(), timeout=timeout,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            raise Unavailable("Claude Code did not answer within %d seconds" % timeout)
        except OSError as e:
            raise Unavailable("Claude Code could not be started: %s" % e)
    return p.stdout


def check_login(claude):
    try:
        status = json.loads(run_claude(claude, ["auth", "status", "--json"], timeout=30))
    except ValueError:
        raise Unavailable("could not read the Claude Code login status; try: claude update")
    if not status.get("loggedIn"):
        raise Unavailable("Claude Code is not signed in. Run: claude auth login")
    if status.get("authMethod") != "claude.ai":
        raise Unavailable("Claude Code is signed in with %r, not a Claude plan" % status.get("authMethod"))


def events(claude, prompt, *extra):
    out = run_claude(claude, ["-p", prompt, "--output-format", "stream-json", "--verbose",
                              "--strict-mcp-config", "--no-session-persistence"] + list(extra))
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def to_time(value):
    try:
        if isinstance(value, str):
            # Older Pythons reject some fractional seconds, so drop them.
            t = datetime.fromisoformat(re.sub(r"\.\d+", "", value).replace("Z", "+00:00"))
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        return datetime.fromtimestamp(value, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def window(percent, resets_at, now):
    """A validated {used_percent, resets_at}, or None if the reading can't be trusted."""
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        return None
    if not math.isfinite(percent) or percent < 0:
        return None
    reset = to_time(resets_at)
    if (resets_at is not None and reset is None) or (reset and reset <= now):
        return None
    return {"used_percent": round(percent, 1), "resets_at": reset}


def from_report(stream, now):
    found = {}
    for event in stream:
        limits = ((event.get("usage_report") or {}).get("rate_limits") or {}).get("limits") or []
        for row in limits:
            name = REPORT_KINDS.get(row.get("kind"))
            if name:
                found[name] = window(row.get("percent"), row.get("resets_at"), now)
    return found


def from_probe(stream, now):
    found = {}
    for event in stream:
        if event.get("type") != "rate_limit_event":
            continue
        windows = (event.get("rate_limit_info") or {}).get("unifiedWindows") or {}
        for key, name in PROBE_KINDS.items():
            w = windows.get(key)
            if w:
                used = w.get("utilization")
                is_number = isinstance(used, (int, float)) and not isinstance(used, bool)
                found[name] = window(used * 100 if is_number else None, w.get("resetsAt"), now)
    return found


def read_usage(claude_path=None, probe=False):
    now = datetime.now(timezone.utc)
    claude = find_claude(claude_path)
    check_login(claude)
    if probe:
        found = from_probe(events(claude, "Reply with: ok", "--model", "haiku", "--tools", ""), now)
    else:
        found = from_report(events(claude, "/usage"), now)
    return {"checked_at": now, "source": "probe" if probe else "usage_report",
            **{name: found.get(name) for name in WINDOWS}}


def describe(label, w):
    if w is None:
        return "%s: unknown" % label
    if w["resets_at"] is None:
        return "%s: %g%% used, no reset time given" % (label, w["used_percent"])
    when = w["resets_at"].astimezone()
    minutes = int((w["resets_at"] - datetime.now(timezone.utc)).total_seconds() // 60)
    days, hours, mins = minutes // 1440, minutes // 60 % 24, minutes % 60
    left = "%dd %dh" % (days, hours) if days else "%dh %dm" % (hours, mins)
    return "%s: %g%% used, resets at %s (in %s)" % (
        label, w["used_percent"], when.strftime("%a %b %d, %I:%M %p %Z"), left)


def main():
    ap = argparse.ArgumentParser(description="Show Claude plan usage and reset times.")
    ap.add_argument("--json", action="store_true", help="print JSON")
    ap.add_argument("--probe", action="store_true", help="send one tiny prompt instead (uses a little quota)")
    ap.add_argument("--claude", metavar="PATH", help="path to the claude program")
    a = ap.parse_args()
    error = None
    try:
        usage = read_usage(a.claude, a.probe)
    except Unavailable as e:
        error = str(e)
        usage = {"checked_at": datetime.now(timezone.utc), "source": None, "five_hour": None, "weekly": None}
    ok = bool(usage["weekly"] and usage["weekly"]["resets_at"])
    if not ok and not error:
        error = "Claude Code gave no usable weekly reading. Try: claude update" + ("" if a.probe else ", or --probe")
    if a.json:
        print(json.dumps(dict(usage, ok=ok, error=error), indent=2, default=lambda t: t.isoformat()))
    else:
        for name in ("weekly", "five_hour"):
            print(describe(WINDOWS[name], usage[name]))
        if error:
            print("Problem: " + error, file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
