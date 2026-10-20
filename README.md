# claude-value-tracker

Measure what a Claude Code subscription actually delivers — and detect when the
usage limits move.

## The problem

Anthropic publishes **no absolute size** for Claude Code usage limits. The only
scale given publicly is relative, and the local API surface reports **only
percentages** — never a denominator. So two reasonable questions have no direct
answer:

1. **What is the subscription worth?** How much inference, at API list prices,
   does the plan actually deliver per month versus what it costs?
2. **Is the limit moving?** When a cap is quietly cut or expanded, by how much,
   and on what date?

## The idea

Two signals are available locally, and neither is useful alone:

| Signal | What it gives | Where it lives |
|---|---|---|
| **Ledger** | exact token counts per API request, per model | `~/.claude/projects/**/*.jsonl` |
| **Gauge** | % of the 5-hour / 7-day window consumed | OAuth usage endpoint + status-line stdin |

Joined, they yield the number nobody publishes:

> **Capacity** `C = Δ(ledger) / Δ(gauge)` — the tokens behind 100% of a window.

Tracking `C` over time is the whole product. Value accounting and drift
detection both fall out of it.

## Status

Phase 0 is implemented: the transcript ledger and the utilization sampler.
Capacity estimation, value reporting and change-point detection are specified
but not yet built. See [`SPEC.md`](SPEC.md) for the design and
[`STRATEGY.md`](STRATEGY.md) for the build order and why it runs in that order.

**The sampler ships first on purpose.** Claude Code persists the utilization
percentage nowhere, so every day without a sampler is capacity history that
cannot be reconstructed later.

## Two findings worth knowing even if you never run this

- **Claude Code's own usage statistics do not deduplicate.** Session resume,
  forking and subagent bridging replay the same assistant record into many
  transcript files. Summing transcripts naively reproduces `stats-cache.json`
  exactly — and overstates real usage by roughly 2× on an active install,
  because a quota is charged once per API request, not once per copy. Any tool
  that totals transcripts without deduplicating on `(requestId, message.id)`
  inherits that error.
- **The usage endpoint rate-limits its own callers.** If you already run a
  status-line monitor that polls it every ~60 s, a second poller at the same
  interval gets both throttled. This samples every 5 minutes by default, which
  is ample for windows measured in hours and days.

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone git@github.com:yannicd03/claude-value-tracker.git
cd claude-value-tracker
uv sync
uv run pytest -q
```

## Configure

Everything account-specific lives in a config file that is **never committed**:

```bash
cp config.example.toml ~/.config/claude-value-tracker/config.toml
$EDITOR ~/.config/claude-value-tracker/config.toml
```

Set the plan name, what you pay and the currency. Without them everything works
except the value report, which will tell you the plan cost is unset rather than
invent one.

## Live forecast: `/better-usage`

`mods/better-usage` is a Claude Code mod that charts the live 5-hour and
weekly windows in a pane. Each chart shows usage so far, an even-pace line,
the median path of your recent windows, and a projection to the reset. The
projection is a band between the window-average rate and the recent rate,
and it marks when the band crosses the cap. Where enough windows exist, it
also shows what 100% of a window is worth at API list prices. Its data
comes from `cltrack forecast --json`, which reads the gauge history and
never ingests transcripts.

Load it in every session by adding the folder to `CLAUDE_CODE_PLUGIN_DIRS`
in the `env` block of `~/.claude/settings.json` (`:`-separated):

```json
"CLAUDE_CODE_PLUGIN_DIRS": "~/.claude/mods/sidebar:~/code/claude-value-tracker/mods/better-usage"
```

Then type `/better-usage` (or `/better-usage 5h`, `week`, `budget`). In the
pane, `r` refreshes, `v` toggles between the pacing view and the value view,
and `p` toggles the past-window line.
The `budget` view charts each window's implied list-price size as a dot. Over
the dots it draws a rolling estimate across the last 12 windows, inside its
95% band, so a limit change shows up as the line moving. The line is dashed
while fewer than 12 windows are available. Before 12 windows exist, the
weekly header shows an early estimate from those available, with its count
and interval.
The checkout path and the `uv` binary are settings of the mod (`/config`).
Develop with `claude plugin validate mods/better-usage` and
`claude plugin test mods/better-usage`.

## Privacy

- The database stores **counts, model names, timestamps and project slugs only**
  — never message content. A test enforces this.
- The OAuth token is read, never logged, never written to the database, never
  persisted, and never refreshed — Claude Code owns that file.
- Nothing is uploaded anywhere. The only outbound request is to Anthropic's own
  usage endpoint, on your own account.
- Your ledger (`*.sqlite`) and your config (`config.toml`) are gitignored.

## License

MIT
