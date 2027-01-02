#!/usr/bin/env python3
"""Start a project-specific OpenCode TUI inside Fence.

First use: octui.py --init [PROJECT]
Later:     octui.py [PROJECT]

Per-project access is written to the host-side policy
(~/.config/ocdash/projects/<id>/policy.jsonc) and mirrored into the project's
derived <project>/opencode.json:
    octui.py --init --allow-read ~/shared --allow-domain docs.example.com [PROJECT]

Like ocweb.py, this only ever launches OpenCode through Fence, keeps the
project's data in <project>/.opencode-local/, and never connects to another
OpenCode server. The TUI runs with its own private server (--standalone), so
one terminal equals one project.
"""

import argparse
import os
from pathlib import Path
import sys

import occommon
from occommon import OcError


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", nargs="?", type=Path, default=Path.cwd())
    parser.add_argument("-i", "--init", action="store_true",
                        help="initialize the project if it has no private storage")
    parser.add_argument("-r", "--allow-read", action="append", metavar="PATH",
                        help="let this project read PATH (repeatable); written to "
                             "the project's fence.json and opencode.json")
    parser.add_argument("-w", "--allow-write", action="append", metavar="PATH",
                        help="let this project write to PATH (repeatable)")
    parser.add_argument("-d", "--allow-domain", action="append", metavar="DOMAIN",
                        help="let this project reach DOMAIN (repeatable)")
    parser.add_argument("--deny-command", action="append", metavar="COMMAND",
                        help="block COMMAND in this project (repeatable)")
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

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("octui.py needs a terminal; run it from an interactive shell")

    if (args.allow_read or args.allow_write or args.allow_domain
            or args.deny_command or args.allow_command):
        try:
            entries = occommon.update_personal_policy(
                project, args.allow_read, args.allow_write, args.allow_domain,
                args.allow_command, args.deny_command)
        except OcError as exc:
            parser.error(str(exc))
        print(f"Updated this project's host policy: "
              f"{len(entries['allowRead'])} read folder(s), "
              f"{len(entries['allowWrite'])} write folder(s), "
              f"{len(entries['allowedDomains'])} domain(s), "
              f"{len(entries['allowCommands'])} allowed and "
              f"{len(entries['denyCommands'])} denied command(s)", flush=True)

    try:
        private = occommon.ensure_private(project)
    except OcError as exc:
        parser.error(str(exc))
    if args.init:
        print(f"Initialized project storage: {private}", flush=True)

    # One project, one OpenCode instance: this also catches a browser server
    # (ocdash.py / ocweb.py) that has the project open. The kernel releases the
    # lock when the sandbox exits, so there is no stale lock to clear.
    try:
        lock = occommon.acquire_lock(private, "tui")
    except OcError as exc:
        parser.error(str(exc))

    env = occommon.sandbox_env(private)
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
    cmd = occommon.tui_command(settings, expose=[snapshot])
    print(f"Project: {project}", flush=True)
    print(f"Storage: {private}", flush=True)
    print(f"Starting: {' '.join(cmd)}", flush=True)

    # Replace this process with Fence so the TUI owns the terminal: Ctrl+C,
    # resizing and the exit status pass through untouched. Do NOT use a new
    # session here (unlike the server launchers). Clearing close-on-exec keeps
    # the lock fd open across exec, so the lock lasts as long as the TUI.
    os.set_inheritable(lock.fd, True)
    os.chdir(project)
    try:
        os.execvpe(cmd[0], cmd, env)
    except OSError as exc:
        lock.release()
        print(f"Could not start Fence: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
