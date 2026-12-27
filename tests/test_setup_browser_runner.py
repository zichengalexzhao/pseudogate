import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest


NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(os.name != "posix" or not NODE, reason="the offline browser stand-in needs Node.js and POSIX")

BROWSER = """
import json, os, signal, sys
from pathlib import Path

mode, *args = sys.argv[1:]
profile = Path(next(arg for arg in args if arg.startswith('--user-data-dir=')).partition('=')[2])

def graceful_shutdown(*_):
    Path('term-profile-present').write_text(str(profile.is_dir()))

def backstop(*_):
    Path('backstop').touch()
    raise SystemExit(2)

if mode == 'silent':
    signal.signal(signal.SIGTERM, graceful_shutdown)
signal.signal(signal.SIGALRM, backstop)
signal.alarm(14)
Path('launch.json').write_text(json.dumps(dict(args=args, pid=os.getpid(), empty=not any(profile.iterdir()))))
if mode == 'reject':
    request = bytearray()
    while (byte := os.read(3, 1)) not in (b'', b'\\0'):
        request.extend(byte)
    reply = dict(id=json.loads(request)['id'], error=dict(code=-32000))
    os.write(4, json.dumps(reply).encode() + b'\\0')
while True:
    signal.pause()
"""


def run_browser_stand_in(tmp_path, mode, error):
    browser = tmp_path / "browser"
    browser.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -c {shlex.quote(BROWSER)} {mode} "$@"\n')
    browser.chmod(0o700)
    runner = Path(__file__).with_name("setup_browser.mjs")
    settings = dict(browser=str(browser), scratch=str(tmp_path), address="http://127.0.0.1:9/", expect=[])
    result = subprocess.run([NODE, str(runner)], cwd=tmp_path, input=json.dumps(settings),
                            text=True, capture_output=True, timeout=18)
    assert result.returncode != 0 and error in result.stderr, result.stderr
    launch = json.loads((tmp_path / "launch.json").read_text())
    profiles = [Path(arg.split("=", 1)[1]) for arg in launch["args"] if arg.startswith("--user-data-dir=")]
    assert len(profiles) == 1 and profiles[0].parent == tmp_path and launch["empty"]
    assert not profiles[0].exists()
    with pytest.raises(ProcessLookupError):
        os.kill(launch["pid"], 0)
    return launch["args"]


def test_setup_browser_uses_a_private_pipe_and_the_mac_mock_keychain(tmp_path):
    args = run_browser_stand_in(tmp_path, "reject", "Browser rejected Target.createTarget: -32000")
    assert "--remote-debugging-pipe" in args
    assert not any(arg.startswith("--remote-debugging-port") for arg in args)
    assert ("--use-mock-keychain" in args) is (sys.platform == "darwin")


def test_setup_browser_stops_a_silent_child_before_deleting_its_profile(tmp_path):
    run_browser_stand_in(tmp_path, "silent", "Browser did not respond to Target.createTarget")
    assert (tmp_path / "term-profile-present").read_text() == "True"
    assert not (tmp_path / "backstop").exists(), "the runner left the browser alive until its test backstop"
