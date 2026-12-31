import json
import os
from pathlib import Path
import select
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
profile.mkdir(parents=True, exist_ok=True)

def graceful_shutdown(*_):
    Path('term-profile-present').write_text(str(profile.is_dir()))

def backstop(*_):
    Path('backstop').touch()
    raise SystemExit(2)

if mode == 'silent':
    signal.signal(signal.SIGTERM, graceful_shutdown)
signal.signal(signal.SIGALRM, backstop)
signal.alarm(14)
os.open('browser-lifetime', os.O_WRONLY)
Path('launch.json').write_text(json.dumps(dict(args=args, pid=os.getpid(), empty=not any(profile.iterdir()))))

with os.fdopen(3, 'rb') as pipe:
    request = bytearray()
    while (byte := pipe.read(1)):
        if byte != b'\\0':
            request.extend(byte)
            continue
        command = json.loads(request)
        request.clear()
        method = command['method']
        reply = dict(id=command['id'])
        if mode == 'reject':
            reply['error'] = dict(code=-32000)
        elif method == 'Page.navigate':
            Path('navigation-stalled').touch()
            while True:
                signal.pause()
        else:
            reply['result'] = {'Target.createTarget': {'targetId': 'target'},
                               'Target.attachToTarget': {'sessionId': 'session'}}.get(method, {})
        os.write(4, json.dumps(reply).encode() + b'\\0')
"""


def run_browser_stand_in(tmp_path, mode, error, runner_name):
    browser = tmp_path / "browser"
    browser.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -c {shlex.quote(BROWSER)} {mode} "$@"\n')
    browser.chmod(0o700)
    runner = Path(__file__).with_name(runner_name)
    settings = dict(browser=str(browser), scratch=str(tmp_path), profile=str(tmp_path / "shared-profile"),
                    address="http://127.0.0.1:9/", expect=[])
    lifetime = tmp_path / "browser-lifetime"
    os.mkfifo(lifetime)
    reader = os.open(lifetime, os.O_RDONLY | os.O_NONBLOCK)
    try:
        result = subprocess.run([NODE, str(runner)], cwd=tmp_path, input=json.dumps(settings),
                                text=True, capture_output=True, timeout=18)
        assert (tmp_path / "launch.json").exists(), result.stderr
        # Keep even a deliberately broken runner's child inside the test lifetime.
        assert select.select([reader], [], [], 7)[0] and os.read(reader, 1) == b""
    finally:
        os.close(reader)
    assert result.returncode != 0 and error in result.stderr, result.stderr
    launch = json.loads((tmp_path / "launch.json").read_text())
    profiles = [Path(arg.split("=", 1)[1]) for arg in launch["args"] if arg.startswith("--user-data-dir=")]
    assert len(profiles) == 1 and profiles[0].parent == tmp_path and launch["empty"]
    assert not profiles[0].exists()
    with pytest.raises(ProcessLookupError):
        os.kill(launch["pid"], 0)
    return launch["args"]


@pytest.mark.parametrize("runner_name", ["setup_browser.mjs", "shared_page_browser.mjs"])
def test_setup_browser_uses_a_private_pipe_and_the_mac_mock_keychain(tmp_path, runner_name):
    args = run_browser_stand_in(tmp_path, "reject", "Browser rejected Target.createTarget: -32000", runner_name)
    assert "--remote-debugging-pipe" in args
    assert not any(arg.startswith("--remote-debugging-port") for arg in args)
    assert ("--use-mock-keychain" in args) is (sys.platform == "darwin")


@pytest.mark.parametrize("runner_name", ["setup_browser.mjs", "shared_page_browser.mjs"])
def test_setup_browser_stops_a_silent_child_before_deleting_its_profile(tmp_path, runner_name):
    run_browser_stand_in(tmp_path, "silent", "Browser did not respond to page load", runner_name)
    assert (tmp_path / "navigation-stalled").exists()
    assert (tmp_path / "term-profile-present").read_text() == "True"
    assert not (tmp_path / "backstop").exists(), "the runner left the browser alive until its test backstop"
