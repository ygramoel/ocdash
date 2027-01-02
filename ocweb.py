#!/usr/bin/env python3
"""Start a project-specific OpenCode browser server inside Fence.

First use: ocweb.py --init [PROJECT]
Later:     ocweb.py [PROJECT]

Per-project access is written to the host-side policy
(~/.config/ocdash/projects/<id>/policy.jsonc) and mirrored into the project's
derived <project>/opencode.json:
    ocweb.py --init --allow-read ~/shared --allow-domain docs.example.com [PROJECT]

The launcher uses Fence's own configuration discovery. It never launches
OpenCode directly, and never connects to an existing server.

Each run generates a fresh random server password and opens the browser with
a startup auth_token URL, so no login step is needed.
"""

import argparse
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
import webbrowser

import occommon
from occommon import OcError, PolicyError, PORT_FILE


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
    parser.add_argument("-r", "--allow-read", action="append", metavar="PATH",
                        help="let this project read PATH (repeatable); written to "
                             "the project's fence.json and opencode.json")
    parser.add_argument("-w", "--allow-write", action="append", metavar="PATH",
                        help="let this project write to PATH (repeatable)")
    parser.add_argument("-d", "--allow-domain", action="append", metavar="DOMAIN",
                        help="let this project reach DOMAIN (repeatable)")
    parser.add_argument("--deny-command", action="append", metavar="COMMAND",
                        help="block COMMAND in this project (repeatable); written "
                             "to the project's host policy")
    parser.add_argument("--allow-command", action="append", metavar="COMMAND",
                        help="permit COMMAND in this project, overriding a matching "
                             "global deny (repeatable)")
    args = parser.parse_args()

    try:
        project = occommon.resolve_project(args.project)
    except OcError as exc:
        parser.error(str(exc))

    private = project / occommon.PRIVATE_NAME
    if private.is_symlink():
        parser.error(f"private storage must not be a symlink: {private}")
    if private.exists() and not private.is_dir():
        parser.error(f"private storage is not a directory: {private}")
    if not private.is_dir() and not args.init:
        parser.error(f"uninitialized project: {project}; run with --init first")

    try:
        occommon.require_binaries(("bwrap", "fence", "opencode", "socat"))
    except OcError as exc:
        parser.error(str(exc))

    # The port is saved per project: browser storage (including the list of
    # used projects) belongs to the origin, which includes the port. A copy must
    # not inherit it, or the two projects would share one origin.
    saved = None if occommon.copied_from(project) else occommon.stored_port(private)
    port = args.port if args.port is not None else (saved or occommon.free_port())
    if not 1 <= port <= 65535:
        parser.error("port must be in 1..65535")

    # Fence runs with --settings pointing at the generated host-side policy
    # (see prepare_project below), so the agent can never rewrite the policy
    # that confines it. A missing or incorrect policy makes Fence fail, not a
    # fallback to running OpenCode without a sandbox.
    try:
        private = occommon.ensure_private(project)
    except OcError as exc:
        parser.error(str(exc))
    if args.init:
        print(f"Initialized project storage: {private}", flush=True)

    # One project, one OpenCode instance: this lock also covers the TUI, which
    # has no port, so check it before the port-in-use test. It is released when
    # the server (or the sandbox that inherits its fd) exits.
    try:
        lock = occommon.acquire_lock(private, "server")
    except OcError as exc:
        parser.error(str(exc))

    if occommon.listening(port):
        hint = " (the saved port of this project)" if port == saved else ""
        parser.error(f"port {port}{hint} is already in use; use --port to pick another")
    if args.port is None and saved is None:
        port_path = private / PORT_FILE
        if port_path.is_symlink():
            parser.error(f"port file must not be a symlink: {port_path}")
        port_path.write_text(f"{port}\n")

    if (args.allow_read or args.allow_write or args.allow_domain
            or args.deny_command or args.allow_command):
        try:
            entries = occommon.update_personal_policy(
                project, args.allow_read, args.allow_write, args.allow_domain,
                args.allow_command, args.deny_command)
        except PolicyError as exc:
            parser.error(str(exc))
        print(f"Updated this project's host policy: "
              f"{len(entries['allowRead'])} read folder(s), "
              f"{len(entries['allowWrite'])} write folder(s), "
              f"{len(entries['allowedDomains'])} domain(s), "
              f"{len(entries['allowCommands'])} allowed and "
              f"{len(entries['denyCommands'])} denied command(s)", flush=True)

    # Fresh credentials for every run. 24 random bytes as hex (48 chars) keeps
    # "opencode:<password>" a multiple of 3 bytes, so the base64 token has no
    # padding. The password is visible to the sandboxed agent (it inherits the
    # server's environment); it is only protection against everything else.
    password = secrets.token_hex(24)
    env = occommon.sandbox_env(private, password)
    try:
        settings, snapshot, resolved, warning = occommon.prepare_project(project)
    except OcError as exc:
        lock.release()
        parser.error(str(exc))
    problems = occommon.readiness_problems(project, resolved)
    if problems:
        lock.release()
        parser.error("; ".join(problems))
    if warning:
        print(f"warning: {warning}", file=sys.stderr, flush=True)
    cmd = occommon.server_command(port, settings, lock.sandbox_fd(),
                                  expose=[snapshot])
    base_url = f"http://127.0.0.1:{port}"
    login_url = occommon.login_url(port, password)
    print(f"Project: {project}", flush=True)
    print(f"Storage: {private}", flush=True)
    print(f"Starting: {' '.join(cmd)}", flush=True)

    try:
        # pass_fds keeps the lock fd open in the child; `bwrap --sync-fd` then
        # holds the lock for the server's lifetime, even if this launcher dies.
        process = subprocess.Popen(cmd, cwd=project, env=env, start_new_session=True,
                                   pass_fds=(lock.fd,))
    except OSError as exc:
        lock.release()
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
            if occommon.listening(port) and occommon.answering(port, password):
                print(f"Server ready: {base_url}", flush=True)
                occommon.register_project(port, password)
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
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
