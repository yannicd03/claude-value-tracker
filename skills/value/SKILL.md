---
description: Show the Claude subscription value dashboard - delivered value, limit capacity, and drift. Use when asked about Claude usage, limits, quota, or whether the subscription is worth it.
---

# Value dashboard

Run the value-tracker CLI and present its output to the user **exactly as it
appears**. Do not re-derive, re-estimate, round, embellish, or replace any
figure.

```bash
cd "${CLAUDE_PLUGIN_ROOT}" && uv run cltrack value $ARGUMENTS
```

If `uv` is unavailable, use the bundled interpreter directly:

```bash
PYTHONPATH="${CLAUDE_PLUGIN_ROOT}/src" python3 -m cltrack.cli value $ARGUMENTS
```

The argument `html` means: run the same command with `--html --open` and report
the generated path.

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
