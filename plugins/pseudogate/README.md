# pseudogate plugin

This plugin adds [pseudogate](https://github.com/zichengalexzhao/pseudogate) to Claude Code, Codex and Gemini CLI as an MCP server. pseudogate sits between the agent and a Postgres, BigQuery or DuckDB database. The agent sends one read-only `SELECT` at a time, and personal columns such as names, emails and phone numbers come back as stable tokens that it can still join, group and count on. Raw values of those columns never reach the agent.

With no settings the plugin serves a made-up demo shop on DuckDB, so you can try it without a database. It adds three tools, `list_tables`, `describe_table` and `run_query`, and two skills: `pseudogate` (what the tools and tokens are) and `pseudogate-setup` (how to connect a real database).

## What it runs

The plugin starts one local process on your computer, `uv run --locked pseudogate`. `uv` installs exactly the release pinned in this folder's `uv.lock` (pseudogate 0.2.1 from PyPI, with the Postgres and BigQuery drivers) the first time it starts, from pypi.org and files.pythonhosted.org, and nothing else is fetched afterwards. The process connects to the database you name, using the credentials you give it, and sends only read-only queries. It sends nothing to any other service. Install [uv](https://docs.astral.sh/uv/) first.

## Install

Claude Code:

```sh
claude plugin marketplace add zichengalexzhao/pseudogate
claude plugin install pseudogate@pseudogate
```

Codex:

```sh
codex plugin marketplace add zichengalexzhao/pseudogate
codex plugin add pseudogate@pseudogate
```

Gemini CLI: `gemini extensions install https://github.com/zichengalexzhao/pseudogate`

Any agent that reads skills: `npx skills add zichengalexzhao/pseudogate`, which installs the two skills only, not the server.

## Settings

Claude Code asks for these when you enable the plugin, and Gemini CLI asks when you install the extension. Values marked secret are kept in the system credential store, not in a project file. Enter a password or key in that settings screen, never in the chat.

| Setting | Secret | Environment variable | What it is |
| --- | --- | --- | --- |
| Database | no | `PSEUDOGATE_SOURCE` | `demo` (the default), `duckdb:PATH`, `bigquery:PROJECT`, a `postgresql://USER@HOST:5432/DB` URL, or `postgres` to read the `PG*` variables |
| Token key | yes | `PSEUDOGATE_TOKEN_KEY` | The key that makes tokens. Keep it to keep tokens the same across runs. Not needed on the demo. |
| Postgres password | yes | `PGPASSWORD` | The password of the Postgres user. Use a read-only user. |
| BigQuery key file | no | `GOOGLE_APPLICATION_CREDENTIALS` | A service-account key file; without it BigQuery uses gcloud sign-in |

Codex has no settings screen for plugins: it passes these four variables from the environment Codex starts in, so set them there. With none set, the server serves the demo.

To see what a setup would serve before you connect an agent, run `pseudogate check` with the same settings. It lists the tables served and which columns become tokens, prints no value or secret, and exits 0 when ready.

## Licence

Apache-2.0, in `LICENSE`.
