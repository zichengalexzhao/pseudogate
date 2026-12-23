# pseudogate skills

This plugin holds two skills for agents that read a database through
[pseudogate](https://github.com/zichengalexzhao/pseudogate), an MCP server between an agent
and a Postgres, BigQuery or DuckDB database. pseudogate returns personal columns such as
names, emails and phone numbers as stable tokens that the agent can still join, group and
count on. This plugin contains no server and runs no code; it holds only the two skills.

- `pseudogate` explains the four tools, `schema`, `list_tables`, `describe_table` and `run_query`,
  and what the tokens in a result mean, including why a typed filter on a token column is
  refused and a token from an earlier result is used instead.
- `pseudogate-setup` walks a person through connecting a real database, and keeps passwords
  and the token key out of the chat.

## The server is separate

The skills describe tools that come from the pseudogate server, which this plugin does not
install. To add the server, follow the Plugins section of the
[pseudogate README](https://github.com/zichengalexzhao/pseudogate#plugins), which covers
Claude Code, Codex and Gemini CLI. The skills match the ones in that plugin, except that the setup skill points to the README for the check command.

## Install

```sh
claude plugin marketplace add zichengalexzhao/pseudogate
claude plugin install pseudogate-skills@pseudogate
```

## License

Apache-2.0, in the LICENSE file beside this one.
