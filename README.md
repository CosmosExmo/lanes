<p align="center"><img src="assets/icon.png" width="96" height="96" alt="lanes icon"></p>

# lanes

Spread agent work across all your AI subscriptions.

## Install with your agent

Paste this to the AI agent you work with (Claude Code, Codex, agy, Cursor, pi, OpenCode, Kimi, Qwen…). It installs
`lanes` interactively, checks which of your subscriptions it can use, and asks you before every change:

```text
Install the "lanes" skill for me from https://github.com/CosmosExmo/lanes (use my existing git/GitHub access).
Clone it (suggest ~/dev/skills/lanes, ask me first), then read INSTALL.md in the repo and follow it step by step.
Ask me before every change, explain what you find in plain language, and talk to me in my language.
```

After that you never need the terminal: ask your agent to "distribute this with lanes", "get this reviewed by another
provider" or "update lanes".

## What it is

`lanes` is an agent skill plus a small Python CLI. The skill teaches whichever agent you work in (Claude Code, Codex, agy, Cursor, pi, OpenCode, Kimi, Qwen) to delegate by pool: each subscription you pay for is a separate lane with its own limit. The CLI discovers your pools, ranks lanes, runs other agent CLIs headless (in git worktrees when they write), sends reviews to a different provider, and keeps a ledger. Python 3.9+, standard library only, macOS, Linux and Windows (see [Windows](#windows)).

## Why

- Subscription windows reset. Quota you do not use before the reset is lost, so a pool sitting at 20% should carry work while one at 84% rests.
- One provider should not carry everything. Your session model is your scarcest quota: it orchestrates and synthesizes, the lanes do the bulk.
- A reviewer from another provider catches what the writer's model misses. Reviews never go back to the pool that wrote the diff.

## How it works

discover → pick → run → review → ledger

```
lanes discover                                   # pools, billing, quota (cached 15 min, no model calls)
lanes pick --tier T1 --kind write --task code --n 3
lanes run --pool P --cli C --model M --effort E --mode write --worktree \
          --prompt-file brief.md --bg --tier T1 --kind write --task code     # prints a job id
lanes wait <id>                                  # one blocking call; branch lanes/<id> holds the diff
lanes pick --tier T2 --kind review --task review --author-pool P             # reviewer from another pool
lanes mark <id> used                             # used | reworked | wasted
lanes ledger --since 1d                          # totals
```

`pick` ranks lanes by remaining quota per hour to reset (use it or lose it), drops lanes that cannot fit the job, and lists lanes that need approval to spend last, marked `approval=True`.

## Independent audit (optional)

`lanes audit` captures the submitted text before the author model processes it. A local hook chooses
the reviewer from your settings. The author never prepares the review request or delivers the report.
**Off by default.** Enabling a direction shares selected prompts and final responses with the other
provider, consumes its subscription quota and creates local records. Only enable it in a folder where
you can share that data. [Setup, privacy, limits and examples](AUDIT.md).

```sh
lanes audit status
lanes audit on --from claude --reviewer codex  # this directory, prompts starting with [audit]
lanes audit watch                             # separate terminal, Ctrl+C stops the display
lanes audit show                              # latest report for this directory
lanes audit off                               # stop new dispatches in this directory
```

For an account-wide default, add `--global` to `on` or `off`. Explicit folder settings override it.
Git diffs can only be enabled for individual folders. For the reverse direction, preview
`lanes audit hooks`, install with `lanes audit hooks --install`,
review the commands in Codex `/hooks`, then use `lanes audit on --from codex --reviewer claude`.

## Hooks (Claude Code)

Linked into a Claude Code skills directory, the repo also loads as a skills-directory plugin (`lanes@skills-dir`) with
three independent options:

- **Prompt hint** (off by default): a prompt that asks for token-efficient work, quota relief, a second opinion or a
  cross-provider review gets one added line telling the agent to load the `lanes` skill.
- **Agent guard** (off by default): refuses an `Agent`/`Task` call that does not name both `model` and `effort`, with a reason
  the agent can act on. Forks are exempt.
- **Independent audit** (off by default) captures selected turns and schedules a read-only review.
  It works independently of both the hint and the guard.

Other harnesses can run the prompt hint too, if their prompt-submit hook passes the prompt as `prompt` in its stdin
JSON and adds the hook's output to the context, as Claude Code does (Codex, Qwen and Kimi follow that contract): register
`python3 <repo>/hooks/lanes_hook.py hint` as that hook.

## Supported CLIs

| CLI | Pools it reaches | Quota source | Verified version | Notes |
|---|---|---|---|---|
| `claude` | Anthropic | `claude -p "/usage"` (no tokens) | 2.1.353 | The only way Anthropic is reached; Anthropic logins inside pi/opencode are ignored |
| `codex` | ChatGPT | `codex app-server` rate-limit RPC | 0.177.4 | Credit balance can be spent after the limit, so a run that would cross the plan limit needs approval |
| `agy` | Google, plus the Claude/GPT groups on that plan | `agy -p "/usage"` (no tokens) | 1.6.1 | Cannot run shell headless unless `agy_allow_shell` is set |
| `cursor-agent` | Cursor | none official; opt-in via `cursor_read_quota` | 2026.11.22-e9042b2 | Monthly window; on-demand billing on paid plans |
| `pi` | Multi-provider: routed to the provider's pool | read from that pool's own CLI | 1.6.0 | Only an OAuth credential is the subscription; any other credential type is API billing |
| `opencode` | Multi-provider: routed to the provider's pool | none (reactive limit tracking) | 2.3.2 | Run with `--standalone` |
| `kimi` | Kimi | none (reactive limit tracking) | 2.7.2, unverified | Not routed until a probe passes |
| `qwen` | Qwen | none (reactive limit tracking) | 0.28.3, unverified | Not routed until a probe passes |

"Verified" means checked live against that version. Other versions may work; `lanes selftest` reports flag drift.

## Manual install

```
git clone https://github.com/CosmosExmo/lanes.git ~/dev/skills/lanes
cd ~/dev/skills/lanes
python3 scripts/lanes.py discover              # works straight from the checkout, before install
python3 scripts/lanes.py install --dry-run     # show what would be linked
python3 scripts/lanes.py install               # do it
```

`install` links `scripts/lanes.py` as `~/.local/bin/lanes` (make sure that is on `PATH`) and links the repo as `lanes` into each skills directory that exists: `~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`, `~/.gemini/antigravity-cli/skills`, `~/.cursor/skills`, and `$CLAUDE_CONFIG_DIR/skills`. An existing real directory with that name is left alone. `--bin-only` links only the command.

## Windows

Native Windows works (no WSL needed). What differs from macOS/Linux:

- `install` writes two launchers into `~/.local/bin` instead of a symlink: `lanes.cmd` for cmd and PowerShell, and an
  extensionless `lanes` script for Git Bash. It links the skill directories as directory junctions, so neither admin
  rights nor Developer Mode are needed. Add `%USERPROFILE%\.local\bin` to your user `PATH` if `install` says it is missing.
- lanes runs itself in Python's UTF-8 mode, whatever the system code page. Prompt files may be UTF-8 (with or without
  a BOM), UTF-16 (PowerShell 5 `>`) or the ANSI code page (`Set-Content`).
- npm-installed CLIs (`codex`, `opencode`, `qwen`...) are started as `node <their script>` (or as the `.exe` their npm
  shim points to), never through `cmd.exe`, so a prompt with quotes, `&`, `|`, `%` or newlines reaches them intact.
  lanes refuses to pass a prompt on the command line to any other `.cmd`/`.bat` wrapper, because `cmd.exe` would cut it
  at the first newline and could run parts of it as commands. A wrapper that gets the prompt on stdin (`claude`) is fine.
- Each agent runs in a Windows job object: if lanes is killed, Windows ends the agent and everything it started. Ctrl-C
  stops a foreground job as on macOS/Linux.
- Windows limits one command line to 32,767 characters, and CLIs that take the prompt as an argument (`agy`, `codex`,
  `cursor-agent`, `kimi`, `pi`, `opencode`, `qwen`) are subject to it: lanes refuses a longer prompt with a clear
  message. `claude` reads the prompt on stdin and is not limited.
- Windows has no time-zone database unless the `tzdata` package is installed; lanes then reads Claude's reset times in
  the machine's own zone, which is the zone Claude prints. If `TZ` holds an IANA name (some MSYS/Cygwin setups),
  Python on Windows cannot read it and the fallback may use UTC: install `tzdata` (`py -m pip install tzdata`) there.
- `lanes.cmd` holds the paths of Python and of the repo. If a path has characters outside the console code page and
  8.3 short names are turned off on that drive, `cmd.exe` may misread it: keep Python and the repo on ASCII paths
  there, or use the Git Bash `lanes` launcher.
- The Claude Code hooks run in Git Bash (Claude Code's default hook shell on Windows) and use `python3`, falling back to
  `python`, then to the `py` launcher, when `python3` is missing or is the Microsoft Store stub. Without Git Bash,
  Claude Code runs hooks in PowerShell, where this command fails as a non-blocking hook error on each prompt and
  `Agent` call. Install Git for Windows to use these hooks.

## Commands

| Command | What it does |
|---|---|
| `lanes discover [--refresh] [--probe] [--json]` | Find pools, billing and quota. `--probe` sends one prompt per pool (about eight model calls), so use it deliberately |
| `lanes pick --tier T0\|T1\|T2 --kind read\|write\|review [--task T] [--needs-shell] [--author-pool P] [--from P] [--n N]` | Ranked lanes for a job |
| `lanes run --pool --cli [--provider V] --model --effort --mode read\|write\|write_shell --prompt-file F [--from POOL\|none] [--worktree] [--add-dir PATH]... [--bg] [--resume ID] [--allow-spend]` | Run one lane headless. `--provider` is for multi-provider CLIs (pi, opencode); `--from` names your own pool when it cannot be detected; writes need `--worktree` or `--resume` |
| `lanes wait <id>...` | Block until the jobs finish |
| `lanes mark <id> used\|reworked\|wasted` | Record the outcome |
| `lanes ledger [--since 1d]` | Ledger totals |
| `lanes unmapped [--ack]` | Models a pool lists that no `capabilities.json` rule covers (not routed), with a prefilled issue link; `--ack` stops raising them |
| `lanes selftest [--live]` | Check installs and adapter flags; `--live` runs one cheap probe per verified CLI |
| `lanes install [--bin-only] [--dry-run]` | Link the command and the skill |
| `lanes audit --help` | Opt in, disable, or inspect Claude Code ↔ Codex reviews for this folder |
| `lanes update` | `git pull --ff-only` in the repo, then show what changed since your version |

Exit codes: 0 ok; 2 usage/environment error or wait timeout; 3 nested delegation refused; 4 approval needed; 5 selftest failure; 6 job failed, hit a limit, made no changes, or was `partial` (edited, then failed). Most commands take `--json`.

## Safety

- No silent spend. Overage-capable pools never cross the plan limit automatically: `run` re-reads the quota and refuses (exit 4) a job that would not fit. `api` or `unknown` billing is not run without `--allow-spend`, which you pass only after agreeing to the spend. A lane must be one that `discover` found for its pool, so billing always comes from the pool that runs.
- API-key variables (OpenAI, Anthropic, Google, Cursor, Moonshot, xAI, DeepSeek, Z.ai, OpenRouter and similar) are stripped from every child's environment so a stray key cannot switch a run to paid billing.
- No nested delegation. A child gets `LANES_DEPTH=1`, and `lanes run` refuses (exit 3) when it is set.
- `--add-dir PATH` (repeatable; relative to the current directory) gives one more directory to the worker: writable for a codex write lane (e.g. a `CARGO_TARGET_DIR` on another drive), readable for an agy read lane (agy treats it as an editable workspace dir in write modes, so it is ignored there and lanes says so). Empty values are refused. lanes never reads `CARGO_TARGET_DIR` on its own, because that would widen a sandbox silently. Workers do not commit: the lead commits from the diff.
- Writes happen in a git worktree on branch `lanes/<job>`, never in your checkout (`write` needs `--worktree`). A write is judged by its diff, never by exit code: `done` means files changed, `partial` means files changed but the run failed (worktree kept), `no_changes` is a failure.
- Regular jobs follow each CLI's input adapter. Audits always send the review brief via stdin.
- Private data stays out of the inventory and ledger: they hold pool ids, models, numbers and cache-relative worktree paths, not accounts, emails, tokens or prompts, and anything echoed is redacted. Prompts and answers are stored locally under `jobs/<id>/` (mode 0600) and never in the ledger.
- Reading Cursor quota needs a local token, so it is off unless you set `cursor_read_quota`.

## Configuration

Optional file `~/.config/lanes/config.json` (override with `$LANES_CONFIG`):

| Key | Default | Meaning |
|---|---|---|
| `cursor_read_quota` | `false` | Allow reading Cursor usage with the local token |
| `agy_allow_shell` | `false` | Allow agy lanes to run shell commands |
| `orchestrator_reserve_pct` | `3` | Share of your own pool's window held back for synthesis |
| `prompt_hint` | `false` | Point the agent at the skill on matching prompts (hook) |
| `agent_guard` | `false` | Refuse Claude Code `Agent`/`Task` calls without `model` and `effort` (hook) |
| `audit` | `{}` | Opt-in routes by canonical working directory or `*` for all folders, and source CLI. Managed by `lanes audit on/off` |
| `commit` | `false` | Write jobs that end `done` are committed by lanes (as if `--commit` were passed) |
| `priority` | `null` | `"below-normal"`: start every lane's CLI at lower CPU priority |
| `timeouts` | `{}` | Default `--timeout` in seconds by `"cli:kind"`, `"cli"` or `"kind"` (e.g. `{"codex:write": 3600}`) |

State lives in `~/.cache/lanes` (override with `$LANES_CACHE`): `inventory.json`, `ledger.jsonl`, `jobs/<id>/`, `worktrees/<id>/`.

## Updating

```
lanes update            # git pull --ff-only, then prints the CHANGELOG entries since your version
lanes selftest          # offline checks; add --live for one cheap probe per verified CLI
```

## When the skill does not trigger

Claude Code lists skill descriptions within a budget of about 1% of the context window. With many skills installed it
drops the descriptions of the least-used ones, and `lanes` may show by name only, so a request like "work
token-efficiently" no longer matches it. Even when the description is listed, a small task with "work token-efficiently"
tacked on often does not load the skill. Turn on the prompt hint (`"prompt_hint": true`) to cover both. You can also
raise `skillListingBudgetFraction`
in your Claude Code settings, turn off skills you do not use (`/skill-doctor` lists them), or type `/lanes`.

## Development

```
python3 -m unittest discover -s tests -v          # Windows: needs `pip install tzdata` (the tests use IANA zones)
claude plugin eval . --ablation none --runs 3     # trigger-rate suite in evals/ (uses your Claude plan)
```

`adapters.json` (per-CLI flags, run templates, provider routing) and `capabilities.json` (model strengths) are data: new CLI versions and models are edits there, not code.

`capabilities.json` rules name model families, not versions (`gpt-*-sol*`, `gemini-*-flash*`). Each listed model belongs to the first rule of its pool whose pattern matches it, and `pick` takes the newest model of the cheapest rule that serves the tier, so a new version of a known family is routed the day the CLI lists it. Keep rules ordered cheap to expensive and narrow before broad. A rule with `"tiers": []` claims models that must never be routed (legacy, gated or non-chat slugs, or version numbers that would sort wrong, such as `grok-4.20`). A model no rule claims is reported by `lanes unmapped`; users can file it with the `unmapped-model` issue template. See `SKILL.md` for the agent-facing rules and `harnesses.md` for per-harness details.
