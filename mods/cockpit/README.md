# cockpit

A Claude Code mod: a side pane that shows what Claude is doing and what is next, plus a usage view of your plan limits. It also turns `<copy>` and `<reply>` tags in Claude's replies into things you can click.

## The pane

Two views. The button at the top right, a two-row braille icon beside NOW, switches between them. It shows the view a press switches to: a line chart for the usage view, a clipboard for the tasks view.

**Tasks view**, from top to bottom:

- **NOW**: a dot and a word. Green means ready, orange means working (with the request and the current step), red means blocked: waiting on your OK or an answer, or stopped by an error.
- **WORKING ON**: Linear issues that are in progress, plus issue ids you typed this session (`YAN-12`).
- **Counters**: `commit push wiki docs`, each with the number of messages since that last happened. Click one to ask Claude to do it; your draft in the prompt box becomes the notes.
- **NEEDS YOU**: open Linear issues only you can do (label `manual`), and blockers (an issue that blocks another, or is urgent). Click `you` to tell Claude you did it and have it verify; click `blocks` to work on it.
- **OPEN QUESTIONS**: questions Claude asked you in earlier replies that you haven't answered yet. After each reply, Haiku checks which ones your messages or the reply settled and which new ones the reply asks. Click a question to quote it into the prompt (`Re: "…" — `) and type your answer after it. `[x]` drops it. The list lasts for the session only, holds at most 8, and forgets questions after 24 hours.
- **PROGRESS**: trackers for long jobs, which Claude sets up with the `progress` tool. The cockpit follows each tracker's log and process. At every turn's end it lints them:
  - It restarts a stopped poll, ends a tracker whose process is gone, and prunes old finished ones.
  - It flags a stale log, a stalled reading, or a tracker nobody updates.
  - The line under the reply shows `progress ✓` or the problem, the header shows `⚠ n`, and Claude is told once.
- **LINEAR**: the project's next open issues, in progress first, then by priority. Click an issue to work on it. `⟲` re-reads Linear. When the project has milestones, `‹ ›` step through them (then `No milestone` and `All`), and `⟲` goes back to the current one.
- **TASKS**: Claude's task list for this session.
- **REPLIES / COPY**: the last reply's `<reply>` answers (click to add one to the prompt) and `<copy>` values (click to copy).

**Usage view**: charts of the 5-hour and weekly limit windows, with the path extrapolated to the cap. It comes from `cltrack forecast` in the claude-cockpit checkout. The `r`, `v` and `p` keys refresh, switch between the pacing and value views, and show or hide past windows.

## Commands

- `/cockpit` opens the pane. `/cockpit usage` and `/cockpit tasks` switch the view.
- `/cockpit linear <project>` pins the Linear project, by name or `P-YAN-…` id. Without a name it unpins, and the project is matched to the folder name again.
- `/sidebar …` is the old name of `/cockpit`, with the same subcommands. It is registered a moment after the session starts, and only if no other plugin has `/sidebar`, so the old `sidebar` mod keeps its own command while it is still loaded.
- `/better-usage [5h|week|both|budget]` opens the usage view.

## Tags in replies

The mod adds a short, fixed section to the system prompt. It asks Claude to:

- wrap a short literal you will likely copy (a command, a path, a URL, an id) in `<copy>…</copy>`;
- put longer things you will paste elsewhere (a multi-line command, a message or email it drafts for you) in a code fence wrapped in `<copy>`;
- follow a question with a few likely answers, each in `<reply>…</reply>`.

In the transcript each tag becomes a button: `↩ answer` adds the answer to the prompt box, `⧉ copy: value` copies the value, and a `<copy>` wrapped around a whole code fence gets a `⧉ copy` button under the fence. A pressed button turns green with a ✓ (`✓ copied`, `✓ answer · in prompt`), the same row in the pane's REPLIES or COPY section gets a ✓, and a toast confirms it.

They are buttons, not links, because a terminal without hyperlink support (tmux, herdr) prints a link as `text (url)` and keeps the click for itself.

## Loading it

Point Claude Code at this folder:

```sh
export CLAUDE_CODE_PLUGIN_DIRS=~/code/claude-cockpit/mods/cockpit
```

`claude --plugin-dir ~/code/claude-cockpit/mods/cockpit` works for a single session.

## Options

Set these in `/config` under cockpit:

- `repo`: the claude-cockpit checkout that `cltrack` runs from. Default `~/code/claude-cockpit`.
- `uv`: the `uv` binary used to run `cltrack`. Default `uv`.

Linear data comes from the session's Linear MCP server (`plugin:product-management:linear`), from team `YAN`. If the server is still connecting at session start, LINEAR shows `connecting to Linear…` and retries after 5, 15 and 45 seconds.
