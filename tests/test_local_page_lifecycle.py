"""VEIL-487 requires the shared local launcher to bind loopback and stop on interruption."""

import os
import pty
import select
import signal
import subprocess
import sys
from urllib.request import urlopen


CHILD = '''from pseudogate.local_page import serve_local
serve_local(version=1, capabilities=("terminal_launcher",),
            assets={"/": (b"local editor", "text/html")}, no_browser=True)
'''


def test_terminal_local_page_serves_then_stops_on_interrupt():
    master, slave = pty.openpty()
    process = subprocess.Popen([sys.executable, "-c", CHILD], stdin=slave, stdout=slave,
                               stderr=subprocess.PIPE, start_new_session=True)
    os.close(slave)
    try:
        assert select.select([master], [], [], 10)[0], "Local page did not announce an address"
        address = os.read(master, 4096).decode().strip()
        assert address.startswith("http://127.0.0.1:")
        with urlopen(address.split("#", 1)[0], timeout=5) as response:
            assert response.read() == b"local editor"
            assert response.headers["Cache-Control"] == "no-store"
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=10)
        assert process.returncode == 0
    finally:
        os.close(master)
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
