# TOAST

**Token Optimizer And Scheduler for Tasks.** Use the Claude plan capacity you already pay for, before your limits reset and it's toast.

- `claude_usage.py` prints how much of your weekly and 5-hour limits is used, and when each resets.
- `toastq.py` keeps a list of your own coding tasks and runs the next few, one after another, when the weekly reset is near and enough of your limits is left.

You need Python 3, git, and [Claude Code](https://code.claude.com/docs) signed in with your Claude plan.

```
python3 claude_usage.py
python3 toastq.py add ~/path/to/repo "Write tests for the parser"
python3 toastq.py        # dry run: would anything run now?
python3 toastq.py run    # shows the next tasks (up to 5) and asks once

python3 test_toastq.py   # tests, with a simulated Claude: uses none of your plan
```

Usage is read again before every task. The run stops at a reserve that starts at 20% and shrinks as the weekly reset gets closer, so you keep some room for yourself early on and waste less at the end.

Each task works on a separate copy of your repository and saves its result to its own `toast/...` branch. TOAST never pushes or merges. The limits and options are described at the top of each file.

This is an early version: single tasks have run for real, but runs of several tasks have only been tested with a simulated Claude. TOAST runs only your own work on your own plan, and is not affiliated with Anthropic.
