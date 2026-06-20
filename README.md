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
export MAX_ROUNDS="6"
# Optional when binaries are not on PATH:
export CLAUDE_BIN="/custom/path/to/claude"
export CODEX_BIN="/custom/path/to/codex"
```

Both bot tokens are polled because Telegram callback queries are delivered to the bot that sent the inline keyboard. To avoid duplicate group messages, the poller only accepts text commands from ClaudeBot and callback queries from CodexBot.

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

Install the agent as a user LaunchAgent so it starts when you log in and restarts if it exits:

```sh
cd ~/work/personal/telegram-dual-agent-platform
scripts/install-launch-agent /absolute/path/to/target-repo
```

The default LaunchAgent label is `com.joshua.telegram-dual-agent`. It runs the same launcher command as the manual flow, writes the plist to `~/Library/LaunchAgents/com.joshua.telegram-dual-agent.plist`, and writes logs to:

```sh
~/work/personal/telegram-dual-agent-platform/logs/telegram-agent.out.log
~/work/personal/telegram-dual-agent-platform/logs/telegram-agent.err.log
```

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
- `/approve` is available through inline approval callbacks.
- `/reject` is available through inline rejection callbacks.
- `/inject <text>` records human guidance.
- Tapping `Inject` prompts you to reply with `/inject <text>`.
- `/abort` kills registered child process groups for the latest task.
- `/cleanup <task_id>` removes the task worktree and branch.

## Safety Notes

The orchestrator is the source of truth. The two Telegram bots are output personas only; the system never depends on bot-to-bot message visibility.

Full patches stay in the git worktree/branch. Telegram reports are summaries so secrets and large diffs do not flood chat history.

If the target repo is dirty, execution still uses a worktree based on `HEAD` and posts a warning. Your uncommitted local edits are not copied into the execution worktree.

If a task is aborted during execution, its worktree and branch may contain partial changes. Use `/cleanup <task_id>` after review to remove them.
