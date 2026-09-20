# claude-value-tracker — Build Strategy

Companion to `SPEC.md`. What to build in what order, and why that order.

---

## The governing constraint

The gauge (utilization %) **is not persisted anywhere by Claude Code**. It exists
only in memory, in the status-line stdin of a running session, and on the
undocumented usage endpoint at the moment you ask.

Consequence: *every day without a sampler is a day of capacity history that can
never be recovered.* The drift-detection deliverable — the one that motivates
the project — needs 4-6 weeks of series before it can say anything with
confidence.

**So the build order is inverted from the interesting order.** The sampler, the
least interesting component, ships first and alone. Analysis is built while data
accumulates behind it.

---

## Phase 0 — Sampler + raw archive  ·  ~2 h  ·  **do this first**

Nothing but: a hook that every ≤5 min fetches the usage endpoint and appends the
**verbatim JSON** plus a timestamp to a local store, and an ingest pass that
walks `~/.claude/projects/**/*.jsonl` into the `requests` table.

No analysis, no rendering, no slash command. Deliberately dumb, so it can be
correct on day one and left running.

Also in Phase 0, because they are also perishable:
- Ingest the current transcript set **now** — Claude Code prunes sessions, so
  the retained ledger only reaches back a few weeks.
- Harvest the retro-gauge rejection events (`quotaLimits.status == "rejected"`,
  §2.4) — sparse, but each is a free, dated 100%-utilization datapoint, and the
  only pre-sampler capacity evidence that exists.
- Snapshot `stats-cache.json` (its `dailyActivity` reaches back further than any
  retained transcript).

**Exit:** samples accumulating, ledger ingested, archive append-only.

## Phase 1 — Spike: does the model hold?  ·  ~½ day  ·  after ~3 days of samples

Not a feature — an experiment, run in a notebook or throwaway script.

Plot `Δ utilization` against price-weighted `ΔW` for every sampled interval.
Fit §3.3's NNLS. Answer three questions:

1. Is the relationship linear? (If not, the whole capacity idea is wrong.)
2. Are the fitted weights the price ratios, uniform, or something else?
3. What is `Ĉ` for the 5-hour window, roughly, with what spread?

**This is the project's gate.** If R² < 0.9 on held-out windows, stop and
re-specify the unit model before building anything on top of `C`. Everything in
Phases 2-4 assumes this passed.

A useful side-effect: question 2's answer — the real weighting of cache reads
and output tokens against the limit — is *already* a valuable result, whatever
happens to the rest of the project. It tells you which token classes actually
burn quota, which is directly actionable for how to work.

## Phase 2 — `/limits now` and `/limits week`  ·  ~1 day

The daily-driver surface: current %, reset times, burn rate, projected
exhaustion, headroom expressed in *tokens* (which is the point — nothing else
shows that), plus the week's consumption by model and project.

Ships as a real plugin here: `.claude-plugin/plugin.json`, `commands/limits.md`,
installable through the standard plugin marketplace mechanism.

**Parser-fidelity test belongs to this phase** (acceptance criterion 3): the
*non-deduplicated* ledger must reproduce `stats-cache.json` exactly per
model-day, because that rollup itself does not deduplicate (SPEC §2.5). The
deduplicated ledger — what every downstream figure uses — must then be
materially smaller. If dedup removes nothing, dedup is broken.

## Phase 3 — `/limits value` and `/limits capacity`  ·  ~1 day

The subscription-value report, and the capacity estimate with its uncertainty
made explicit. Needs the Phase-1 answer and a pricing table with a dated
`effective_from`.

Blocking sub-task: **confirm long-context pricing** for 1M-context model
variants against the live pricing page (§3.1 open question). If >200K input
carries a premium, every dollar figure moves. Do not publish a value number
before this is settled.

## Phase 4 — `/limits drift`  ·  ~½ day build, weeks of waiting

Change-point detection over the `Ĉ` series. Build it early so it's ready when
the data is, but expect it to print `insufficient data` for a month.

Validate against a **synthetic series with a known injected step** — the only
way to test a detector when real change points are rare and unlabeled.

Annotate each candidate with the Claude Code `version` distribution on either
side, so a client-side accounting change (a new Claude Code build counting
tokens differently) isn't misread as a server-side limit change. That
distinction is the main failure mode of this deliverable.

---

## Standalone, with a seam to status-line tools

Status-line monitors for Claude Code already solve two hard parts — OAuth
credential resolution and the `limits[]` → per-model mapping after the
endpoint's schema change. Reimplement that logic here, but **do not depend on
another tool's runtime or read its caches**: a renderer's cache is tuned for a
live glance, not for durable records, and coupling a historical store to one
would write its artefacts into permanent history.

The natural division:

- **A status-line monitor** — *now*. Live, ephemeral, one glance, zero history.
- **claude-value-tracker** — *over time*. Durable ledger, capacity estimation,
  drift. Read-mostly, not on the render path.

The seam: once the tracker knows `Ĉ`, a status line could show headroom in
tokens instead of a bare percentage — a small, later integration, not a
dependency.

---

## Risks, ranked

| Risk | Impact | Mitigation |
|---|---|---|
| Shared quota pool (chat/Cowork) contaminates windows | biases `Ĉ` low | one-sided quantile estimator (§3.2); flag contaminated windows; the bias direction is known and constant, so *relative* drift survives it even if absolute `Ĉ` is soft |
| Usage endpoint schema drifts again | parser breaks; history unparseable | archive raw JSON on every sample; warn on unknown keys; parse defensively |
| Endpoint removed or auth changes | gauge dies | status-line stdin `rate_limits` as fallback; rejection events as last resort; the ledger keeps working regardless |
| Unit model isn't linear in price | capacity meaningless | Phase-1 gate before any dependent work |
| Too few windows near 100% | wide CIs, weak drift detection | prefer 7-day windows (always reach high utilization) over 5-hour ones for the estimate |
| Claude Code changes its token accounting | false drift signal | annotate change points with `cc_version` on each side |
| Transcript pruning | ledger gaps | ingest early, ingest often — Phase 0 |

---

## Decisions

**Settled 2026-09-20:**

1. **Standalone plugin.** Implements its own credential resolution and
   `limits[]` mapping; owns its store; does not read another tool's caches or
   depend on its runtime. Optional later seam: a status line renders headroom in
   tokens once `Ĉ` exists.
2. **Light hook + batch analysis.** The hook path does one thing — sample and
   append — with a zero-dependency, <20 ms budget. Capacity estimation, value
   accounting and change-point detection run as a batch pass invoked by the
   slash command, never on a tool call. `/limits now` stays instant by reading
   the last sample, not by computing.

**Still open:**

3. **Plan cost** — operator-supplied, since no endpoint exposes it. An
   approximate figure is good enough for every relative measure; the exact
   billed amount is needed before quoting an absolute value. Stored as
   `(amount, currency, effective_from)` with a dated FX rate, since list prices
   are USD (§3.5).
4. **Resolved: public.** The endpoint reverse-engineering is documented openly;
   no account-specific data, credentials or usage figures are committed.
