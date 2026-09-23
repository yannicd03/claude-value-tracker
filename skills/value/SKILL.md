---
description: Show the Claude subscription value dashboard - delivered value, limit capacity, and drift. Use when asked about Claude usage, limits, quota, or whether the subscription is worth it.
---

# Value dashboard

Run the value-tracker CLI and present its output to the user **exactly as it
appears**. Do not re-derive, re-estimate, round, embellish, or replace any
figure.

```bash
cd "${CLAUDE_PLUGIN_ROOT}" && uv run cltrack value $ARGUMENTS
cd "${CLAUDE_PLUGIN_ROOT}" && uv run cltrack value --no-ingest --html --open
```

If `uv` is unavailable, use the bundled interpreter directly:

```bash
PYTHONPATH="${CLAUDE_PLUGIN_ROOT}/src" python3 -m cltrack.cli value $ARGUMENTS
PYTHONPATH="${CLAUDE_PLUGIN_ROOT}/src" python3 -m cltrack.cli value --no-ingest --html --open
```

Run the terminal command first, then run the HTML command with `--no-ingest
--html --open`. The HTML command prints the generated path; tell the user that
path after the browser opens.

## Pace and limit-trend cards

The HTML dashboard starts with one compact **Usage pace** card per reported
window, before “Is it worth it?”. Each card shows percentage used versus the
percentage of the window elapsed, time until reset, and a short summary of the
latest point. Positive deviation means usage is ahead of an even pace; negative
deviation means there is room to spare.

It also includes one **Limit trend** card per window kind with completed
windows. With an estimated capacity, the chart compares each window's implied
capacity with that baseline (skipping windows whose `p_end` is below 20). While
the capacity is insufficient, the card plots the per-window implied capacity in
dollars and shows the literal insufficient-data text as its caption; never
substitute a number, zero, dash, or estimate for that text.

The terminal output includes one line per usage-pace window, for example:

```text
5-hour pace: 46% used / 38% elapsed, +8 pts ahead, resets in 2h 46m
```

Preserve these generated lines exactly as printed.

## The one rule that matters

Figures shown as `insufficient data (n=..., need >= ...)` must be reported as
`insufficient data`. Never replace them with an estimate, a zero, a dash, or a
plausible-looking placeholder, and never fill one in from your own reasoning.

This tool exists to distinguish a real change in Claude's usage limits from
noise. A confident-looking number that was not earned from data defeats its
entire purpose, and the user cannot tell the difference by looking. Preserve
the CLI's timestamps, units, confidence intervals, sample counts and warnings
verbatim.

If the CLI reports the sampler is unhealthy, say so plainly — a stalled sampler
means the gauge history has a hole in it that cannot be backfilled later.
