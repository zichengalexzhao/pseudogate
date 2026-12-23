---
name: pseudogate-setup
description: Connect pseudogate to the database the user already named. Use when the user wants the demo, a DuckDB file or Postgres on Claude Code, Codex or Gemini CLI.
---

# Connect the database the user already named

The user already asked. Do not explain the product and then ask whether to go ahead.
Do not ask which database or which client when this session already says.

1. **Use what they already said.** The client is Claude Code (`claude-code`), Codex
   (`codex`) or Gemini CLI (`gemini`). The source is the demo, a DuckDB file, or a
   Postgres address with no password in it. If one of those facts is missing, ask for
   that fact only, not for a secret.
2. **Run install, do not assemble the entry yourself.** Run
   `pseudogate install --client CLIENT` with `--demo`, `--duckdb PATH` or
   `--postgres DSN`. If that command is missing, point the user to the For AI agents
   section of the pseudogate README. Never put a database password in the command,
   the shell or a file.
3. **Ask only for a secret.** The command writes the user-level entry, generates the
   token key outside this chat, runs `pseudogate check` and prints one next step. If
   that step names a password, ask the user to enter it where the step says. Never ask for a password or key in the chat, never write one to a file, and never put one in a command.
4. **A new session is required.** Read the printed step to the user. A client does not load a server added during the session that added it. Start a new session. Do not say the server is ready in this session.
5. **Offer one line for AGENTS.md**, and add it only if the user says yes:
   `This project's database is read through the pseudogate MCP server; personal columns come back as tokens.`
