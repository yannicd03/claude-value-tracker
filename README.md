# claude-cockpit

A cockpit for Claude Code: the **cockpit mod** (a side pane with what Claude is
doing, your Linear tickets, and live usage-limit forecasts) and **cltrack**,
which measures what a Claude Code subscription actually delivers and detects
when the usage limits move.

Formerly `claude-value-tracker`; the cltrack data and config directories keep
that name (`~/.local/share/claude-value-tracker/`,
`~/.config/claude-value-tracker/`), so existing history carries over.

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
git clone git@github.com:yannicd03/claude-cockpit.git
cd claude-cockpit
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

## The cockpit mod

`mods/cockpit` is a Claude Code mod: a side pane with two views, switched by
the icons at its top right.

- **Tasks view** (`☑☐`): what Claude is doing now; the Linear tickets in
  progress or mentioned this session; the ones that need you (label `manual`,
  or blocking others); the project's next Linear issues; progress trackers for
  long jobs; the session's tasks; a digest of the last reply; and clickable
  `<copy>` / `<reply>` items from it.
- **Usage view** (`⣠⣶⣿`): the live 5-hour and weekly windows with usage so far,
  an even-pace line, the median path of recent windows and a projection to the
  reset, or (press `v`) each window's list-price size over time. Its data comes
  from `cltrack forecast --json`.

Load it in every session by adding the folder to `CLAUDE_CODE_PLUGIN_DIRS` in
the `env` block of `~/.claude/settings.json` (`:`-separated):

```json
"CLAUDE_CODE_PLUGIN_DIRS": "~/code/claude-cockpit/mods/cockpit"
```

Commands: `/cockpit` (alias `/sidebar`), `/better-usage [5h|week|budget]`
opens the usage view. See [`mods/cockpit/README.md`](mods/cockpit/README.md).
The checkout path and the `uv` binary are settings of the mod (`/config`).
Develop with `claude plugin validate mods/cockpit` and
`claude plugin test mods/cockpit`.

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
