# Changelog

## 2.5.0 — unreleased

### Windows lane access (PR #5)

- `--add-dir` refuses a directory that equals, contains or lies inside the lanes cache or the lanes install dir, and (on
  Windows) drive-relative values such as `D:build` or `\\foo` ("give a fully qualified path"). The supplied path is kept as is;
  `strip()` only detects blank input.
- agy effort: `no_effort_models` now lists the orchestrator ids (`gemini-pro-orchestrator*`) instead of `*-argon`; the
  discovery probe uses the same helper (`discover.without_effort`), so probing such a model drops `--effort` too.

- The missing-`rg` hint names the platform's tools (Select-String/findstr on Windows, grep on POSIX) and uses
  `compat.which`, so an extensionless shim does not count as `rg`.

- agy effort drop is now narrow: `--effort` is left out only for models matching the adapter's `no_effort_models`
  (`gemini-*-argon`) and for the value "default"; unsuffixed ids such as `claude-sonnet-5-5` keep a requested effort.
  The flag is removed from the template before substitution, so a prompt or model that reads "--effort" cannot confuse it.

- Reviews of 2.4.0 applied. Removed the automatic git-dir grants for codex write jobs: workers do not commit (the lead
  commits from the diff), and writable git metadata let a worker change config that the parent's git later runs.
- `--add-dir`: empty or whitespace values are refused, relative values resolve against the job's cwd, and only
  directories actually passed to the CLI are recorded in `meta.json` and named in the preamble.
- agy takes `--add-dir` in read mode only (in write modes it makes the dir editable); ignored there with a note.
- The preamble's write sentence lists the effective writable roots instead of "a directory the task names".
- The outside-path warning normalizes `..`, understands UNC and quoted paths with spaces, skips URLs and one-segment
  tokens like `/plan`, counts the `--add-dir` dirs as inside, and is tested with explicit Windows/POSIX path rules.

- `lanes run --add-dir PATH` (repeatable): codex write lanes get the directory as writable (e.g. a `CARGO_TARGET_DIR` on
  another drive), agy lanes get it as a readable workspace dir. A codex write job in a worktree also gets the
  repo's git dirs (its own gitdir, objects, refs, logs), so `git commit` works inside the worktree. `CARGO_TARGET_DIR` is never picked up on its own.
- The preamble lets a worker write to a directory the task names (so an `--add-dir` target is not refused).
- agy: when the prompt names absolute paths outside the working directory and no `--add-dir` is set, `lanes run`
  warns that agy reads only its cwd.

- agy: `--effort` is left out for a model whose slug has no effort suffix (`gemini-pro-orchestrator-argon`: "--effort is
  not supported for model") and for an effort value agy does not list ("default"). Both used to fail the job at once.

- Workers may read any path the task names. The preamble said "Work only inside the current directory", which codex
  read as a ban on reading files outside it (notes, logs); it now limits writes only.
- When `rg` is not on PATH the preamble tells the worker to use Select-String, findstr or git grep, so it stops
  losing turns to "command not found".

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
