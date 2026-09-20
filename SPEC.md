# claude-value-tracker — Specification

**Status:** Phase 0 implemented (ledger ingest + gauge sampler); analysis phases pending

---

## 1. Problem

Anthropic publishes **no absolute size** for Claude Code usage limits. The only
scale given publicly is relative (Pro ≥ 5× Free per 5-hour session; Max is 5× or
20× Pro). Limits have also changed repeatedly during 2026 (5-hour limits doubled
in May; a temporary +50% weekly boost replaced by a permanent +25%), and the
local API surface reports **only percentages**, never a denominator.

Two questions follow, neither answerable from anything Anthropic exposes:

1. **What is the subscription worth?** — how much API-list-price inference does
   the plan actually deliver per month, versus what it costs.
2. **Is the limit moving?** — when the cap is silently cut or expanded, by how
   much, and on what date.

Both become answerable by joining two signals that *are* available locally:

| Signal | What it gives | Where it lives |
|---|---|---|
| **Ledger** | exact token counts per API request, per model | `~/.claude/projects/**/*.jsonl` |
| **Gauge** | % of the 5-hour / 7-day window consumed, and reset time | OAuth usage endpoint + status-line stdin |

> **Capacity** `C = Δ(ledger) / Δ(gauge)` — the tokens behind 100% of a window.
> `C` is the number Anthropic doesn't publish. Tracking `C` over time *is* the
> product.

---

## 2. Data sources (verified empirically against a live Claude Code install)

### 2.1 Ledger — transcript JSONL

`~/.claude/projects/<slug>/<session-uuid>.jsonl`, plus subagent transcripts at
`<session-uuid>/subagents/agent-<id>.jsonl`. An active install accumulates
hundreds of files and hundreds of MB. Claude Code prunes older sessions, so the
retained history is bounded and starts some weeks back.

Every `type: "assistant"` line carries a `message.usage` block. Observed fields:

```json
{ "input_tokens": 2, "cache_creation_input_tokens": 6045,
  "cache_read_input_tokens": 9678,
  "cache_creation": { "ephemeral_5m_input_tokens": 6045, "ephemeral_1h_input_tokens": 0 },
  "output_tokens": 6, "output_tokens_details": {...}, "server_tool_use": {...},
  "service_tier": "standard", "inference_geo": "not_available",
  "iterations": ..., "speed": ... }
```

Joinable metadata on the same line: `timestamp`, `model`, `sessionId`,
`requestId`, `uuid`, `cwd`, `gitBranch`, `version` (Claude Code build),
`effort` / `perTurnEffort`, `isSidechain`, `apiBlockIndex`.
A `type: "cost-state"` line at session end carries `totalCostUSD`,
`modelUsage`, `totalDuration`.

### 2.2 Gauge — OAuth usage endpoint

`GET https://api.anthropic.com/api/oauth/usage`
Headers: `Authorization: Bearer <oauth access token>`, `anthropic-beta: oauth-2025-04-20`.
Undocumented; reverse-engineered. Observed response shape:

```json
{ "five_hour":  { "utilization": <float %>, "resets_at": "<ISO8601>" },
  "seven_day":  { "utilization": <float %>, "resets_at": "<ISO8601>" },
  "seven_day_opus": null, "seven_day_sonnet": null,
  "seven_day_fable": { "utilization": <float %>, "resets_at": "<ISO8601>" },
  "extra_usage": { "is_enabled": false, "monthly_limit": null, ... },
  "limits": [ { "kind": "weekly_scoped" | "session" | "weekly_all",
                "group": ..., "percent": 22, "resets_at": ...,
                "scope": { "model": { "id": null, "display_name": "Fable" } } } ] }
```

The plan tier is resolvable from the credential store (`rateLimitTier`, of the
form `default_claude_<tier>`).
The access token lives at `claudeAiOauth.accessToken` in `~/.claude/.credentials.json`.
Tokens expire; this tool reads them but never refreshes, rewrites or persists
them — Claude Code owns that file.

### 2.3 Gauge — status-line stdin (no API call)

Claude Code passes a `rate_limits` block to the status-line command, alongside
`cost_usd`, `context_window`, `prompt_cache`. Free, but only produced while a
status line runs, and it carries fewer buckets than the endpoint (observed:
`seven_day` only).

### 2.4 Retro-gauge — rate-limit rejection events

When a request is rejected for quota, the transcript persists:

```json
"quotaLimits": { "status": "rejected", "resetsAt": 1789869000,
                 "rateLimitType": "five_hour", "overageStatus": "rejected",
                 "unifiedRateLimitFallbackAvailable": false, ... }
```

**Each rejection is a hard 100%-utilization datapoint with a timestamp.** They
are sparse — a handful of windows in a typical retained transcript set — but
they are the only way to recover capacity estimates from *before* the tracker
starts sampling.

### 2.5 Aggregate backfill — `~/.claude/stats-cache.json`

Claude Code's own rollup: `dailyActivity`, `dailyModelTokens` (a single token
total per model-day) and `modelUsage` lifetime totals per model. It reaches
further back than the transcripts, which are pruned. `costUSD` is `0` throughout (the
subscription doesn't price requests) — so **we must price the ledger ourselves**.

> **Measured: this rollup does not deduplicate, and over-reports.**
> Summing every assistant record in every transcript file — counting replayed
> copies — reproduces `dailyModelTokens` **exactly** (ratio 1.000 on all 15
> intact days in the overlap; the only days below 1.0 are the three oldest,
> where sessions have been pruned). Deduplicating on `(requestId, message.id)`
> yields ~0.46× that figure, because session resume, forking and subagent
> bridging replay the same assistant record into many files — on the reference
> install, ~1.3 replayed copies per unique request, with individual requests
> appearing in as many as 30 files.
>
> A quota is charged server-side once per real API request, so **the deduped
> ledger is the spend measure and `stats-cache.json` is not**. Any tool that
> totals transcripts without deduping (including Claude Code's own stats)
> overstated usage by roughly 2.2× on the reference install. Using such numbers as `W`
> would inflate every capacity estimate by the same factor.

### 2.6 What does *not* exist

- No persisted utilization history. Claude Code stores the gauge nowhere except
  on rejection. **A sampler must be running to build the series** — this is the
  single time-critical part of the project.
- No token-denominated limit, anywhere, from any endpoint.

---

## 3. Measurement design

### 3.1 The limit unit

Limits are almost certainly not charged in raw tokens — output and cache-read
tokens cannot plausibly cost the same. The working hypothesis is that the limit
unit is **proportional to API list price**:

```
W(r) = Σ_k  price[model(r)][k] × tokens_k(r)
```

over `k ∈ {input, cache_write_5m, cache_write_1h, cache_read, output}`, with
the documented multipliers: cache write **1.25×** input (5m) / **2×** (1h),
cache read **0.1×** input (**0.025×** on Fable 5.1). Base rates per MTok
(cached from the `claude-api` skill, 2026-06-24): Opus 5 $5/$25, Sonnet 5
$2/$10, Haiku 4.5 $1/$5, Fable 5.1 $10/$50.

`W` is measured in dollars-of-list-price, which makes it directly reusable for
the value calculation. **The hypothesis is testable, and testing it is part of
the deliverable** (§3.3).

> **Open question — long-context premium.** When the configured model is a
> 1M-context variant, Whether >200K-token requests carry a price premium must
> be confirmed against the live pricing page before any dollar figure is
> published. If it does, `price[...]` becomes a function of request input size.

### 3.2 Capacity estimation

For each completed window `i` (5-hour or 7-day), let `W_i` be the ledger sum
over that window and `p_i` the final observed utilization percent:

```
Ĉ_i = W_i / (p_i / 100)
```

Two systematic distortions, both **one-sided**:

- **Shared pool.** Claude Code, claude.ai chat and Cowork draw on one quota.
  Usage outside Claude Code raises `p_i` without raising `W_i`, so `Ĉ_i` is
  biased **low** — never high.
- **Quantization.** `percent` is reported at ~1% resolution (±0.5% absolute).

Therefore the point estimator is **not the mean**. Use the *upper envelope*:
`Ĉ = quantile_q({W_i / p_i})` with `q ≈ 0.85-0.9`, over windows with `p_i ≥ 20`
(below that, quantization dominates). Report a bootstrap CI and the sample count
alongside every estimate; refuse to report a number below a minimum `n`.

### 3.3 Validating the unit model

Fit, by non-negative least squares over many windows:

```
p_i ≈ (1/C) · Σ_m Σ_k w_{m,k} · tokens_{m,k,i}
```

with weights free (normalised so input-tokens-on-Sonnet = 1). Compare fitted
`w` against the price ratios.

- weights ≈ price ratios → limits are price-weighted; the dollar value figure is sound.
- weights ≈ uniform → limits count raw tokens; the value figure must be restated.
- neither → report the fitted weights as the finding. They *are* the pricing of
  the subscription.

Gate: if the linear model's R² < 0.9 on held-out windows, stop and revisit
before building anything that depends on `C`.

### 3.4 Drift detection

Run binary-segmentation / CUSUM change-point detection over the `Ĉ_i` series,
separately per window kind (`five_hour`, `seven_day`, and per-model
`weekly_scoped`). Report each change point as: date, before, after, Δ%,
confidence, number of windows on each side. Annotate with the Claude Code
`version` distribution on each side, so a client-side accounting change can be
distinguished from a server-side limit change.

**This output is data-gated:** it needs on the order of 4-6 weeks of gauge
samples before it can claim anything. That is the reason the sampler ships first.

### 3.5 Value accounting

- **Delivered value** = Σ `W(r)` over the period, in USD at list price.
- **Plan cost** = read from the local config file (`config.toml`, gitignored;
  see `config.example.toml`) as `(amount, currency, effective_from)`. No
  endpoint exposes it, and nothing account-specific is ever committed. An
  approximate figure is fine for relative measures but not for a published
  absolute. When it is unset, the value report says so rather than guessing. Because list prices are USD and the plan is billed in EUR, the
  comparison converts using a **dated** FX rate stored alongside the cost row —
  never a live rate applied retroactively, or historical multiples will drift
  with the exchange rate instead of with usage.
- **Realized multiple** = delivered / cost.
- **Theoretical ceiling** = `Ĉ_7d` × (weeks in period) — value if the weekly
  limit were exhausted every week.
- **Utilization efficiency** = delivered / ceiling.
- Per-project and per-model breakdowns from `cwd` / `model`.

---

## 4. Product surface

Slash command `/limits`, with subcommands:

| Command | Output |
|---|---|
| `/limits` (= `now`) | current 5-hour and weekly %, reset times, burn rate, projected exhaustion, headroom in *tokens* using the current `Ĉ` |
| `/limits week` | this week's consumption: tokens, $-equivalent, by model and project, versus estimated capacity |
| `/limits value` | subscription value report — delivered $, realized multiple, ceiling, efficiency, month-over-month |
| `/limits capacity` | the estimate itself: `Ĉ` per window kind with CI, n, R² of the unit model, fitted weights vs price ratios |
| `/limits drift` | change-point report: detected limit changes with dates and magnitudes; "no change detected, n=…, sensitivity ±x%" when clean |
| `/limits export [--csv\|--json]` | raw ledger + gauge series for external analysis |

Every figure that rests on an estimate is printed **with its uncertainty**. A
number without enough data prints as `insufficient data (n=3, need ≥12)`, never
as a point estimate.

---

## 5. Architecture

```
claude-value-tracker/
├── .claude-plugin/
│   ├── plugin.json            # plugin manifest
│   └── marketplace.json       # standard plugin marketplace manifest
├── commands/limits.md         # the slash command
├── hooks/sample.py            # gauge sampler (SessionStart + PostToolUse + Stop)
├── src/cltrack/
│   ├── ingest.py    # transcript scan: incremental, offset-resumed, deduped
│   ├── gauge.py     # usage endpoint client, credential resolution, raw archive
│   ├── store.py     # SQLite
│   ├── pricing.py   # dated price table + multipliers
│   ├── estimate.py  # capacity, NNLS weight fit, bootstrap CIs
│   ├── detect.py    # change points
│   ├── report.py    # rendering
│   └── cli.py
├── tests/
└── pyproject.toml   # uv-managed
```

Python, `uv` throughout (`uv venv` / `uv add` / `uv run`) per house convention.
Runtime deps kept minimal (stdlib + numpy/scipy for the fits); the **hook path
must be zero-dependency and fast** — it runs on every tool call.

### 5.1 Storage

SQLite at `~/.local/share/claude-value-tracker/db.sqlite`.

| Table | Purpose |
|---|---|
| `requests` | one row per API request: `request_id` PK, `message_id`, `ts`, `model`, `session_id`, `project`, `is_sidechain`, token columns (input / cache_w5m / cache_w1h / cache_read / output), `service_tier`, `speed`, `effort`, `cc_version`, `src_file` |
| `gauge_samples` | `ts`, `kind`, `scope_model`, `percent`, `resets_at`, `source`, **`raw_json`** |
| `windows` | derived: `kind`, `scope`, `start_ts`, `end_ts`, `W`, `p_end`, `c_hat`, `contaminated` flag |
| `capacity_estimates` | `as_of`, `kind`, `scope`, `c_hat`, `ci_lo`, `ci_hi`, `n`, `method`, `r2` |
| `change_points` | `kind`, `scope`, `date`, `before`, `after`, `delta_pct`, `confidence` |
| `pricing` | `model`, `effective_from`, per-class rates, `source_url`, `fetched_at` |
| `ingest_state` | `path`, `inode`, `size`, `mtime`, `byte_offset` — append-only resume |
| `rejections` | retro-gauge 100% events from §2.4 |

**Privacy:** the DB stores counts, model names, timestamps and `cwd`-derived
project slugs. **No message content, ever.** Local-only; nothing is uploaded.

### 5.2 Sampling

- Hook writes at most one gauge sample per **300 s** (file-lock + a gate read
  from the store, never from a file mtime). The measured windows are 5 hours and
  7 days, so 5-minute resolution is far more than enough.
- **The usage endpoint rate-limits its own callers** (measured 2026-09-21: HTTP
  429 `rate_limit_error`). another status-line tool may already poll it about every 60 s for
  the same account — a status-line tool polling it every ~60 s is common — so a
  second sampler at 60 s is a competing poller and gets both throttled. Hence the 300 s default, a persisted
  exponential backoff on 429 (honouring `Retry-After`, 5 min → 1 h, jittered,
  reset on success), and a preference for the free status-line `rate_limits`
  path when the hook payload carries it — the endpoint is only called when that
  path did not supply the bucket and the last endpoint sample is stale.
- A 429 is an expected recoverable condition, not a malfunction, and is
  reported as such rather than as a broken sampler.
- Every response is archived **verbatim** in `gauge_samples.raw_json`, and
  unknown top-level keys raise a one-line warning in `/limits capacity`. The
  endpoint's schema has already changed once (§6) — retroactive re-parsing must
  stay possible.
- If the status line is running, prefer its stdin `rate_limits` (free) and fall
  back to the endpoint for buckets it omits.

---

## 6. Known hazards (all observed in practice, not hypothetical)

1. **Tool results are `type: "user"` lines**, not a distinct type. Any turn
   counting must exclude entries carrying `toolUseResult` / `tool_result`. This
   silently broke a Stop hook once.
2. **Usage-endpoint schema drift.** `seven_day_<model>` went `null` and was
   replaced by `limits[]` keyed on `scope.model.display_name` (`id` is `null`).
   Parse defensively; archive raw.
3. **Stale-cache trap.** A cache whose timestamp is rewritten on every render
   looks fresh while never actually refetching. Gate the refetch on the stored
   sample's own timestamp, never on a file's mtime.
4. **Don't read another tool's cache as a source of truth.** A shared,
   machine-wide cache keyed per session can serve stale values across sessions,
   and coupling a durable historical store to a renderer's cache would write
   those artefacts into permanent records. Sample independently.
5. **Duplicate assistant records.** Session resume, forking and `/compact` can
   replay earlier records into a new file. Dedup on `(request_id, message_id)`.
6. **Subagent spend is real spend.** `<session>/subagents/agent-*.jsonl` must be
   ingested; on the reference install they account for over half of all
   requests, so omitting them understates the ledger badly.
7. **Transcript pruning.** Claude Code deletes old sessions — the ledger starts
   some weeks back. Once ingested into SQLite the rows survive pruning, which
   is an argument for ingesting early and often.
8. **Shared quota pool** with claude.ai and Cowork (§3.2) — handled by the
   one-sided estimator, and surfaced as a `contaminated` flag per window.
9. **A silent sampler is worse than a loud crash.** The hook must always exit 0
   so it can never break a session — which means a broken sampler produces no
   error anyone sees, and utilization history cannot be backfilled, so the loss
   is permanent. Every sample attempt records its outcome in `sampler_health`,
   and `/limits` surfaces "sampler failing since <date>". Observed in review:
   the first hook build exited 0 while recording nothing at all.
10. **OAuth access tokens expire.** The sampler must distinguish an expired
   credential (HTTP 401/403 → tell the user to re-authenticate) from an
   unreachable endpoint. It deliberately does **not** refresh or persist tokens:
   Claude Code rewrites the credential file itself during normal use, and
   rewriting it from here risks breaking the user's auth.
11. **Model IDs churn.** `claude-opus-4-6/4-7/4-8/5`, `sonnet-4-6/5`, `fable-5-1`
   all appear in a single install's history. Unknown model ID → price lookup misses
   → fail loudly, never silently price at zero.

---

## 7. Acceptance criteria

1. `/limits` renders current state in < 300 ms warm, with no API call when a
   fresh sample (< 60 s) exists.
2. Ingest of a multi-hundred-MB transcript set completes in < 60 s cold, and an
   incremental run in < 1 s.
3. **Parser fidelity** (restated 2026-09-21 — the original wording wrongly
   treated `stats-cache.json` as ground truth to reconcile *to*; §2.5 shows it
   double-counts): summing the ledger **without** deduplication must reproduce
   `dailyModelTokens` exactly — ratio 1.000, not "within 1%" — on every
   model-day whose transcripts are intact. Days where sessions have been pruned
   fall below 1.0 and are excluded. The deduplicated ledger, which is what every
   downstream figure uses, must then be materially smaller; if dedup removes
   nothing, dedup is broken. Status: **met** (1.000 on 15/15 intact days).
4. `/limits capacity` reports `Ĉ` with a CI, `n`, and the unit-model R²; and
   states plainly which of the three §3.3 outcomes holds.
5. `/limits drift` correctly reports "insufficient data" until `n` suffices,
   and is validated against a synthetic series with a known injected step.
6. No message content is written to disk by any code path (test-enforced).
7. The hook adds < 20 ms to a tool call and never blocks or errors a session.
