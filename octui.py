#!/usr/bin/env python3
"""Start a project-specific OpenCode TUI inside Fence.

First use: octui.py --init [PROJECT]
Later:     octui.py [PROJECT]

Per-project access, written to <project>/fence.json (on top of the shared
Fence config):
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
from occommon import OcError, POLICY_FILE


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", nargs="?", type=Path, default=Path.cwd())
    parser.add_argument("-i", "--init", action="store_true",
                        help="initialize the project if it has no private storage")
    parser.add_argument("-r", "--allow-read", action="append", metavar="PATH",
                        help="let this project read PATH (repeatable); written to "
                             "the project's fence.json")
    parser.add_argument("-w", "--allow-write", action="append", metavar="PATH",
                        help="let this project write to PATH (repeatable)")
    parser.add_argument("-d", "--allow-domain", action="append", metavar="DOMAIN",
                        help="let this project reach DOMAIN (repeatable)")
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
        occommon.require_binaries(("bwrap", "fence", "opencode"))
    except OcError as exc:
        parser.error(str(exc))

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("octui.py needs a terminal; run it from an interactive shell")

    if args.allow_read or args.allow_write or args.allow_domain:
        try:
            entries = occommon.update_policy(project, args.allow_read,
                                             args.allow_write, args.allow_domain)
        except OcError as exc:
            parser.error(str(exc))
        print(f"Updated {project / POLICY_FILE}: "
              f"{len(entries['allowRead'])} read folder(s), "
              f"{len(entries['allowWrite'])} write folder(s), "
              f"{len(entries['allowedDomains'])} domain(s)", flush=True)

    try:
        private = occommon.ensure_private(project)
    except OcError as exc:
        parser.error(str(exc))
    if args.init:
        print(f"Initialized project storage: {private}", flush=True)

    env = occommon.sandbox_env(private)
    cmd = occommon.tui_command()
    print(f"Project: {project}", flush=True)
    print(f"Storage: {private}", flush=True)
    print(f"Starting: {' '.join(cmd)}", flush=True)

    # Replace this process with the sandbox so the TUI owns the terminal:
    # Ctrl+C, resizing and the exit status pass through untouched. Do NOT use a
    # new session here (unlike the server launchers).
    os.chdir(project)
    try:
        os.execvpe(cmd[0], cmd, env)
    except OSError as exc:
        print(f"Could not start Fence: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
