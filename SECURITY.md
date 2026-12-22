# Security policy

## Reporting a vulnerability

Report it privately. Open the repository's
[Security tab](https://github.com/zichengalexzhao/pseudogate/security) and choose
**Report a vulnerability**. GitHub keeps that report visible only to the maintainer and
you until a fix is out. Please do not open a public issue or post the details in a pull
request.

Include:

- the pseudogate version (`pseudogate --version`) and the source you served (DuckDB,
  Postgres or BigQuery);
- the smallest config and query that show the problem;
- what you could read or change that you should not be able to.

Use made-up data in a reproduction. Do not send real personal data.

## What is in scope

- Raw values reaching the agent through a query that pseudogate accepts, such as a
  bypass of the token rules, a function that returns the column unchanged, or an error
  message that quotes a raw value.
- Anything that lets a query write, read a table pseudogate does not serve, or read a
  file or the network through the database.
- Leaks of the token key, such as in a log line, an error or a reply.
- Signing in to `pseudogate serve-pg` without its password, or seeing a table or schema it
  does not serve through its catalog.

Out of scope: a client or agent that opens its own database connection (see "Where the
gateway stops" in the README), and a database server's own weaknesses.

## Supported versions

Fixes go to the latest release. Older releases are not patched.
