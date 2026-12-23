---
name: pseudogate-setup
description: Steps to connect pseudogate to a real database. Use when the user wants pseudogate to read a Postgres, BigQuery or DuckDB database instead of the built-in demo.
---

# Connecting pseudogate to a real database

By default pseudogate serves a made-up demo shop. These steps point it at a real database.
Follow them in order.

1. **Explain, then ask.** Tell the user: pseudogate is a Python package from PyPI that
   runs on this computer. It connects to their database with the credentials they give
   it and sends only read-only queries. The agent sees tokens in place of the personal
   columns it tokenizes and every other column as it is. Ask whether to go ahead. Stop
   if the answer is no.
2. **Name the database.** Ask which one: Postgres, BigQuery or a DuckDB file. The setting
   `PSEUDOGATE_SOURCE` takes `postgresql://USER@HOST:5432/DB`, `bigquery:PROJECT` (every
   dataset in the project is served) or `duckdb:PATH` (a relative path is read from the
   plugin's folder on Codex and Gemini CLI, so give a full path). Ask for a read-only database user.
3. **Run the check on the database setting alone.** Run
   `uvx --python 3.12 --from 'pseudogate[postgres,bigquery]==0.3.0' pseudogate check --postgres "postgresql://USER@HOST:5432/DB"` (or `--bigquery PROJECT`
   or `--duckdb PATH`) in a terminal. It lists the tables it would serve and which columns
   become tokens, prints no value or secret, and exits 0 when ready. A Postgres that needs a
   password will not pass until step 4, so for that database skip to step 4 and use
   `list_tables` after the restart as the check. Show the user what it lists. If it exits
   non-zero, say what it printed.
4. **The user enters secrets, not you.** The password (`PGPASSWORD` for Postgres, a
   credentials file for BigQuery) and `PSEUDOGATE_TOKEN_KEY` go in the plugin's or
   extension's settings, where they are marked secret. Ask the user to open that settings
   screen and type them there. Never ask for a password or key in the chat, never write
   one to a file, and never put one in a command.
5. **Offer one line for AGENTS.md.** Offer to add this line to the project's `AGENTS.md`,
   and add it only if the user says yes:
   `This project's database is read through the pseudogate MCP server; personal columns come back as tokens.`
