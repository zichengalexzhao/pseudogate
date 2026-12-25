# pseudogate plugin

This plugin adds [pseudogate](https://github.com/zichengalexzhao/pseudogate) to Claude Code, Codex and Gemini CLI as an MCP server. pseudogate sits between the agent and a DuckDB, Postgres, MySQL, MariaDB or BigQuery database. The agent sends one read-only `SELECT` at a time, and personal columns such as names, emails and phone numbers come back as stable tokens that it can still join, group and count on. Raw values of the columns it tokenizes never reach the agent.

With no settings the plugin serves a made-up demo shop on DuckDB, so you can try it without a database. On your own database, without a config file the plugin picks personal columns by their names and checks values for fixed patterns such as email addresses and phone numbers (no names, which need the presidio extra), and a personal value those miss comes back as stored. A column named like a secret, such as `api_key` or `password_hash`, is left out, and a query that names it is refused. `list_tables` shows which columns become tokens. To label more columns, list `public:` tables or turn on strict mode, write a `pseudogate.yaml` and set its path in the Config file setting below. It adds four tools, `schema`, `list_tables`, `describe_table` and `run_query`, and two skills: `pseudogate` (what the tools and tokens are) and `pseudogate-setup` (how to connect a real database).

## What it runs

The plugin starts one local process on your computer, `uv run --locked pseudogate`. `uv` installs exactly the release pinned in this folder's `uv.lock` (from PyPI, with the Postgres and BigQuery drivers) the first time it starts, from pypi.org and files.pythonhosted.org, and nothing else is fetched afterwards. On a computer with no Python 3.11 or later, such as a stock Mac, `uv` first downloads one from releases.astral.sh. The process connects to the database you name, using the credentials you give it, and sends only read-only queries. It sends nothing to any other service. Install [uv](https://docs.astral.sh/uv/) first.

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

Claude Code asks for these when you enable the plugin, and Gemini CLI asks when you install the extension. Values marked secret are kept by Claude Code in its credential store, which is a file in `~/.claude` where the computer has no keychain, and by Gemini CLI in the system keychain; neither is a project file. Enter a password or key in that settings screen, never in the chat.

| Setting | Secret | Environment variable | What it is |
| --- | --- | --- | --- |
| Database | no | `PSEUDOGATE_SOURCE` | `demo` (the default), `duckdb:PATH`, `bigquery:PROJECT`, a `postgresql://USER@HOST:5432/DB` URL, or `postgres` to read the `PG*` variables |
| Token key | yes | `PSEUDOGATE_TOKEN_KEY` | The key that makes tokens. Keep it to keep tokens the same across runs. Not needed on the demo. |
| Postgres password | yes | `PGPASSWORD` | The password of the Postgres user. Use a read-only user. |
| BigQuery key file | no | `GOOGLE_APPLICATION_CREDENTIALS` | A service-account key file; without it BigQuery uses gcloud sign-in |
| Config file | no | `PSEUDOGATE_CONFIG` | The path of a `pseudogate.yaml`; without it, personal columns are picked by name, and values are checked by fixed patterns |

Codex has no settings screen for plugins: it passes these five variables, and the `PG*` ones for `postgres`, from the environment Codex starts in, so set them there. With none set, the server serves the demo. Codex and Gemini CLI start the server with `sh serve.sh`, so they need a POSIX shell (not native Windows), and a relative `duckdb:PATH` is read from the plugin's folder, so give a full path.

To see what a database would serve before you connect an agent, run `uvx --python 3.12 --from 'pseudogate[postgres,bigquery]==VERSION' pseudogate check --postgres URL` in a terminal, with VERSION the release in this folder's `pyproject.toml` and `--duckdb PATH` or `--bigquery PROJECT` for the others. A plugin install puts no `pseudogate` command on your path, and this check does not use the secret settings, so a Postgres that needs a password answers only after you save them and restart; use `list_tables` then. The check lists the tables served and which columns become tokens, prints no value or secret, and exits 0 when ready.

## Licence

Apache-2.0, in `LICENSE`.
