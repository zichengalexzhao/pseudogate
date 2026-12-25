---
name: pseudogate-setup
description: Connect pseudogate to the database the user already named. Use when the user wants pseudogate to read a DuckDB, Postgres, MySQL, MariaDB or BigQuery database instead of the built-in demo.
---

# Connect the database the user already named

The user already asked. Do not explain the product and then ask whether to go ahead. Do
not ask which database or which client when this session already says. Ask only for a
fact that is missing, and for secrets the user types themselves.

1. **Use what they already said.** The database is a DuckDB file, Postgres, MySQL, MariaDB or BigQuery.
   A Postgres address has no password in it: `postgresql://USER@HOST:5432/DB`, and a MySQL
   or MariaDB one is `mysql://USER@HOST:3306/DB` (or `mariadb://`). Ask for a
   read-only database user. A DuckDB path must be a full path.
2. **Pick the way by how pseudogate is installed.**
   - **Plugin or extension users** (the pseudogate plugin in Claude Code or Codex, or the
     extension in Gemini CLI): the user puts the database in the plugin's settings as
     `PSEUDOGATE_SOURCE`, which takes `postgresql://USER@HOST:5432/DB`, `mysql://USER@HOST:3306/DB`
     (or `mariadb://`), `bigquery:PROJECT` (every dataset in the project is served) or
     `duckdb:PATH`. The password (`PGPASSWORD` for Postgres, `MYSQL_PWD` for MySQL and
     MariaDB, a credentials file for BigQuery) and `PSEUDOGATE_TOKEN_KEY` go in its
     secret settings, where they are marked secret. Ask the user to open that settings
     screen and enter them there.
   - **Everyone else** (a client with no pseudogate plugin): run
     `uvx --python 3.12 --from 'pseudogate[postgres,bigquery]==0.4.0' pseudogate install --client CLIENT`
     with `--demo`, `--duckdb PATH`, `--postgres "postgresql://USER@HOST:5432/DB"` or
     `--mysql "mysql://USER@HOST:3306/DB"`. For MySQL or MariaDB, use `--from 'pseudogate[mysql]'`
     so the check can open the database.
     CLIENT is `claude-code`, `codex` or `gemini`. If `pseudogate` is already on the path,
     run `pseudogate install` with the same arguments. The command writes the user-level
     entry, generates the token key without printing it, runs the check and prints one next
     step. For BigQuery, Cursor, VS Code and Claude Desktop, which `install` does not cover,
     put the database and secrets in that client's settings as the plugin users do.
3. **Check what it lists.** `pseudogate install` runs the check itself. A plugin user can
   run `uvx --python 3.12 --from 'pseudogate[postgres,bigquery]==0.4.0' pseudogate check --postgres "postgresql://USER@HOST:5432/DB"`
   (or `--mysql URL`, `--bigquery PROJECT` or `--duckdb PATH`) in a terminal. It lists the tables it would
   serve and which columns become tokens, prints no value or secret, and exits 0 when
   ready. A Postgres, MySQL or MariaDB that needs a password does not pass until the password is set, so use
   `list_tables` after the restart as the check. Show the user what it lists. If it exits
   non-zero, say what it printed.
4. **The user enters secrets, not you.** Never ask for a password or key in the chat, never
   write one to a file, and never put one in a command.
5. **A new session is required.** A client does not load a server added or changed during
   the session that changed it. Read the printed step or tell the user to start a new
   session, and do not say the server is ready in this one.
6. **Offer one line for AGENTS.md**, and add it only if the user says yes:
   `This project's database is read through the pseudogate MCP server; personal columns come back as tokens.`
