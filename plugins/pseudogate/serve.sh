#!/bin/sh
# Starts the pinned pseudogate for Codex and Gemini CLI, whose plugin manifests have no
# default for a setting: with no database set it serves the made-up demo shop. It runs
# from this folder so that uv reads the lockfile beside it.
cd "$(dirname "$0")" || exit 1
PSEUDOGATE_SOURCE="${PSEUDOGATE_SOURCE:-demo}"
export PSEUDOGATE_SOURCE
exec uv run --locked pseudogate
