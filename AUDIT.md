# Independent audit

Use a second subscription to check a turn against the request captured by the client. The person
chooses the folder, the direction and what can be shared. The reviewer reports to a separate
terminal or a local file. It cannot approve a change, continue the conversation or edit on the
writer's behalf through this feature.

**Off by default.** Installation only mentions this option. A request for a second opinion does
not change settings. Enabling one direction does not enable the other.

## Choose a direction

By default, run these commands from the exact working directory where you will start the author. Use
`lanes.cmd` in Git Bash on Windows if necessary. Check the provider accounts with `lanes discover`.
Both CLIs must be installed and signed in with the intended subscriptions.

### Claude Code writes, Codex reviews

The Claude Code skills-directory plugin includes the hook commands. Reload the plugin or restart
Claude Code after updating. Check `/hooks` for `lanes@skills-dir`. On Windows the plugin uses Git Bash.

```sh
lanes audit on --from claude --reviewer codex
lanes audit status
```

### Use one direction across folders

Use `--global` only when you can share text from every project on this machine under your account.
The following commands send each eligible Claude Code prompt and final reply to Codex. The
first check starts on submission. Use `[no-audit]` at the start of a prompt to skip that turn.

```sh
lanes audit on --global --from claude --reviewer codex --mode all --phase both
lanes audit status
```

Run `lanes audit off --from claude` in a private folder to exclude that exact working directory.
Subdirectories need their own exclusions. Run `lanes audit off --global --from claude` to remove
the default everywhere. Explicit folder settings take precedence and survive changes to the
global default. The `--diff` option requires a folder-specific route.

### Codex writes, Claude Code reviews

Local Codex needs its own hook registration. Preview the commands before merging them into
`$CODEX_HOME/hooks.json` (normally `~/.codex/hooks.json`). Registration adds the commands for all
local sessions, but the hook only acts on enabled directories. Existing unrelated groups are kept.
Review and trust each command yourself in the local Codex CLI's `/hooks`. Restart the session if
necessary. Registration alone does not imply trust.

```sh
lanes audit hooks
lanes audit hooks --install
lanes audit on --from codex --reviewer claude
```

To remove the matching Codex commands across directories, run `lanes audit hooks --remove`.
To disable a route while retaining the commands, use `off` below. The preview, installation and
removal commands do not change hook trust or the selected routes.

## Choose what leaves the machine

| Setting | Behavior |
|---|---|
| `--mode marked` (default) | Only a submitted message starting with the literal marker `[audit]` followed by whitespace or end of text. The marker stays in the message. |
| `--mode all` | All eligible turns in scope. Prefix a message with `[no-audit]` to skip it. |
| `--phase both` (default) | A T1 requirements check on submission and an independent T2 comparison at Stop. Up to two requests. |
| `--phase final` | Store the request locally on submission and make at most one T2 request at Stop. |
| `--diff` (default off) | Also send a bounded tracked Git diff when the turn started at a clean repository root. |

The source comes from the installed hook command. A prompt cannot select a different account or
enable a disabled route. A folder route matches the canonical working directory exactly, including case
normalization on Windows. Starting in a subdirectory or switching folders can leave a turn without
a matching review. Repeating `on` replaces that direction's settings with the options supplied and
the defaults for omitted flags. The `audit` map in the Lanes user configuration holds these routes.

For example, to review only the final output of each marked turn with tracked changes included:

```sh
lanes audit on --from claude --reviewer codex --phase final --diff
```

In Claude Code, try a non-sensitive example:

```text
[audit] Add CSV export. Keep the existing JSON format. Prefer using the standard library.
```

The default review receives the submitted prompt and the last assistant text. It receives no
transcript, earlier turns, images, attachments or test logs unless they appear in those texts.
A pasted block may be expanded by the client. A slash command may appear as just the typed command.
The hook preserves the client's prompt string in JSON, including line breaks. State your requirements
in the marked turn. A short follow-up like “continue” does not bring in previous prompts.

**Use marked mode for selective sharing.** Some clients fire submit events for automatic tasks,
other sessions or agent notifications. Lanes skips nested workers, identified subagents and certain
notification formats. Those checks cannot establish human authorship. In all mode automated content
can also be shared. The marker is a selection convention, not a secret. A program with access to your
account may modify the local configuration. Use OS permissions for stronger separation.

A prompt or answer over 48,000 UTF-8 bytes is skipped. A few common credential patterns also trigger
a skip. These checks cannot detect every secret. Do not enable sharing for sensitive or restricted data.
If an answer is skipped in both-phase mode, the earlier requirements check may already have run.

Git evidence excludes untracked files and submodule contents. Changes made by another person or
process since the baseline can appear. A dirty start, missing commit, unsupported encoding, timeout,
sensitive match or patch over 48,000 bytes omits the diff. The report records the scope. The answer
can still be reviewed. A final answer alone cannot prove that the changes exist or the tests passed.

## Read results and stop sharing

Run `watch` in another terminal in the same directory **before** sending the request. It displays new
results as they arrive. Ctrl+C closes the display. Use `list` and `show` for earlier results.

```sh
lanes audit watch
lanes audit list
lanes audit show
lanes audit show ID --input
lanes audit off --from claude
lanes audit off
```

Replace `ID` with the id printed by the hook or `list`. The last command disables both directions
in this folder. Requests already handed to a provider cannot be recalled. Off does not erase history.
`--input` displays locally captured content. Use it only in a private terminal. `--json` gives
machine-readable output, including original input when requested.

`done` means the CLI returned a report. The human decides whether to accept findings. A skipped,
failed, interrupted, missing or unconfirmed report gives no assurance. Jobs use the normal Lanes
ledger and a 180-second reviewer timeout. The two phases can finish in either order. Neither waits
for the writer to rephrase the task. No review text is reinjected into the author's conversation.

## Operational details

- Claude Code uses `session_id` with `prompt_id`. Codex uses `session_id` with `turn_id`.
  Missing IDs skip the review. Duplicate events are ignored. Interrupt and Claude Code StopFailure
  mark the record cancelled. A later response cannot approve a different turn.
- The reviewer runs from an empty temporary working folder. Lanes passes the JSON evidence over
  stdin. Codex uses a read-only, ephemeral session with shell tools off. Claude uses plan mode,
  safe mode, restricted mode and an empty tool list. Managed client policies still apply.
- Lanes checks the requested subscription, quota, CLI and login. There is no API spend override,
  same-provider retry or automatic fallback to a third service. The reviewer's normal usage limits
  apply. Lanes can refresh its regular provider inventory without sending a review prompt.
- Inputs and reports persist as plain text in `$LANES_CACHE/audit/<id>`. The ordinary runner also
  keeps job files in `$LANES_CACHE/jobs/<job>`, including the brief and output. The default cache
  is `~/.cache/lanes`. Keep it private. Apply your local retention policy to both locations.
- Local hooks require a client version and policy that support them. See the
  [Claude Code hooks reference](https://code.claude.com/docs/en/hooks) and
  [Codex hooks reference](https://learn.chatgpt.com/docs/hooks). Check the hooks in the actual
  session if a marked turn produces no notification or record.
