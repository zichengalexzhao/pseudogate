"""Run a pseudogate command as a person runs it in a terminal, or as an agent's shell tool runs it.

stdin and stdout sit on a pseudo-terminal, as in a person's terminal, or on a pipe and /dev/null,
as in an agent's shell tool, which has no terminal. stderr always goes to the pseudo-terminal, so a
refusal is read the same way in every case.
"""

from __future__ import annotations

import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

from conftest import TEST_KEY


def environment(**changes) -> dict:
    """This test run's environment without PSEUDOGATE_ variables, with the test key, and with
    each change set, or removed when it is None."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("PSEUDOGATE_")}
    env["PSEUDOGATE_TOKEN_KEY"] = TEST_KEY
    for name, value in changes.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def run(
    command: list[str],
    cwd: Path,
    *,
    stdin_terminal=True,
    stdout_terminal=True,
    env=None,
    prompt: str = "",
    typed: list[str] = (),
    timeout=120,
    launcher: list[str] = ("-m", "pseudogate"),
) -> tuple[int, str, float]:
    """Run `pseudogate COMMAND`; return its exit code, everything the terminal showed, and the seconds it took.

    Each time the terminal shows ``prompt`` at its end, the next line of ``typed`` is typed, as a
    person types it after reading the prompt; the terminal echoes it, as a person's does.
    ``launcher`` is what Python runs before COMMAND, such as a -c script that sets up a stand-in store.
    """
    master, slave = pty.openpty()
    started = time.monotonic()
    process = subprocess.Popen(
        [sys.executable, *launcher, *command],
        stdin=slave if stdin_terminal else subprocess.DEVNULL,
        stdout=slave if stdout_terminal else subprocess.PIPE,
        stderr=slave,
        cwd=cwd,
        env=environment() if env is None else env,
    )
    os.close(slave)
    output = b""
    lines = list(typed)
    deadline = started + timeout
    try:
        while True:
            ready, _, _ = select.select([master], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                process.kill()
                raise AssertionError(f"pseudogate {command[0]} ran past {timeout} s")
            try:
                chunk = os.read(master, 4096)
            except OSError:  # Linux reports the closed far end of a pseudo-terminal as EIO
                break
            if not chunk:
                break
            output += chunk
            if lines and prompt and output.endswith(prompt.encode("utf-8")):
                os.write(master, lines.pop(0).encode("utf-8") + b"\n")
        if process.stdout is not None:
            output += process.stdout.read()
        code = process.wait(timeout)
    finally:
        os.close(master)
        if process.stdout is not None:
            process.stdout.close()
    return code, output.decode("utf-8").replace("\r\n", "\n"), time.monotonic() - started
