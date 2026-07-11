# Telegram Dual Agent Platform

Local Telegram workflow for running a Claude Code planner and Codex reviewer/executor from a phone.

## What v1 Does

- Receives Telegram commands with long polling, no webhook or public URL.
- Uses two bot tokens as output personas: ClaudeBot and CodexBot.
- Polls both bot tokens with role routing: ClaudeBot receives text commands, CodexBot receives inline callbacks.
- Runs Claude and Codex headlessly: `claude -p` and `codex exec`.
- Stores task state, events, approvals, sessions, rounds, and Telegram offset in SQLite.
- Requires human approval before execution.
- Executes approved work in a per-task git worktree and branch.
- Posts redacted execution summaries instead of full patches.
- Keeps Telegram polling responsive by running orchestration work in a background thread.

## Environment

```sh
export TELEGRAM_CLAUDE_BOT_TOKEN="..."
export TELEGRAM_CODEX_BOT_TOKEN="..."
export TELEGRAM_OWNER_USER_ID="123456"
export TELEGRAM_CHAT_ID="123456"
export TARGET_REPO_PATH="/absolute/path/to/repo"
export EVENT_DB_PATH="$HOME/.telegram-dual-agent/events.sqlite3"
export TELEGRAM_AGENT_STATE_DIR="$HOME/.telegram-dual-agent"
export MAX_ROUNDS="6"
export AGENT_TURN_TIMEOUT="600"
# Optional when binaries are not on PATH:
export CLAUDE_BIN="/custom/path/to/claude"
export CODEX_BIN="/custom/path/to/codex"
# Optional platform-only model settings; leave empty to use each CLI default:
export CLAUDE_MODEL=""
export CLAUDE_EFFORT=""
export CODEX_MODEL=""
export CODEX_REASONING_EFFORT=""
# Optional skill selection/injection:
export SKILLS_ENABLED="true"
export SKILLS_INDEX_PATH="/absolute/path/to/skills-index.md"
export CLAUDE_SKILLS_DIR="$HOME/.claude/skills"
export CODEX_SKILLS_DIR="$HOME/.codex/skills"
export MAX_SKILLS="3"
export MAX_SKILL_BYTES="6144"
```

`CLAUDE_MODEL`, `CLAUDE_EFFORT`, `CODEX_MODEL`, and `CODEX_REASONING_EFFORT` are optional and only affect commands launched by this platform. When left empty, each CLI uses its own default. `CLAUDE_EFFORT` accepts `low`, `medium`, `high`, or `max` and is passed to Claude as `--effort`; `CODEX_REASONING_EFFORT` is passed to Codex as `model_reasoning_effort`.

Both bot tokens are polled because Telegram callback queries are delivered to the bot that sent the inline keyboard. To avoid duplicate group messages, the poller only accepts text commands from ClaudeBot and callback queries from CodexBot. CodexBot also accepts private-chat text commands from the owner for quick `/approve` or `/reject` actions.

For group chats, disable Telegram bot privacy mode for ClaudeBot or address commands directly, for example `/task@YourClaudeBot build the feature`. CodexBot only needs to receive callback queries from its own inline buttons.

## Run

```sh
cd telegram-dual-agent-platform
caffeinate -dims python3 -m telegram_dual_agent
```

After installing the launcher to a directory on your `PATH`, start the agent for any repo with:

```sh
telegram-agent /absolute/path/to/target-repo
```

The launcher loads `~/work/personal/.envrc` through `direnv` when available, sets `TARGET_REPO_PATH`, changes into the platform directory, and runs the bot under `caffeinate`.

Only run one agent instance for a given bot token pair. The app takes an `agent.lock` file next to the event database at startup; if another instance is already polling Telegram, the second instance exits before calling Telegram APIs.

## macOS LaunchAgent

Install the agent as a user LaunchAgent so it starts when you log in and restarts after crashes:

```sh
cd ~/work/personal/telegram-dual-agent-platform
scripts/install-launch-agent /absolute/path/to/target-repo
```

The default LaunchAgent label is `com.joshua.telegram-dual-agent`. It runs the same launcher command as the manual flow, writes the plist to `~/Library/LaunchAgents/com.joshua.telegram-dual-agent.plist`, and writes logs to:

```sh
~/work/personal/telegram-dual-agent-platform/logs/telegram-agent.out.log
~/work/personal/telegram-dual-agent-platform/logs/telegram-agent.err.log
```

The LaunchAgent uses `KeepAlive = { SuccessfulExit = false }`: crashes restart automatically, but clean exits such as a single-instance lock or Telegram 409 conflict do not loop forever. Re-running `scripts/install-launch-agent` rewrites the plist with the current behavior.

Useful checks:

```sh
launchctl print gui/$(id -u)/com.joshua.telegram-dual-agent
tail -f ~/work/personal/telegram-dual-agent-platform/logs/telegram-agent.err.log
```

Uninstall it with:

```sh
cd ~/work/personal/telegram-dual-agent-platform
scripts/uninstall-launch-agent
```

## Commands

- `/task <text>` creates a task.
- `/status` reports the latest task status.
- `/summary` reports the latest discussion summary.
- `/approve` approves the latest pending approval for your user.
- `/approve <task_id> <nonce>` approves a specific task; inline approval callbacks send the same decision.
- `/reject <task_id> <nonce>` rejects a specific task; inline rejection callbacks send the same decision.
- `/inject <text>` records human guidance for any non-terminal task; it takes effect at the next round boundary.
- `/ref <url-or-text>` adds human-provided reference material to the latest non-terminal task.
- `/revise <text>` redirects the latest non-terminal task. During execution this aborts the running process and replans from the new direction.
- Tapping `Inject` prompts you to reply with `/inject <text>`.
- `/abort` kills registered child process groups for the latest task.
- `/cleanup <task_id>` removes the task worktree and branch.

## Human-in-the-Loop Intervention

Use `/inject` for guidance the agents should consider next, `/ref` for URLs or pasted reference text, and `/revise` when the task direction should change. Guidance and references are injected into future planning, review, confirmation, and execution prompts at round boundaries. `/revise` in `REVIEWING` waits for the current turn boundary; `/revise` in `AWAITING_APPROVAL` replans immediately; `/revise` in `EXECUTING` aborts the running process, resets the task worktree, and discards partial execution changes before replanning.

File uploads become references when sent as Telegram documents. Supported paths are: private message to CodexReviewerBot, group message or reply containing a document that the command bot can see, or group use after disabling BotFather privacy for the command bot. Text-like files are embedded as excerpts in prompts; binary files are saved and copied into `.agent-refs/` for the execution agent to read; photo messages are not supported, so send images as files if needed. Image content itself is not interpreted by the platform.

## Safety Notes

The orchestrator is the source of truth. The two Telegram bots are output personas only; the system never depends on bot-to-bot message visibility.

Full patches stay in the git worktree/branch. Telegram reports are summaries so secrets and large diffs do not flood chat history.

If the target repo is dirty, execution still uses a worktree based on `HEAD` and posts a warning. Your uncommitted local edits are not copied into the execution worktree.

If a task is aborted during execution, its worktree and branch may contain partial changes. Use `/cleanup <task_id>` after review to remove them.
