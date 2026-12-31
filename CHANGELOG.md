# Changelog

## 2.6.1 — 2026-12-31

- Gemini Titanium (limited to approved cyber defense partners) is never routed.

## 2.6.0 — 2026-12-29

- Optional `audit` routes for Claude Code → Codex and Codex → Claude Code. Off by default.
  Enable per folder or use `--global` with folder exceptions. A local prompt hook captures
  marked requests or all eligible turns before the writer responds. Choose a concurrent
  requirements check plus a final review, or just the final review. Sharing Git changes requires
  `--diff`. See [AUDIT.md](AUDIT.md) before enabling cross-provider sharing.
- `lanes audit status`, `list`, `show` and `watch` expose the route and independent results.
  The install command advertises the option without activating it. Codex hook registration is separate.

## 2.5.4 — 2026-12-28

- The "agy reads only its working directory" warning no longer appears for a path that reaches the working directory or
  an `--add-dir` directory through a symlink. On macOS this hit every path under `/tmp` and `/var`.
- Tests: the Ctrl-C test sends a real signal, so it passes on Python 3.15.

## 2.5.3 — 2026-12-26

Lanes sees one Qwen model, the one set in Qwen Code's settings, so that model now decides which jobs Qwen takes:

- A Flash model (such as `qwen3.8-flash`) takes T0 jobs instead of T1.
- A Max model (such as `qwen4-max`) takes T2 jobs as well as T1. Qwen had no T2 lane before.
- Coder and Plus models stay T1.
- Qwen image and speech models are no longer routed.

## 2.5.2 — 2026-12-23

- Kimi K3.2 Flash (`k3.2-flash`) is now routed as a T0 model, ahead of K2.7 Code HighSpeed. Before this, its higher
  version number made lanes pick it for T1 and T2 jobs instead of K3.1 Pro.

## 2.5.1 — 2026-12-22

- Cursor no longer routes Claude Sonnet or GPT Sol. On Cursor's current plans these third-party models are billed
  from prepaid credit from the first request, so a lane could spend money without asking. Cursor's T0/T1 lanes
  (Auto, Composer) are unchanged, and Cursor no longer takes T2 jobs.

## 2.5.0 — 2026-12-20

Fixes from real use on Windows (Claude Code lead, codex write lanes, agy reviews, 16-20 Dec 2026).

### Lanes commit, and lanes' own git is pinned
- `lanes run --commit [--commit-message M]` (or `"commit": true` in config.json): a write job that ends `done` is
  committed by lanes in its worktree, outside the worker's sandbox, with hooks off. Default subject: the answer's first
  prose line. The status line shows `committed=<sha> base=.. head=.. ahead=N`. A failed commit makes the job `partial`.
  Workers still get no git metadata (codex cannot write the worktree's `index.lock`), and the preamble now tells write
  workers not to try committing.
- Every git call lanes makes on a lane worktree pins the admin dir recorded when the worktree was made (meta `gitdir`),
  with hooks, fsmonitor, external diff and textconv off and `GIT_CEILING_DIRECTORIES` set. A worker that rewrites or
  removes `<wt>/.git` fails the job instead of steering lanes' git. A worktree holding a symlink or junction is not
  committed; a nested repository is not committed as a gitlink.

### Results that say what happened
- When the codex sandbox refused commands (`codex exec` rejects every approval request), the status line says
  "sandbox refused N command(s)", `done` included. It is a warning, not a verdict: codex usually works around a refusal
  (44 of 119 real `done` write jobs had one). A plain access-denied the worker did not escalate is not counted.
- A model the CLI does not know is `failed` ("model not found", hint `lanes discover --refresh`) instead of a bare exit code or "empty answer".
  A model that rejects `--effort` is re-run once without it. Both only count when the run gave no answer or failed.
- Non-`done` lines name the reason: `timeout after N s` (paused time not counted), `exit code N`, `killed or died`,
  `commit failed: ...`. `--timeout` defaults to config `timeouts` (`"codex:write"`, `"codex"`, `"write"`), else 1800 s.
- When an answer ends with a ```` ```json ```` block it is saved as `answer.json`; `lanes wait <id> --field PATH`
  prints just that value. `wait`/`run` report `lane` (the worktree id `--resume` takes) and `git` (`base`, `head`,
  `ahead`, `dirty_files`).
- `lanes pick --kind review` warns when no pool other than the author's is left.

### Process control
- `jobs/<id>/pid` holds the CLI's pid. `lanes ps` lists running lanes with their whole process tree and CPU time
  (MCP servers and test binaries the CLI started included).
- `lanes pause [id]` / `unpause [id]` freeze and thaw a lane's tree (Windows `NtSuspendProcess`, POSIX `SIGSTOP`);
  `lanes quiesce` / `unquiesce` do every lane. The timeout clock stops while a job is paused. The lanes wrapper is never
  frozen, only the CLI the wrapper started and its descendants.
- `--priority below-normal` (or `"priority"` in config.json) starts the CLI and its children at lower CPU priority.

### Worktree lifecycle
- `lanes gc [ID...] [--unmerged] [--dry-run]` removes lane worktrees whose branch is merged into the lead's branch
  (and marks their unmarked jobs `used`; `--unmerged` removes clean unmerged ones and marks them `wasted`). Running
  worktrees are kept. Links inside are removed without being followed.
- gc removes a worktree only when its work is provably elsewhere: merged by ancestry, or every file the lane changed is
  identical in the target (squash merges count). It keeps worktrees that are dirty, detached, not verifiable, hold a
  nested or bare repository, a staged submodule pointer or files in an uninitialized submodule dir, and it never runs
  `git worktree remove` or `prune` (git would follow the worker-writable `.git` file / touch other worktrees).
  `lanes gc ID...` limits it to named worktrees; the cache is shared, so name them with `--unmerged`.
- Known limits: gc does not lock against a `lanes run --resume` started in the same worktree while it runs, and a
  process that renames directories inside the worktree during gc could race the link checks. On POSIX a worker helper
  that left the CLI's process group can outlive the job (on Windows the job object ends it).
- `lanes sync <worktree id> [--onto REF]` merges the lead's branch into a lane worktree; conflicts are aborted and listed.
- `lanes ledger` points at `gc` when jobs are unmarked.

### Directory access (Windows-verified)
- `lanes run --add-dir PATH` (repeatable): writable for codex write lanes (e.g. a shared `CARGO_TARGET_DIR`), readable
  for agy read lanes (agy reads only its cwd otherwise; in write modes agy would make it editable, so it is ignored with
  a note). Refused: empty values, drive-relative Windows paths (`D:build`, `\\foo`), and anything overlapping the lanes
  cache or install dir. Relative values resolve against the job's cwd.
- Workers may read any path the task names; writes stay in the cwd and the `--add-dir` dirs. agy prints a warning
  when a prompt names absolute paths it cannot read.
- agy: `--effort` is left out for models listed in `no_effort_models` (`gemini-pro-orchestrator*`) and for the value
  `default`, in runs and in the discovery probe.
- When `rg` is not on PATH the preamble names Select-String/findstr (Windows) or grep (POSIX).
- Tests run on Windows without the `tzdata` package.

## 2.3.3 — 2026-12-19

- Gemini Helium (`gemini-helium`, released 2026-12-18) is a T0/T1 lane ahead of Hydrogen: Google positions it for
  speed and high-volume work, with stronger results at lower latency and cost than Hydrogen. Before, the broad
  Gemini rule treated it as a T1/T2 model, so cheap T0 jobs never used it and a T2 review could land on it.

## 2.3.2 — 2026-12-17

- Kimi: `k3-256k` (the 256K-context K3 variant, retiring 2026-12-18) is no longer routed. Its "256" read as a
  newer version than K3.1, so a Kimi T2 job (or a T1 job, when `kimi-for-coding` is not listed) could land on it
  instead of `k3.1-pro`.
- Gemini Decision models (`gemini-decision-2`) are never routed: they return yes/no scores, not text, so the broad
  Gemini rule must not hand them T1/T2 jobs.

## 2.3.1 — 2026-12-16

- Gemini 4 Carbon (Google's strongest and costliest Gemini 4 model) is a T2-only lane and comes after Argon and
  Neon, so neither a T1 job nor a routine T2 review lands on it while a cheaper Gemini 4 model is listed. Hydrogen
  stays T0/T1, as Google positions it.
- GLM: the guessed `glm-*-air*` rule is gone; `glm-*-flash*` (GLM-5.3-Flash, FlashX) stays the cheap T0 lane, as
  Z.ai documents it (about 3x the Coding Plan quota of GLM-5.3).

## 2.3.0 — 2026-12-16

- New model versions are routed the day your CLI lists them. `capabilities.json` rules name model families
  (`gpt-*-sol*`, `gemini-*-flash*`, `grok-*`) instead of exact versions, and `pick` takes the newest model of the
  cheapest rule for the tier. Before, a new version matched no rule and was never used, and when the listed
  versions were retired the pool silently dropped out of `pick`; ChatGPT T2 jobs also went to the oldest Sol model
  (`gpt-5.6-sol`) instead of `gpt-6.2-sol`.
- A model belongs to the first rule of its pool that matches it. A T1 job no longer lands on a Flash model through
  the broad Gemini rule, and a rule with no tiers keeps legacy, gated and Live-only slugs out of routing.
- Rules updated for Dec 2026 across every pool: GPT-6.x Luna/Terra/Sol/Astra, Gemini 4 (Flash and Hydrogen as the
  cheap lanes; `gemini-4-live` excluded), Claude 5.5 on agy and Cursor, Composer, Kimi K3.x, GLM 5.x, Grok 4.7
  (retired Grok slugs excluded), Qwen.
- Probes use the cheapest model the rules route instead of a pinned model that can be retired, so a probe no longer
  falls back to whatever model the CLI lists first.
- `lanes unmapped [--ack]`: models a pool lists that no rule covers, with a prefilled GitHub issue link (model,
  pool and CLI names only). `discover` and `pick` mention them in one stderr line; the agent asks you once, after
  your task, whether to report them, and `--ack` keeps them from being raised again. Nothing to configure.

## 2.2.0 — 2026-12-13

- Native Windows support, no WSL needed. `install` writes `lanes.cmd` (cmd, PowerShell) and an extensionless `lanes`
  (Git Bash) into `~/.local/bin` and links the skill folders as junctions, so no admin rights or Developer Mode. Agents
  run in a job object (killing lanes ends them and everything they started), Ctrl-C stops a foreground job, npm CLIs
  such as `codex` start as `node <script>` so a prompt reaches them intact, and lanes refuses to pass a prompt through
  any other `.cmd`/`.bat` wrapper or past the 32,767-character command-line limit. A `run --bg` job outlives the
  command that started it, also when lanes was started as `python scripts\lanes.py`. Prompt files and `config.json`
  may be UTF-8 (with or without a BOM) or UTF-16 with any line ends. See the README's Windows section.
- Claude's quota reads again with claude 2.1.346, which added "· day 5 of 7" and writes "Dec 15, 9pm". Before, the
  anthropic pool showed `quota_unknown`.
- agy's quota reads again with agy 1.5.30, which leaves the reset time out of an untouched window. Before, both Google
  pools showed `quota_unknown`.
- A Claude reset time printed in UTC is read as UTC even where the time-zone database is missing.
- The Claude Code hooks fall back to `python`, then `py`, when `python3` is missing or is the Microsoft Store stub.

## 2.1.3 — 2026-12-01

- agy jobs no longer fail with "tools denied: command; empty answer" when the model calls the shell instead of its file tools. Read and write modes now deny shell commands outright, so the model gets an error and goes on with its file tools instead of headless agy ending the turn. No new permissions; `agy_allow_shell` jobs are unchanged. A model that still gives up now says so in its answer, so read the answer, not just the status.
- An agy run that lists `denied_actions` is now `failed` ("cut short: tools denied"), or `partial` for a write job that changed files, even when it printed some text first. agy ends the turn at the first tool it had to ask for, so that text was never the answer.

## 2.1.2 — 2026-11-27

- `lanes update` prints the CHANGELOG entries since your installed version, and the skill tells the agent to offer you any new option, so "update lanes" is all you need to say.

## 2.1.1 — 2026-11-27

- The prompt hint is now off by default, like the agent guard: nothing changes for you on update until you turn it on with `"prompt_hint": true` in `~/.config/lanes/config.json` (INSTALL.md asks during install).
- The prompt hint tells the agent to invoke the skill first, even for a small task. With it, every test session loaded `lanes` for a small task plus "work token-efficiently"; with 2.0.2 none did.
- Everything in the skill is English: description, examples, eval cases and the prompt hint's phrases. The description says requests in any language count.
- The description also names "parallel agents". New eval case for the small-task phrasing.

## 2.1.0 — 2026-11-27

- The skill triggers more reliably. New description in the third person, key use first, with example requests in `when_to_use`.
- Claude Code loads the repo as a skills-directory plugin with two hooks: a prompt hint that points the agent at the skill on matching prompts (on by default, `prompt_hint`), and an agent guard that refuses an `Agent`/`Task` call without `model` and `effort` (off by default, `agent_guard`).
- SKILL.md puts The Rule, collecting every lane and the red flags first, so they survive context compaction.
- `allowed-tools: Bash(lanes *)` pre-approves the `lanes` command while the skill runs.
- Trigger-rate eval suite in `evals/` for `claude plugin eval`.

## 2.0.2 — 2026-11-26

- Lane results always reach the orchestrating session: SKILL.md now says how to start a lane per harness (Claude Code: `lanes run` without `--bg` as a background Bash command, so the harness notifies you; elsewhere a blocking `lanes run`, or `--bg` followed immediately by `lanes wait`).
- `lanes run --bg` warns on stderr that nothing will notify you and prints the `lanes wait` command to collect the job.

## 2.0.1 — 2026-11-26

- Install with your agent: paste the prompt from the README; the agent follows `INSTALL.md` interactively (discovers subscriptions, asks before each change, optional probes).
- New app icon.

## 2.0.0 — 2026-11-26

- Renamed from token-efficient-workflow to lanes.
- New `lanes` CLI: discovers every subscription pool, ranks lanes by use-it-or-lose-it quota, and runs other agent CLIs headless.
- Eight CLIs supported: claude, codex, agy, cursor-agent, pi, opencode, kimi (unverified), qwen (unverified).
- Write lanes run in git worktrees and are judged by their diff, not exit code.
- Reviews are routed to a different provider than the writer.
- Ledger of every lane job with `lanes mark` outcomes and `lanes ledger` totals.
- No silent spend: api/unknown billing needs `--allow-spend`; API-key variables are stripped from children; nested delegation is refused.
- `lanes install`, `lanes update` and `lanes selftest [--live]`.
- Safety: a lane must belong to its pool's discovered access; overage pools are re-checked at run time (exit 4); write modes need `--worktree`; `run --from <pool>|none` replaces a silently skipped own-pool check.
- Billing: pi and opencode billing follows the credential type; every adapter strips all known provider key variables.
- Runner: `partial` status (edited, then failed), orphaned agent process groups are reaped, ledger is 0600 with cache-relative worktrees, locked inventory writes, rollback of half-prepared jobs, empty answers are `failed`.
- agy read mode grants read-only access through `--settings`; `denied_actions` are reported.
- Ranking: stale (already reset) windows are quota-unknown and trigger a refresh; cursor `auto` is a lane.
- Parallel discovery (4 workers), sturdier quota and ledger parsing.
