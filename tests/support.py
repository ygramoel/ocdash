"""Shared helpers for the ocdash test suite.

Nothing here is test-case specific: it only fixes up imports, builds PATHs that
point at the stub sandbox tools, and wraps subprocess handling so the test
modules stay readable.

Layout of the suite
-------------------

``test_occommon.py``, ``test_ocdash.py`` and ``test_launchers.py`` run anywhere,
including inside an ocdash sandbox. ``test_launchers.py`` replaces
``bwrap``/``fence``/``opencode``/``socat`` with the stubs in ``tests/stubs`` (by
putting that directory first on ``PATH``), so the real launchers can be exercised
without creating a real sandbox.

``test_smoke_host.py`` needs the real ``bwrap`` and ``fence`` and is skipped
automatically when the suite itself runs inside a sandbox.
"""

import json
import os
import pty
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STUBS = Path(__file__).resolve().parent / "stubs"
STUB_LOG_VAR = "OCDASH_TEST_STUB_LOG"

# The launchers live at the repository root as top-level modules; import them.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def free_port():
    """A currently free TCP port on 127.0.0.1."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def stub_path_env(base=None):
    """An environment whose sandbox tools are the test stubs."""
    env = dict(base or os.environ)
    env["PATH"] = os.pathsep.join([str(STUBS), env.get("PATH", "")])
    env.setdefault("PYTHONUNBUFFERED", "1")
    return env


class Recorder:
    """Reads the JSON lines the stub binaries append to the stub log."""

    def __init__(self, path):
        self.path = Path(path)

    def entries(self):
        if not self.path.exists():
            return []
        records = []
        for line in self.path.read_text().splitlines():
            line = line.strip()
            if line:
                records.append(json.loads(line))
        return records

    def of_kind(self, kind):
        return [entry for entry in self.entries() if entry.get("kind") == kind]


class Launcher:
    """A launcher script started as a child process with live output.

    Output is collected on a background thread so ``wait_for`` can watch for a
    line (or the process exiting) without blocking.
    """

    def __init__(self, script, args, env, cwd=None):
        self.lines = []
        self._done = threading.Event()
        self.proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / script), *args],
            cwd=str(cwd or REPO_ROOT), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1)
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.lines.append(line)
        finally:
            self.proc.stdout.close()
            self._done.set()

    def output(self):
        return "".join(self.lines)

    def wait_for(self, needle, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(needle in line for line in self.lines):
                return True
            if self.proc.poll() is not None and self._done.is_set():
                return False
            time.sleep(0.05)
        return False

    def wait(self, timeout=15):
        """Wait for exit and return the exit code."""
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop()
            code = self.proc.wait()
        self._reader.join(timeout=5)
        return code

    def stop(self, timeout=15):
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._reader.join(timeout=5)


def run_in_pty(script, args, env, cwd=None):
    """Run a launcher under a pseudo-terminal; octui.py requires a TTY.

    Returns ``(exit_code, combined_output)``.
    """
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / script), *args],
            cwd=str(cwd or REPO_ROOT), env=env,
            stdin=slave, stdout=slave, stderr=slave)
    finally:
        os.close(slave)
    chunks = []
    while True:
        try:
            data = os.read(master, 4096)
        except OSError:  # the slave side closed
            break
        if not data:
            break
        chunks.append(data)
    os.close(master)
    try:
        code = proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = proc.wait()
    return code, b"".join(chunks).decode("utf-8", "replace")
