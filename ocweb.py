#!/usr/bin/env python3
"""Start a project-specific OpenCode browser server inside Fence.

First use: ocweb.py --init [PROJECT]
Later:     ocweb.py [PROJECT]

The launcher uses Fence's own configuration discovery. It never launches
OpenCode directly, and never connects to an existing server.

Each run generates a fresh random server password and opens the browser with
a startup auth_token URL, so no login step is needed.
"""

import argparse
import base64
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

PRIVATE_NAME = ".opencode-local"
PORT_FILE = "port"
USERNAME = "opencode"


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def auth_token(password):
    """Base64 of "user:password", as expected by OpenCode's ?auth_token=."""
    return base64.b64encode(f"{USERNAME}:{password}".encode()).decode()


def answering(port, password):
    """True once the HTTP server itself responds (not just the TCP port).

    Fence forwards the port through a bridge, so a plain TCP connect can
    succeed before OpenCode is ready. Any HTTP response counts as ready.
    """
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/info",
        headers={"Authorization": f"Basic {auth_token(password)}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=1):
            return True
    except urllib.error.HTTPError:
        return True  # the server answered, whatever the status
    except (OSError, ValueError):
        return False


def stored_port(private):
    """The port saved for this project, or None. A stable port keeps the
    browser origin (and so the browser's list of used projects) stable."""
    path = private / PORT_FILE
    if path.is_symlink():
        return None
    try:
        value = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return value if 1 <= value <= 65535 else None


def register_project(port, password):
    """Resolve the server's own location, which registers its project on the
    server, so the project shows up in OpenCode's list of recent projects."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/location",
        headers={"Authorization": f"Basic {auth_token(password)}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5):
            return True
    except (OSError, ValueError) as exc:
        print(f"Warning: could not register the project: {exc}", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", nargs="?", type=Path, default=Path.cwd())
    parser.add_argument("-i", "--init", action="store_true",
                        help="initialize the project if it has no private storage")
    parser.add_argument("--port", type=int,
                        help="localhost port for this run (default: the project's "
                             "saved port, chosen at first start)")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open a browser; print the login URL instead")
    args = parser.parse_args()

    try:
        project = args.project.expanduser().resolve(strict=True)
    except OSError as exc:
        parser.error(str(exc))
    if not project.is_dir():
        parser.error(f"not a directory: {project}")
    if project == Path.home().resolve():
        parser.error("refusing to use your home directory as a project")
    if project == Path(project.anchor):
        parser.error("refusing to use the filesystem root as a project")

    private = project / PRIVATE_NAME
    if private.is_symlink():
        parser.error(f"private storage must not be a symlink: {private}")
    if private.exists() and not private.is_dir():
        parser.error(f"private storage is not a directory: {private}")
    if not private.is_dir() and not args.init:
        parser.error(f"uninitialized project: {project}; run with --init first")

    for binary in ("bwrap", "fence", "opencode"):
        if not shutil.which(binary):
            parser.error(f"{binary} not found in PATH")

    # The port is saved per project: browser storage (including the list of
    # used projects) belongs to the origin, which includes the port.
    saved = stored_port(private)
    port = args.port if args.port is not None else (saved or free_port())
    if not 1 <= port <= 65535:
        parser.error("port must be in 1..65535")
    if listening(port):
        hint = " (the saved port of this project)" if port == saved else ""
        parser.error(f"port {port}{hint} is already in use; use --port to pick another")

    # No auto-generated Fence configuration: Fence discovers its shared or
    # project-local policy itself, using the project as the working directory.
    # A missing/incorrect policy should cause Fence to fail, not a fallback
    # to running OpenCode without a sandbox.
    for name in ("data", "state", "cache"):
        folder = private / name
        if folder.is_symlink():
            parser.error(f"private storage subdirectory must not be a symlink: {folder}")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Keep Git (including OpenCode's snapshot repository, which lives inside
    # this folder and snapshots the project's work tree) away from this
    # folder. Otherwise every snapshot captures the snapshot store itself.
    for name in ("npm-cache", "npm-logs"):
        folder = private / name
        if folder.is_symlink():
            parser.error(f"private storage subdirectory must not be a symlink: {folder}")
        folder.mkdir(exist_ok=True, mode=0o700)
    ignore_file = private / ".gitignore"
    if not ignore_file.is_symlink():
        try:
            with open(ignore_file, "x") as handle:
                handle.write("*\n")
        except FileExistsError:
            pass
        except OSError as exc:
            parser.error(f"cannot write {ignore_file}: {exc}")
    if args.init:
        print(f"Initialized project storage: {private}", flush=True)
    if args.port is None and saved is None:
        port_path = private / PORT_FILE
        if port_path.is_symlink():
            parser.error(f"port file must not be a symlink: {port_path}")
        port_path.write_text(f"{port}\n")

    # Fresh credentials for every run. 24 random bytes as hex (48 chars) keeps
    # "opencode:<password>" a multiple of 3 bytes, so the base64 token has no
    # padding. The password is visible to the sandboxed agent (it inherits the
    # server's environment); it is only protection against everything else.
    password = secrets.token_hex(24)
    env = os.environ.copy()
    env.update({
        "XDG_DATA_HOME": str(private / "data"),
        "XDG_STATE_HOME": str(private / "state"),
        "XDG_CACHE_HOME": str(private / "cache"),
        # npm (used for OpenCode plugins) keeps its cache and logs inside the
        # project instead of the shared ~/.npm. Both cases are set to be safe.
        "npm_config_cache": str(private / "npm-cache"),
        "NPM_CONFIG_CACHE": str(private / "npm-cache"),
        "npm_config_logs_dir": str(private / "npm-logs"),
        "NPM_CONFIG_LOGS_DIR": str(private / "npm-logs"),
        "OPENCODE_SERVER_USERNAME": USERNAME,
        "OPENCODE_PASSWORD": password,
    })
    # With `fence -p`, Fence mounts the host's real /tmp into the sandbox,
    # exposing its files and unix sockets. The outer bwrap gives Fence an
    # empty, private /tmp instead, whatever Fence does with it.
    cmd = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
           "fence", "-p", str(port), "--", "opencode", "serve",
           "--hostname", "127.0.0.1", "--port", str(port)]
    base_url = f"http://127.0.0.1:{port}"
    login_url = f"{base_url}/?auth_token={urllib.parse.quote(auth_token(password), safe='')}"
    print(f"Project: {project}", flush=True)
    print(f"Storage: {private}", flush=True)
    print(f"Starting: {' '.join(cmd)}", flush=True)

    try:
        process = subprocess.Popen(cmd, cwd=project, env=env, start_new_session=True)
    except OSError as exc:
        print(f"Could not start Fence: {exc}", file=sys.stderr)
        return 1
    def stop_requested(signum, frame):
        raise KeyboardInterrupt  # same clean shutdown as Ctrl+C

    signal.signal(signal.SIGTERM, stop_requested)
    signal.signal(signal.SIGHUP, stop_requested)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Fence/OpenCode exited with code {process.returncode}")
            if listening(port) and answering(port, password):
                print(f"Server ready: {base_url}", flush=True)
                register_project(port, password)
                if args.no_browser:
                    # Without a browser the login URL is the only way in.
                    print(f"Login URL (contains this run's password): {login_url}",
                          flush=True)
                else:
                    webbrowser.open(login_url)
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("server did not become ready within 30 seconds")
        print("Press Ctrl+C to stop this project's server.", flush=True)
        return process.wait()
    except KeyboardInterrupt:
        print("\nStopping server...", flush=True)
        return 0
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


if __name__ == "__main__":
    sys.exit(main())
