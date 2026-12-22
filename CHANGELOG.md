# Changelog

All notable changes to pseudogate are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Personal columns are detected by name when no config labels them: `email`, `phone`,
  `full_name` and similar names, with a startup line for each one. `detect: off|names`
  and `public:` control it, and `strict: true` tokenizes every unlabelled text, JSON or
  array column until it is listed under `public:`.
- `pseudogate suggest` works on a plain install, proposing labels from column names.
- Value detection: with the `presidio` extra and its spaCy model installed, startup also
  checks sampled values of unlabelled columns, and `detect` defaults to `values`.
- A demo recording and install snippets for Claude Code, Claude Desktop, Cursor and VS Code.
- Try-it steps for Postgres and BigQuery with the packaged demo labels and the demo data
  (`examples/bigquery_demo` holds the CSV files for BigQuery).
- `SECURITY.md`, `CONTRIBUTING.md`, issue templates and `glama.json`.

### Changed

- The README's Try-it steps set `PSEUDOGATE_TOKEN_KEY`, so tokens stay the same across
  starts.

## [0.1.0] - 2026-12-21

### Added

- Read-only MCP gateway over DuckDB, Postgres and BigQuery. Personal columns come back as
  stable tokens computed in the database, with labels from a config file, dbt column meta
  and BigQuery policy tags.
- Free-text cleaning with Presidio (`--clean-free-text`).
- `pseudogate flow`, a check that follows personal columns through a dbt project, and a
  GitHub Action that runs it.
