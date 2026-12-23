# Quotient

Use the Claude plan capacity you already pay for, before it resets.

- `claude_usage.py` prints how much of your weekly and 5-hour limits is used, and when each resets.
- `quotient.py` keeps a list of your own coding tasks and runs the next one when the weekly reset is near and enough of your limits is left.

You need Python 3, git, and [Claude Code](https://code.claude.com/docs) signed in with your Claude plan.

```
python3 claude_usage.py
python3 quotient.py add ~/path/to/repo "Write tests for the parser"
python3 quotient.py        # dry run: would the next task run now?
python3 quotient.py run    # asks before it starts anything
```

A run works on a separate copy of your repository and saves the result to a new `quotient/...` branch. It never pushes or merges. The limits and options are described at the top of each file.

This is an early version: real runs have only been tested with a simulated Claude so far. Quotient runs only your own work on your own plan, and is not affiliated with Anthropic.
