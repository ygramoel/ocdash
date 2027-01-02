#!/usr/bin/env python3
"""Dashboard for project-specific OpenCode servers running inside Fence.

Usage: ocdash.py [--port PORT] [--no-browser]

Starts a small web dashboard on 127.0.0.1 (or, if one is already running,
just opens it). From the dashboard you can add, open, stop, move and remove
projects. Opening a project starts `fence -p PORT -- opencode serve` for it
(unless it is already running) and opens the OpenCode web UI in a new tab,
already logged in.

Files (standard library only, no database):
  ~/.config/ocweb/config.json    {"port": 8750, "roots": ["~/work"]}
  ~/.config/ocweb/projects.json  the project list, including each project's
                                 stable port (mode 600)
  ~/.config/ocweb/secret         the dashboard's access token (mode 600)
  ~/.local/state/ocweb/logs/     one log per project server

"roots" limits which folders the dashboard may browse and add as projects;
hidden (dot-prefixed) folders below a root are never allowed.
Servers run as `bwrap --tmpfs /tmp fence -p PORT -- opencode serve ...`: the
outer bwrap hides the host's /tmp from the sandbox (Fence shares it with -p).
Servers started by the dashboard stop when the dashboard stops. Each server
start gets a fresh random password that lives only in the dashboard's memory;
use the dashboard's Open link to log in (a reloaded tab shows OpenCode's login
screen, because the web UI does not keep credentials from the login link).

Each project also has a Config dialog. It writes <project>/fence.json (which
starts with "extends": "@base") to add extra read folders, write folders and web
domains on top of the shared Fence policy, and can verify the result by running
`fence config show` in the project directory.
"""

import argparse
import errno
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import occommon
from occommon import OcError, PRIVATE_NAME, PORT_FILE, USERNAME

# Exits with a readable message (see occommon.sqlite3_hint) when this Python
# was built without sqlite3, instead of a bare ModuleNotFoundError.
sqlite3 = occommon.require_sqlite3()

import octranscript

DEFAULT_DASHBOARD_PORT = 8750
PROJECT_PORT_RANGE = (10000, 32000)  # below Linux's ephemeral port range
STARTUP_TIMEOUT = 30
MAX_BODY = 64 * 1024
LOG_TAIL_BYTES = 20000
TRANSCRIPT_TTL = 600  # seconds a generated transcript stays downloadable
EDITOR_TIMEOUT = 600  # seconds to wait for the editor to close


def _ascii_name(text):
    """A safe, ASCII-only filename fragment for Content-Disposition."""
    cleaned = text.encode("ascii", "ignore").decode().strip(" .-")
    return cleaned or "transcript"


def _xdg(variable, fallback):
    value = os.environ.get(variable)
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config") / "ocweb"
STATE_DIR = _xdg("XDG_STATE_HOME", ".local/state") / "ocweb"
LOG_DIR = STATE_DIR / "logs"


# ---------------------------------------------------------------- preflight
#
# A start-up check that names what a new user still has to do, so that cloning
# the repository and running ocdash.py is close to enough. Advisory only: it
# reports and never writes configuration. Only what blocks every project (a
# missing sandbox binary) is fatal; the rest is guidance for `--check`, so it is
# not repeated on every start (a warning that repeats stops being read).
# See docs/design-notes.md, "Getting started".

REQUIRED_BINARIES = occommon.SANDBOX_BINARIES


def _find_config(directory, names):
    for name in names:
        path = Path(directory) / name
        if path.is_file() and not path.is_symlink():
            return path
    return None


def fence_config_path():
    """The user's default Fence config, or None if it is not there."""
    return _find_config(_xdg("XDG_CONFIG_HOME", ".config") / "fence",
                        ("fence.jsonc", "fence.json"))


def opencode_config_path():
    """The user's OpenCode config, or None if it is not there."""
    return _find_config(_xdg("XDG_CONFIG_HOME", ".config") / "opencode",
                        ("opencode.jsonc", "opencode.json"))


def missing_roots():
    """The "roots" listed in config.json that are not directories. Read-only:
    unlike load_config, this never writes a default config."""
    path = CONFIG_DIR / "config.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    missing = []
    for raw in data.get("roots") or []:
        if not isinstance(raw, str):
            missing.append(repr(raw))
            continue
        try:
            root = Path(raw).expanduser()
        except (RuntimeError, ValueError):
            missing.append(raw)
            continue
        if not root.is_dir():
            missing.append(raw)
    return missing


def _copy_hint(name, target):
    """The lines that copy a bundled example config into place."""
    example = Path(__file__).resolve().parent / "examples" / name
    if not example.is_file():
        return (f"    start from examples/{name} in the ocdash checkout and\n"
                f"    write it to {target}")
    return ("    copy the example and edit it for your setup:\n"
            f"      mkdir -p {target.parent}\n"
            f"      cp {example} {target}")


# The OpenCode CLI installers, named explicitly because https://opencode.ai/
# offers the desktop download just as prominently. The desktop app is a different
# program: its Linux packages install a command called `opencode` as well, but it
# is a GUI and cannot serve inside the sandbox (see desktop_opencode_error).
OPENCODE_CLI_INSTALLS = ("curl -fsSL https://opencode.ai/v2/install | bash",
                         "npm install -g @opencode/cli")


def _opencode_install_hint():
    lines = ["install the OpenCode CLI (not the desktop app):"]
    return "\n".join(lines + [f"      {command}"
                              for command in OPENCODE_CLI_INSTALLS])


# Where to get each sandbox binary. bubblewrap and socat are distribution
# packages, so the hint uses whichever package manager this machine has; fence and
# opencode come from their own project, so the hint names where to get them (a
# command like `curl ... | sh` is the thing most likely to go stale).
_UPSTREAM_INSTALL = {
    "fence": "https://github.com/fencesandbox/fence",
    "opencode": _opencode_install_hint(),
}
_PACKAGE_NAME = {"bwrap": "bubblewrap", "socat": "socat"}
_PACKAGE_MANAGERS = (
    ("apt-get", "sudo apt install {}"),
    ("dnf", "sudo dnf install {}"),
    ("yum", "sudo yum install {}"),
    ("pacman", "sudo pacman -S {}"),
    ("zypper", "sudo zypper install {}"),
    ("apk", "sudo apk add {}"),
)


def _install_hint(binary):
    """A hint for a missing sandbox binary (possibly several lines)."""
    if binary in _UPSTREAM_INSTALL:
        return _UPSTREAM_INSTALL[binary]
    package = _PACKAGE_NAME.get(binary, binary)
    for manager, command in _PACKAGE_MANAGERS:
        if shutil.which(manager):
            return f"install the '{package}' package  ({command.format(package)})"
    return f"install the '{package}' package with your distribution"


# ----------------------------------------------------------- wrong opencode
#
# The OpenCode desktop app is a GUI: it opens a Wayland or X11 window, and the
# sandbox deliberately provides no display (`bwrap --tmpfs /tmp` hides
# /tmp/.X11-unix, and the example policy denies /run). When the `opencode` on
# PATH is that program rather than the CLI, `opencode serve` dies while setting up
# its event loop, and the dashboard would otherwise show only "server exited with
# code 1". Since the desktop app's Linux packages install a command called
# `opencode` as well, and its download is the prominent one on
# https://opencode.ai/, that is an easy mistake to make and worth naming.
#
# The check is deliberately behavioural, not a guess at the binary's identity: a
# name or a location does not tell the two apart (the curl, npm, Homebrew and
# tarball installs live in four different places, and the desktop .deb shares
# /usr/bin), and the windowing failure is the one signal that is unambiguous.
DESKTOP_OPENCODE_MARKERS = ("OS windowing error", "Wayland connect failed",
                            "xcb_connect failed")


def _looks_like_desktop_opencode(output):
    """True when `output` is a server log that shows the desktop app failing to
    open a window instead of serving. The message names both backends, so more
    than one marker has to match; a single stray mention is not enough."""
    return sum(marker in (output or "")
               for marker in DESKTOP_OPENCODE_MARKERS) > 1


def desktop_opencode_error():
    """The one-line error for a server that failed because PATH's `opencode` is
    the desktop app. The dashboard shows it in a `textContent` row, which cannot
    lay out a list, so both installers go on one line — the same two the hint for
    a missing `opencode` offers."""
    return ("PATH's opencode is the OpenCode desktop app; it needs a display, "
            "which the sandbox does not provide. Install the CLI instead: "
            + " or ".join(OPENCODE_CLI_INSTALLS))


# The other end of the same problem: catch it before a start fails. The desktop
# app answers `--version` with `opencode-rune <version> (stable)` and the CLI with
# `opencode v<version>`, so the banner tells them apart. That is a heuristic and
# it stays advisory: matching only the desktop build's own name means a reworded
# banner costs the report rather than blocking a setup that works. Since it spawns
# a process, only the two places that can act on it ask — `--check`, and the check
# before a project's tab opens — never a plain start.
DESKTOP_OPENCODE_BANNERS = ("rune",)


def _is_desktop_opencode_banner(banner):
    """True when a `--version` banner names the desktop build."""
    text = (banner or "").lower()
    return any(marker in text for marker in DESKTOP_OPENCODE_BANNERS)


def opencode_version(binary, timeout=5):
    """What `binary --version` prints, or None if it could not be read in time."""
    try:
        done = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.decode("utf-8", "replace").strip()


def desktop_opencode_on_path():
    """`(binary, banner)` for the `opencode` on PATH when its `--version` banner
    names the desktop build, else None. Spawns one process, so the caller decides
    when that is worth it."""
    binary = shutil.which("opencode")
    if not binary:
        return None
    banner = opencode_version(binary)
    return (binary, banner) if _is_desktop_opencode_banner(banner) else None


def desktop_banner_warning(binary, banner):
    """The `--check` warning for a `--version` banner that names the desktop
    build: what PATH resolves to, and what to install instead."""
    return ("the opencode in PATH is the desktop app, not the CLI, so no project "
            "can start:\n"
            f"    {binary}: {(banner or '').strip()}\n"
            f"    opencode: {_install_hint('opencode')}")


def start_failure_error(code, output):
    """The error for a server that exited before it became ready."""
    if _looks_like_desktop_opencode(output):
        return desktop_opencode_error()
    return f"server exited with code {code}"


def log_text(pid, limit=LOG_TAIL_BYTES):
    """The tail of a project server's log, or "" when there is none."""
    try:
        with open(LOG_DIR / f"{pid}.log", "rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - limit))
            return log.read().decode("utf-8", "replace")
    except OSError:
        return ""


def preflight(include_hints=False):
    """``(errors, warnings)`` for the start-up report; each a list of lines.

    ``errors`` name what stops every project from starting, so they stop the
    dashboard; they are checked on every start. ``include_hints`` adds the
    non-blocking guidance that belongs in ``--check`` (a missing Fence or
    OpenCode config, a configured root that does not exist) and would otherwise
    repeat on every start. Nothing here writes config."""
    errors, warnings = [], []
    missing = [name for name in REQUIRED_BINARIES if not shutil.which(name)]
    if missing:
        errors.append("\n".join(
            ["not found in PATH: " + ", ".join(missing)]
            + [f"    {name}: {_install_hint(name)}" for name in missing]))
    if not include_hints:
        return errors, warnings

    # Most consequential first: a wrong `opencode` stops every project, before any
    # config is even read.
    found = desktop_opencode_on_path()
    if found:
        warnings.append(desktop_banner_warning(*found))
    config_home = _xdg("XDG_CONFIG_HOME", ".config")
    if fence_config_path() is None:
        warnings.append("no Fence config, so a project has no shared policy;"
                        "\n" + _copy_hint("fence.jsonc",
                                          config_home / "fence" / "fence.jsonc"))
    if opencode_config_path() is None:
        warnings.append(
            "no OpenCode config, so no model provider of your own is set up;"
            "\n    OpenCode's free models work without one — a fine way to start."
            "\n    To add your own, make this edit on the host (the sandbox lets"
            "\n    the agent read this config, never write it):\n"
            + _copy_hint("opencode.jsonc",
                         config_home / "opencode" / "opencode.jsonc"))
    for root in missing_roots():
        warnings.append(f"configured root does not exist: {root}")
    return errors, warnings


def report_preflight(errors, warnings):
    """Print the preflight report; return 1 when something is fatal, else 0."""
    for message in warnings:
        print(f"Warning: {message}", file=sys.stderr, flush=True)
    for message in errors:
        print(f"Error: {message}", file=sys.stderr, flush=True)
    return 1 if errors else 0


class UserError(OcError):
    """An error with an HTTP status, safe to show to the person using the UI.
    occommon raises the OcError base class directly; the HTTP layer maps both
    onto a response."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- helpers


def new_port(taken):
    for _ in range(500):
        port = random.randint(*PROJECT_PORT_RANGE)
        if port not in taken and occommon.port_free(port):
            return port
    raise UserError("could not find a free port")


def in_roots(path, roots):
    """True if the (resolved) path is a root or lies below one, with no hidden
    (dot-prefixed) folder between the root and the path. This keeps a broad
    root such as ~ from reaching ~/.ssh, ~/.config and the like, also through
    symlinks (the path is resolved before it is checked)."""
    for root in roots:
        if path == root:
            return True
        if root in path.parents:
            relative = path.relative_to(root)
            if not any(part.startswith(".") for part in relative.parts):
                return True
    return False


def editor_command(path):
    """A host command to open `path` in the user's editor, or None.

    Prefers $VISUAL/$EDITOR, so a terminal editor works when the dashboard was
    started from a terminal; otherwise falls back to the desktop handler
    `xdg-open`."""
    for name in ("VISUAL", "EDITOR"):
        value = os.environ.get(name)
        if value and value.strip():
            return shlex.split(value) + [str(path)]
    if shutil.which("xdg-open"):
        return ["xdg-open", str(path)]
    return None


def project_id(path):
    return hashlib.sha256(path.encode()).hexdigest()[:12]


# OpenCode keys a project by an id of its own. A git project keeps the same id
# wherever its folder moves (its id comes from the origin remote, a cached
# `.git/opencode`, or the root commit), so OpenCode repairs those by itself when
# it finds the old directory gone. A plain directory has no such identity: its
# id is sha1("directory:" + path), so moving it would orphan its project -- and
# its sessions -- under the old path, which is the name OpenCode then shows.

def _sha1_directory(path):
    """OpenCode's project id for a project whose id is derived from a directory."""
    return hashlib.sha1(("directory:" + str(path)).encode()).hexdigest()


def _sha1_path(path):
    """The key OpenCode uses for a project's snapshot store."""
    return hashlib.sha1(str(path).encode()).hexdigest()


def _table_columns(con, table):
    return {row[1] for row in con.execute(f"pragma table_info('{table}')")}


def _move_project_rows(con, old_id, new_id, old_dir, new_dir):
    """Re-point every row that refers to a project, and fix its directories.
    Foreign keys are checked off, so the rows may be updated in any order."""
    boundary = len(old_dir) + 1
    for table in ("session_v2", "permission", "worktree", "project_directory"):
        columns = _table_columns(con, table)
        if "project_id" in columns:
            con.execute(f"update {table} set project_id = ? where project_id = ?",
                        (new_id, old_id))
        if "directory" in columns:
            con.execute(
                f"update {table} set directory = ? || substr(directory, ?) "
                "where directory = ? or substr(directory, 1, ?) = ?",
                (new_dir, boundary, old_dir, boundary, old_dir + "/"))


def _rekey_project(con, old_id, new_id, old_dir, new_dir):
    """Rename a project row to a new id and directory (the project was moved)."""
    _move_project_rows(con, old_id, new_id, old_dir, new_dir)
    con.execute("update project set id = ?, worktree = ? where id = ?",
                (new_id, new_dir, old_id))


def _adopt_project(con, old_id, new_id, old_dir, new_dir):
    """Fold a project row into another and retire the emptied row: OpenCode's
    project list excludes archived projects, and the row stays recoverable."""
    _move_project_rows(con, old_id, new_id, old_dir, new_dir)
    if "time_archived" in _table_columns(con, "project"):
        con.execute("update project set time_archived = ? where id = ? "
                    "and time_archived is null", (int(time.time() * 1000), old_id))
    else:  # an older schema without archiving: drop the now-empty row
        con.execute("delete from project where id = ?", (old_id,))


def _move_tree(src, dst):
    """Rename a per-project directory, refusing to clobber an existing one."""
    if not src.is_dir() or src.is_symlink() or dst.exists():
        return False
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(src, dst)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            shutil.move(str(src), str(dst))  # a different filesystem
    except (OSError, shutil.Error):
        return False
    return True


def _prune_empty_dir(path):
    """Remove a directory the move emptied, leaving anything that still holds data."""
    try:
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


def _merge_tree(src, dst):
    """Move the entries of src into dst (creating it), then drop src if empty.
    Anything that already exists in dst is left in place."""
    if not src.is_dir() or src.is_symlink():
        return False
    try:
        dst.mkdir(parents=True, exist_ok=True)
        for item in list(src.iterdir()):
            target = dst / item.name
            if target.exists():
                continue
            try:
                os.rename(item, target)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                shutil.move(str(item), str(target))
    except (OSError, shutil.Error):
        pass
    _prune_empty_dir(src)
    return True


def _current_project_id(con, current_dir):
    """The id OpenCode resolves for the project at `current_dir`: a git identity
    if the path has one (OpenCode keys a git project by its remote, its cached
    id or its first commit, so a `git init` gives it a new id), else the
    directory identity. None when there is no row, or when several git
    identities share the path -- then OpenCode's own precedence decides, and we
    leave it alone."""
    columns = _table_columns(con, "project")
    if "id" not in columns or "worktree" not in columns:
        return None
    current_dir = str(current_dir)
    ids = [row[0] for row in con.execute(
        "select id from project where worktree = ?", (current_dir,))]
    if not ids:
        return None
    directory_id = _sha1_directory(current_dir)
    git_ids = [i for i in ids if i != directory_id]
    if len(git_ids) == 1:
        return git_ids[0]
    if not git_ids:
        return directory_id
    return None


def _other_locations(con, current_dir):
    """Directory-derived project rows for the project at `current_dir` that name
    a different path or id: an earlier name of this project, the original a copy
    was made from, or the directory identity a `git init` superseded. Under
    ocdash a database belongs to one project, so these rows are this project's
    own. Returns [(id, worktree), ...], oldest rows first. Git identities for
    *other* paths are left to OpenCode."""
    current_id = _current_project_id(con, current_dir)
    if current_id is None:
        return []
    columns = _table_columns(con, "project")
    archived = ", time_archived" if "time_archived" in columns else ", null"
    others = []
    for row in con.execute("select id, worktree" + archived + " from project"):
        wid, worktree, retired = row[0], row[1], row[2]
        if retired is not None or wid == current_id:
            continue
        if wid != _sha1_directory(worktree):
            continue  # a git identity: not a directory-derived row of this project
        others.append((wid, worktree))
    return others


def _fold_other_locations(con, target_id, target_dir):
    """Adopt and archive every other-location row into the project at target_dir.
    Returns [(old id, old dir, new id, new dir, sessions), ...] for the caller to
    move their shell/snapshot folders."""
    folded = []
    for old_id, old_dir in _other_locations(con, target_dir):
        sessions = con.execute("select count(*) from session_v2 where project_id = ?",
                               (old_id,)).fetchone()[0]
        _adopt_project(con, old_id, target_id, old_dir, target_dir)
        folded.append((old_id, old_dir, target_id, target_dir, sessions))
    return folded


def _open_ro(db):
    """A read-only connection to a project's OpenCode database, or None."""
    try:
        return sqlite3.connect(f"{Path(db).as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def orphaned_sessions(private, current_dir):
    """(count, [old paths]) of sessions OpenCode still files under an earlier
    location of this project, or (0, []) when there are none (or the database
    cannot be read)."""
    db = Path(private) / octranscript.DB_RELPATH
    if db.is_symlink() or not db.is_file():
        return 0, []
    con = _open_ro(db)
    if con is None:
        return 0, []
    try:
        total, olds = 0, []
        for old_id, old_dir in _other_locations(con, current_dir):
            count = con.execute("select count(*) from session_v2 where project_id = ?",
                                (old_id,)).fetchone()[0]
            if count:
                total += count
                olds.append(old_dir)
        return total, olds
    except sqlite3.Error:
        return 0, []
    finally:
        con.close()


def fold_orphaned_sessions(private, current_dir):
    """Fold sessions left under an earlier location into the current project.

    Adopts every other-location row (see _other_locations), archives it
    and moves its per-id folders. Returns a report, or None when there is nothing
    to do. The project must not be open when this runs."""
    db = Path(private) / octranscript.DB_RELPATH
    if db.is_symlink() or not db.is_file():
        return None
    current_dir = str(current_dir)
    data = Path(private) / "data" / "opencode"
    con = sqlite3.connect(db)
    try:
        con.execute("pragma foreign_keys = off")
        con.row_factory = sqlite3.Row
        current_id = _current_project_id(con, current_dir)
        if current_id is None:
            return None
        with con:
            folded = _fold_other_locations(con, current_id, current_dir)
    finally:
        con.close()
    if not folded:
        return None
    for old_id, old_dir, new_id, new_dir, _ in folded:
        _fold_dirs(data, new_id, new_dir, old_id, old_dir)
    return {"sessions": sum(f[4] for f in folded),
            "projects": [f[1] for f in folded],
            "archived": [f[0] for f in folded]}


def _fold_dirs(data, new_id, new_dir, old_id, old_dir):
    """Move a retired project's per-id shell/snapshot folders onto the current one."""
    _merge_tree(data / "shell" / old_id, data / "shell" / new_id)
    moved = _move_tree(data / "snapshot" / old_id / _sha1_path(old_dir),
                       data / "snapshot" / new_id / _sha1_path(new_dir))
    if moved:
        _prune_empty_dir(data / "snapshot" / old_id)


def repoint_moved_project(private, old_dir, new_dir):
    """Follow a moved folder inside the project's own OpenCode database.

    Re-keys the directory-derived projects under <private> from the old path to
    the new one (id, worktree, sessions, permissions, worktrees and directory
    rows), folds in any earlier location that no longer exists, and moves their
    per-id ``shell``/``snapshot`` folders, so the moved folder keeps its sessions
    and its name. Projects with a non-directory id (a git identity) are left to
    OpenCode, and a destination id that already exists is not touched.

    Best-effort and schema-tolerant; returns a report, or None if there is
    nothing to do. The caller keeps the move itself even if this raises."""
    db = Path(private) / octranscript.DB_RELPATH
    if db.is_symlink() or not db.is_file():
        return None
    old_dir, new_dir = str(old_dir), str(new_dir)
    data = Path(private) / "data" / "opencode"
    con = sqlite3.connect(db)
    try:
        con.execute("pragma foreign_keys = off")
        con.row_factory = sqlite3.Row
        if "worktree" not in _table_columns(con, "project"):
            return None
        rows = con.execute(
            "select id, worktree from project "
            "where worktree = ? or substr(worktree, 1, ?) = ?",
            (old_dir, len(old_dir) + 1, old_dir + "/")).fetchall()
        moves = []
        for row in rows:
            if row["id"] != _sha1_directory(row["worktree"]):
                continue  # a git identity: OpenCode repairs that itself
            new_worktree = new_dir + row["worktree"][len(old_dir):]
            moves.append((row["id"], _sha1_directory(new_worktree),
                          row["worktree"], new_worktree))
        if not moves:
            return None
        rekeyed, skipped, folded = [], [], []
        with con:  # one transaction: the whole database change, or none of it
            for old_id, new_id, old_wt, new_wt in moves:
                if con.execute("select 1 from project where id = ?",
                               (new_id,)).fetchone():
                    skipped.append(new_wt)
                    continue
                _rekey_project(con, old_id, new_id, old_wt, new_wt)
                rekeyed.append((old_id, new_id, old_wt, new_wt))
            # An earlier move (an older ocdash, or a manual one) may have left
            # sessions under a folder that is now gone; fold those in too.
            for old_id, new_id, old_wt, new_wt in rekeyed:
                if new_wt == new_dir:
                    folded += _fold_other_locations(con, new_id, new_wt)
    finally:
        con.close()
    for old_id, new_id, old_wt, new_wt in rekeyed:
        _fold_dirs(data, new_id, new_wt, old_id, old_wt)
    for old_id, old_wt, new_id, new_wt, _ in folded:
        _fold_dirs(data, new_id, new_wt, old_id, old_wt)
    return {"rekeyed": rekeyed, "skipped": skipped, "folded": folded}


# ----------------------------------------------------- configuration, store


def load_config(port_override=None):
    path = CONFIG_DIR / "config.json"
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        config = None
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Cannot read {path}: {exc}")
    if not isinstance(config, dict):
        default_root = Path.home() / "work"
        config = {
            "port": DEFAULT_DASHBOARD_PORT,
            "roots": [str(default_root if default_root.is_dir() else Path.home())],
        }
        occommon.write_private_file(path, json.dumps(config, indent=2) + "\n")
        print(f"Wrote default configuration: {path}", flush=True)
    port = port_override or config.get("port", DEFAULT_DASHBOARD_PORT)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise SystemExit(f"Invalid port in {path}")
    roots = []
    for raw in config.get("roots") or []:
        try:
            root = Path(raw).expanduser().resolve(strict=True)
        except (OSError, TypeError):
            continue  # reported by `ocdash.py --check`, not on every start
        if root.is_dir() and root not in roots:
            roots.append(root)
    if not roots:
        raise SystemExit(f"No usable \"roots\" in {path}")
    return {"port": port, "roots": roots}


def load_secret():
    path = CONFIG_DIR / "secret"
    try:
        value = path.read_text().strip()
    except OSError:
        value = ""
    if len(value) < 32:
        value = secrets.token_urlsafe(32)
        occommon.write_private_file(path, value + "\n")
    return value


class Store:
    """The project list: a JSON file holding id, path and port."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.projects = []
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = []
        except (OSError, ValueError) as exc:
            raise SystemExit(f"Cannot read {path}: {exc}")
        dirty = False
        for item in data if isinstance(data, list) else []:
            try:
                self.projects.append({
                    "id": str(item["id"]),
                    "path": str(item["path"]),
                    "port": int(item["port"]),
                })
            except (KeyError, TypeError, ValueError):
                dirty = True
                continue
            if "password" in item:  # written by an earlier version
                dirty = True
        if dirty:
            self._save()

    def _save(self):
        occommon.write_private_file(self.path, json.dumps(self.projects, indent=2) + "\n")

    def add(self, project):
        with self.lock:
            self.projects.append(project)
            self._save()

    def rename(self, pid, new_id, new_path):
        with self.lock:
            for project in self.projects:
                if project["id"] == pid:
                    project["id"] = new_id
                    project["path"] = new_path
                    break
            self._save()

    def remove(self, pid):
        with self.lock:
            self.projects = [p for p in self.projects if p["id"] != pid]
            self._save()


# ------------------------------------------------------------ servers


class Run:
    def __init__(self, proc, password):
        self.proc = proc
        self.password = password  # fresh for every start, memory only
        self.state = "starting"  # starting, running, stopped, failed
        self.error = None
        self.warning = None  # a non-blocking note about the running server
        self.settings_digest = None  # digest of the policy the sandbox read
        self.stopping = False
        self.project_lock = None  # occommon.ProjectLock, held while running


def terminate(proc):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


class Manager:
    def __init__(self):
        self.lock = threading.RLock()
        self.runs = {}

    def info(self, project):
        path = Path(project["path"])
        with self.lock:
            run = self.runs.get(project["id"])
            state = run.state if run else "stopped"
            error = run.error if run else None
            warning = run.warning if run else None
            active = bool(run and run.state in ("starting", "running"))
        # If we are not the one running it, report a lock held by another tool
        # (a terminal session, or ocdash.py / ocweb.py in another process).
        in_use = None if active else occommon.lock_status(path / PRIVATE_NAME)
        # A running server keeps the policy it started with; if the composed
        # policy has changed since (an edit to policy.jsonc or the shared file),
        # the change is not applied yet.
        changed = bool(active and run.settings_digest is not None
                       and occommon.policy_digest(path) != run.settings_digest)
        return {
            "id": project["id"],
            "name": path.name or str(path),
            "path": project["path"],
            "parent": str(path.parent),
            "port": project["port"],
            "exists": path.is_dir(),
            "state": state,
            "error": error,
            "warning": warning,
            "changed": changed,
            "in_use": in_use,
        }

    def start(self, project):
        with self.lock:
            run = self.runs.get(project["id"])
            if run and run.state in ("starting", "running"):
                return
            path = Path(project["path"])
            if not path.is_dir():
                raise UserError(f"project directory no longer exists: {path}")
            for binary in occommon.SANDBOX_BINARIES:
                if not shutil.which(binary):
                    raise UserError(f"{binary} not found in PATH")
            private = occommon.ensure_private(path)
            # One project, one OpenCode instance: this also catches the TUI
            # (octui.py), which has no port. Held until the run ends.
            try:
                project_lock = occommon.acquire_lock(private, "server")
            except OcError as exc:
                raise UserError(str(exc))
            port = project["port"]
            if occommon.listening(port):
                project_lock.release()
                raise UserError(
                    f"port {port} is already in use (a leftover server of this project?)")
            password = secrets.token_hex(24)
            # The Fence policy is generated host-side and passed with
            # --settings, so the agent can never rewrite the policy that
            # confines it. If it cannot be written, the start fails; OpenCode
            # is never started without Fence.
            #
            # With `fence -p`, Fence mounts the host's real /tmp into the
            # sandbox, exposing its files and unix sockets (X11, other
            # sandboxes' sockets, ...). The outer bwrap gives Fence an empty,
            # private /tmp instead, whatever Fence does with it. Do not add
            # --die-with-parent here: servers are started from short-lived
            # request threads, and the signal is tied to the forking thread.
            # pass_fds keeps the lock fd open in the sandbox, which holds the
            # lock (via `bwrap --sync-fd`) for the server's lifetime.
            try:
                settings, snapshot, resolved, warning = occommon.prepare_project(path)
            except OcError as exc:
                project_lock.release()
                raise UserError(str(exc))
            # A project the agent cannot write cannot run: OpenCode keeps its
            # database under the project. Refuse here too (the dashboard checks
            # this before opening a tab), so a start never hangs to its timeout.
            problems = occommon.readiness_problems(path, resolved)
            if problems:
                project_lock.release()
                raise UserError("; ".join(problems))
            env = occommon.sandbox_env(private, password)
            cmd = occommon.server_command(port, settings, project_lock.sandbox_fd(),
                                          expose=[snapshot])
            LOG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                with open(LOG_DIR / f"{project['id']}.log", "wb") as log:
                    proc = subprocess.Popen(
                        cmd, cwd=path, env=env, stdin=subprocess.DEVNULL,
                        stdout=log, stderr=subprocess.STDOUT,
                        start_new_session=True, pass_fds=(project_lock.fd,))
            except OSError as exc:
                project_lock.release()
                raise UserError(f"could not start Fence: {exc}")
            run = Run(proc, password)
            run.settings_digest = occommon.policy_digest(path)
            run.warning = warning
            run.project_lock = project_lock
            self.runs[project["id"]] = run
        threading.Thread(target=self._watch, args=(project, run), daemon=True).start()

    def _watch(self, project, run):
        port, password = project["port"], run.password
        deadline = time.monotonic() + STARTUP_TIMEOUT
        ready = False
        while time.monotonic() < deadline and run.proc.poll() is None:
            if run.stopping:
                break
            if occommon.listening(port) and occommon.answering(port, password):
                ready = True
                break
            time.sleep(0.2)
        if ready:
            occommon.register_project(port, password)
            with self.lock:
                if run.state == "starting":
                    run.state = "running"
        elif run.proc.poll() is None and not run.stopping:
            run.error = f"server did not become ready within {STARTUP_TIMEOUT} seconds"
            terminate(run.proc)
        code = run.proc.wait()
        with self.lock:
            if run.stopping:
                run.state = "stopped"
            else:
                run.state = "failed"
                # A server that dies at once says why in its log; the reason a
                # new user hits is a wrong `opencode` (the desktop app), which is
                # worth naming rather than reporting only the exit code.
                run.error = run.error or start_failure_error(
                    code, log_text(project["id"]))
        if run.project_lock is not None:
            run.project_lock.release()

    def access(self, project):
        """Login link and credentials of a running server (current run only)."""
        with self.lock:
            run = self.runs.get(project["id"])
            if not run or run.state != "running":
                raise UserError("the server is not running")
            return {
                "url": occommon.login_url(project["port"], run.password),
                "port": project["port"],
                "username": USERNAME,
                "password": run.password,
            }

    def stop(self, project):
        with self.lock:
            run = self.runs.get(project["id"])
            if not run or run.state not in ("starting", "running"):
                return
            run.stopping = True
        terminate(run.proc)
        with self.lock:
            run.state = "stopped"
        if run.project_lock is not None:
            run.project_lock.release()

    def forget(self, pid):
        """Drop the bookkeeping for a project id that no longer exists (after a
        move, whose id is derived from the project's path)."""
        with self.lock:
            self.runs.pop(pid, None)

    def stop_all(self):
        with self.lock:
            runs = [r for r in self.runs.values() if r.state in ("starting", "running")]
            for run in runs:
                run.stopping = True
        for run in runs:
            if run.proc.poll() is None:
                try:
                    os.killpg(run.proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for run in runs:
            terminate(run.proc)
            if run.project_lock is not None:
                run.project_lock.release()


# ------------------------------------------------------------ application


class App:
    def __init__(self, config, secret):
        self.port = config["port"]
        self.roots = config["roots"]
        self.secret = secret
        self.allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.store = Store(CONFIG_DIR / "projects.json")
        self.manager = Manager()
        self.transcripts = {}          # one-time-ish download links, keyed by token
        self.transcript_lock = threading.Lock()

    def find(self, pid):
        with self.store.lock:
            for project in self.store.projects:
                if project["id"] == pid:
                    return dict(project)
        raise UserError("unknown project", 404)

    def state(self):
        with self.store.lock:
            projects = [dict(p) for p in self.store.projects]
        infos = []
        for project in projects:
            info = self.manager.info(project)
            path = Path(project["path"])
            info["policy"] = occommon.policy_status(path)
            info["opencode"] = occommon.opencode_status(path)
            info["share_domains"] = bool(
                occommon.read_project_metadata(path).get("share_domains"))
            count, olds = orphaned_sessions(path / PRIVATE_NAME, path)
            info["orphans"] = {"count": count, "paths": olds}
            infos.append(info)
        return {
            "projects": infos,
            "roots": [str(r) for r in self.roots],
        }

    def _directory(self, raw):
        """Resolve a directory inside the roots, or raise a UserError."""
        if not isinstance(raw, str) or not raw:
            raise UserError("a folder path is required")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise UserError("the path must be absolute")
        try:
            path = path.resolve(strict=True)
        except OSError as exc:
            raise UserError(f"cannot use that folder: {exc.strerror or exc}")
        if not path.is_dir():
            raise UserError(f"not a directory: {path}")
        if not in_roots(path, self.roots):
            raise UserError(
                "that folder is outside the allowed roots (or inside a hidden folder)")
        return path

    def browse(self, raw):
        if not raw:
            if len(self.roots) > 1:
                entries = [{"name": str(r), "path": str(r)} for r in self.roots]
                return {"path": None, "parent": None, "entries": entries}
            raw = str(self.roots[0])
        path = self._directory(raw)
        entries = []
        try:
            with os.scandir(path) as scan:
                for entry in scan:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if not entry.is_dir():
                            continue
                        target = Path(entry.path).resolve(strict=True)
                    except OSError:
                        continue
                    if in_roots(target, self.roots):
                        entries.append({"name": entry.name, "path": str(target)})
        except OSError as exc:
            raise UserError(f"cannot read folder: {exc.strerror or exc}")
        entries.sort(key=lambda e: e["name"].lower())
        if path in self.roots:
            parent = "" if len(self.roots) > 1 else None
        else:
            parent = str(path.parent)
        return {"path": str(path), "parent": parent, "entries": entries}

    def make_folder(self, parent, name):
        directory = self._directory(parent)
        if (not isinstance(name, str) or not name or name.startswith(".")
                or "/" in name or "\0" in name or len(name) > 200):
            raise UserError("invalid folder name")
        target = directory / name
        try:
            target.mkdir()
        except FileExistsError:
            raise UserError("that folder already exists")
        except OSError as exc:
            raise UserError(f"cannot create folder: {exc.strerror or exc}")
        return {"path": str(target)}

    def add_project(self, raw):
        path = self._directory(raw)
        if path == Path.home().resolve():
            raise UserError("refusing to use your home directory as a project")
        if path == Path(path.anchor):
            raise UserError("refusing to use the filesystem root as a project")
        with self.store.lock:
            if any(p["path"] == str(path) for p in self.store.projects):
                raise UserError("that project is already in the list")
            taken = {p["port"] for p in self.store.projects} | {self.port}
            private = occommon.ensure_private(path)
            # Keep the port an earlier ocweb.py run saved, so the browser
            # origin (and the browser's list of used projects) stays the same --
            # unless this is a copy, which must not share the original's origin.
            port = None if occommon.copied_from(path) else occommon.stored_port(private)
            if port is None or port in taken or not occommon.port_free(port):
                port = new_port(taken)
            if occommon.stored_port(private) != port and not (private / PORT_FILE).is_symlink():
                (private / PORT_FILE).write_text(f"{port}\n")
            project = {
                "id": project_id(str(path)),
                "path": str(path),
                "port": port,
            }
            self.store.add(project)
        return self.manager.info(project)

    def remove_project(self, pid, delete_data):
        project = self.find(pid)
        self.manager.stop(project)
        if delete_data:
            private = Path(project["path"]) / PRIVATE_NAME
            if private.is_symlink():
                raise UserError("refusing to delete: private storage is a symlink")
            project_id = occommon.read_project_id(private)
            if private.is_dir():
                shutil.rmtree(private)
            if project_id:
                host = occommon.host_dir(project_id)
                if host.is_dir() and not host.is_symlink():
                    shutil.rmtree(host)
        self.store.remove(pid)
        return {}

    def _move_target(self, raw, source):
        """Resolve and check a move destination. Unlike _directory, the target
        must not exist yet: only its parent has to be a real folder inside the
        roots, so a plain rename (same parent, a new name) is covered too."""
        if not isinstance(raw, str) or not raw:
            raise UserError("a destination path is required")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise UserError("the path must be absolute")
        name = path.name
        if name in ("", ".", "..") or "/" in name or "\0" in name or len(name) > 200:
            raise UserError("invalid folder name")
        try:
            parent = path.parent.resolve(strict=True)
        except OSError as exc:
            raise UserError(f"cannot use that folder: {exc.strerror or exc}")
        if not parent.is_dir():
            raise UserError(f"not a directory: {parent}")
        target = parent / name
        if target == source:
            return target
        if not in_roots(target, self.roots):
            raise UserError(
                "that folder is outside the allowed roots (or inside a hidden folder)")
        if target.exists() or target.is_symlink():
            raise UserError("that folder already exists")
        if source in target.parents:
            raise UserError("cannot move a project into its own folder")
        return target

    def move_project(self, pid, raw):
        """Rename or move a project's folder and follow it in the list.

        The project's data lives inside its folder (``.opencode-local``), so its
        sessions, settings and saved port move with it; only the stored path and
        the id derived from it change. Its OpenCode database is repointed too, so
        a plain (non-git) project keeps its name and sessions (see
        ``repoint_moved_project``). The project must not be open: the same
        lock that keeps one project to one instance also refuses the move, so a
        running server (this dashboard's own, a terminal session, or another
        launcher) is never yanked out from under itself. The dashboard disables
        its Move button for an open project, so this guard is the backstop."""
        project = self.find(pid)
        source = Path(project["path"])
        if not source.is_dir():
            raise UserError("the project directory no longer exists")
        target = self._move_target(raw, source)
        if target == source:
            return self.manager.info(project)
        holder = occommon.lock_status(source / PRIVATE_NAME)
        if holder is not None:
            who = occommon.LOCK_MODE_LABELS.get(holder.get("mode"),
                                                "another OpenCode instance")
            raise UserError(f"this project is open in {who}; stop it before moving it")
        try:
            os.rename(source, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise UserError(f"could not move the project: {exc.strerror or exc}")
            try:  # a different filesystem: copy, then remove the original
                shutil.move(str(source), str(target))
            except (OSError, shutil.Error) as copy_exc:
                raise UserError(f"could not move the project: {copy_exc}")
        self.manager.forget(pid)
        new_id = project_id(str(target))
        self.store.rename(pid, new_id, str(target))
        self._move_log(pid, new_id)
        # The project id travels with the folder; keep the host metadata's path
        # in step, so the next open sees a move rather than a copy.
        moved_id = occommon.read_project_id(target / PRIVATE_NAME)
        if moved_id:
            occommon.update_metadata(occommon.host_dir(moved_id), path=str(target))
        # OpenCode's own database travels with the folder too but still names the
        # old path, which is the project name it shows; follow the move there as
        # well (best-effort: see repoint_moved_project).
        try:
            repoint_moved_project(target / PRIVATE_NAME, source, target)
        except Exception as exc:  # noqa: BLE001 - the folder move already stands
            print(f"Warning: could not repoint the moved project's OpenCode data "
                  f"({exc}); open it once and it may fix itself", file=sys.stderr)
        return self.manager.info(self.find(new_id))

    def repair_project(self, pid):
        """Fold a project's sessions that OpenCode still files under an earlier
        location into its current one (see fold_orphaned_sessions). The project
        must not be open, so its database is quiescent."""
        project = self.find(pid)
        path = Path(project["path"])
        if not path.is_dir():
            raise UserError("the project directory no longer exists")
        holder = occommon.lock_status(path / PRIVATE_NAME)
        if holder is not None:
            who = occommon.LOCK_MODE_LABELS.get(holder.get("mode"),
                                               "another OpenCode instance")
            raise UserError(f"this project is open in {who}; stop it before repairing it")
        try:
            report = fold_orphaned_sessions(path / PRIVATE_NAME, path)
        except Exception as exc:  # noqa: BLE001 - report a readable error, never crash
            raise UserError(f"could not repair the project's OpenCode data: {exc}")
        if report is None:
            raise UserError("there is nothing to repair")
        return report

    @staticmethod
    def _move_log(old_id, new_id):
        """Carry a project's server log over to its new id, if there is one."""
        old = LOG_DIR / f"{old_id}.log"
        if old.is_symlink() or not old.exists():
            return
        try:
            old.replace(LOG_DIR / f"{new_id}.log")
        except OSError:
            pass

    def log_tail(self, pid):
        self.find(pid)
        return {"log": log_text(pid)}

    def policy(self, pid):
        project = self.find(pid)
        path = Path(project["path"])
        entries = occommon.read_personal_policy(path)
        metadata = occommon.read_project_metadata(path)
        host_policy = occommon.policy_path(path)
        text = None
        if host_policy is not None and host_policy.is_file() and not host_policy.is_symlink():
            try:
                text = host_policy.read_text()
            except OSError:
                text = None
        if text is None:
            text = occommon.POLICY_TEMPLATE
        shared_path = occommon.shared_domains_path(path)
        shared_text = None
        if shared_path.is_file() and not shared_path.is_symlink():
            try:
                shared_text = shared_path.read_text()
            except OSError:
                shared_text = None
        if shared_text is None:
            shared_text = occommon.SHARED_TEMPLATE
        migrated = metadata.get("migrated_from")
        if migrated and not (path / migrated).exists():
            migrated = None  # the imported file is gone; drop the note
        return {
            "status": occommon.policy_status(path),
            "opencode": occommon.opencode_status(path),
            "allow_read": entries["allowRead"],
            "allow_write": entries["allowWrite"],
            "allow_domains": entries["allowedDomains"],
            "allow_commands": entries["allowCommands"],
            "deny_commands": entries["denyCommands"],
            "share_domains": bool(metadata.get("share_domains")),
            "shared_present": occommon.shared_domains_present(path),
            "migrated_from": migrated,
            "policy_path": str(host_policy) if host_policy else None,
            "policy_text": text,
            "shared_path": str(shared_path),
            "shared_text": shared_text,
        }

    def set_policy(self, pid, body):
        project = self.find(pid)
        path = Path(project["path"])
        if "policy_text" in body:
            occommon.set_policy_text(path, body.get("policy_text"))
        if "shared_text" in body:
            occommon.set_shared_text(path, body.get("shared_text"))
        if any(key in body for key in ("allow_read", "allow_write", "allow_domains",
                                       "allow_commands", "deny_commands")):
            occommon.set_personal_policy(path, body.get("allow_read"),
                                         body.get("allow_write"),
                                         body.get("allow_domains"),
                                         body.get("allow_commands"),
                                         body.get("deny_commands"))
        if "share_domains" in body:
            occommon.set_share_domains(path, bool(body.get("share_domains")))
        occommon.write_project_files(path)
        return self.policy(pid)

    def resolved_policy(self, pid):
        """Write the project's generated policy and return the resolved result
        from `fence config show --settings`. Runs on the host, so it sees the
        real config."""
        project = self.find(pid)
        path = Path(project["path"])
        if not shutil.which("fence"):
            raise UserError("fence not found in PATH")
        try:
            settings = occommon.write_project_files(path)
        except OcError as exc:
            raise UserError(str(exc))
        data = occommon.resolved_policy(settings)
        result = {"filesystem": {}, "network": {}, "commands": {}}
        if data is None:
            result["error"] = \
                "could not read the resolved policy ('fence config show --settings')"
        else:
            result["filesystem"] = data.get("filesystem", {})
            result["network"] = data.get("network", {})
            result["commands"] = data.get("command", {})
        result["opencode"] = self._opencode_document(project)
        return result

    def open_check(self, pid):
        """What stops this project's server from starting, without starting it.

        Run before the browser opens the project's tab, so a project that would
        fail (or hang to the start timeout) is reported in the dashboard instead
        of a new tab. Returns {"ok": bool, "problems": [lines]}."""
        project = self.find(pid)
        path = Path(project["path"])
        problems = [f"{binary} not found in PATH"
                    for binary in occommon.SANDBOX_BINARIES
                    if not shutil.which(binary)]
        # The binary is there, but it may be the wrong one: the desktop app also
        # answers to `opencode` and cannot serve without a display, so the open
        # would fail at once. Say it in the row, in the words the failed start
        # would have used, instead of opening a tab that shows the error.
        if desktop_opencode_on_path():
            problems.append(desktop_opencode_error())
        if not path.is_dir():
            problems.append(f"the project directory no longer exists: {path}")
        if not problems:
            try:
                settings = occommon.write_project_files(path)
                resolved = occommon.resolved_policy(settings)
            except OcError as exc:
                problems.append(str(exc))
            else:
                problems += occommon.readiness_problems(path, resolved)
        return {"ok": not problems, "problems": problems}

    def edit_policy(self, pid, target="policy"):
        """Open a project policy file in the user's editor, on the host. The
        file is created first if it does not exist yet. `target` is "policy"
        (the host-side personal policy) or "shared" (the committed shared
        domains file)."""
        project = self.find(pid)
        path = Path(project["path"])
        if target == "shared":
            policy = occommon.ensure_shared_domains(path)
        elif target in (None, "", "policy"):
            occommon.write_project_files(path)
            policy = occommon.policy_path(path)
        else:
            raise UserError("unknown policy target")
        if policy is None:
            raise UserError("could not resolve the policy file")
        command = editor_command(policy)
        if command is None:
            raise UserError(f"no editor found; set $EDITOR or open {policy} yourself")
        try:
            proc = subprocess.Popen(command, start_new_session=True)
        except OSError as exc:
            raise UserError(f"could not open the editor: {exc.strerror or exc}")
        still_open = False
        try:
            proc.wait(timeout=EDITOR_TIMEOUT)
        except subprocess.TimeoutExpired:
            still_open = True
        text = None
        try:
            text = policy.read_text()
        except OSError:
            pass
        return {"path": str(policy), "command": " ".join(command),
                "policy_text": text, "still_open": still_open}

    def transcript_sessions(self, pid):
        """List the sessions in a project's own OpenCode database."""
        project = self.find(pid)
        try:
            sessions = octranscript.list_sessions_for(Path(project["path"]))
        except OcError as exc:
            raise UserError(str(exc))
        return {"sessions": [
            {"id": s["id"], "title": s["title"],
             "updated": octranscript.stamp(s["time_updated"])}
            for s in sessions]}

    def transcript_handoff(self, pid, session_id, fmt, tools=False):
        """Render a session and return a one-time URL that serves it.

        `fmt` is "html" (a printable page) or "pdf"; `tools` includes tool
        calls and their output, which are hidden by default as in the browser.
        The dashboard is reached from a browser, so the result is handed off
        through an unguessable, short-lived link rather than a Bearer-token
        fetch."""
        project = self.find(pid)
        if not isinstance(session_id, str) or not session_id:
            raise UserError("a session id is required")
        if fmt not in ("html", "pdf"):
            raise UserError("unknown format")
        try:
            session, messages = octranscript.read_session(Path(project["path"]),
                                                          session_id)
        except OcError as exc:
            raise UserError(str(exc))
        turns = octranscript.build_turns(messages, include_reasoning=False,
                                         include_tools=bool(tools),
                                         tool_output=2000)
        html_text = octranscript.to_html(session, turns)
        title = session.get("title") or session_id
        if fmt == "pdf":
            body = self._transcript_pdf(html_text)
            filename = _ascii_name(octranscript.safe_name(title, session_id)) + ".pdf"
            return {"url": self._store_transcript(body, "application/pdf",
                                                  filename)}
        return {"url": self._store_transcript(
            html_text.encode(), "text/html; charset=utf-8", None)}

    @staticmethod
    def _transcript_pdf(html_text):
        with tempfile.TemporaryDirectory(prefix="ocdash-transcript-") as tmp:
            html_path = Path(tmp) / "transcript.html"
            pdf_path = Path(tmp) / "transcript.pdf"
            html_path.write_text(html_text, encoding="utf-8")
            converter, errors = octranscript.html_to_pdf(html_path, pdf_path)
            if not converter:
                raise UserError("could not build a PDF: "
                                + ("; ".join(errors) or "no converter available"))
            return pdf_path.read_bytes()

    def _store_transcript(self, body, content_type, filename):
        key = secrets.token_urlsafe(16)
        expiry = time.monotonic() + TRANSCRIPT_TTL
        with self.transcript_lock:
            now = time.monotonic()
            self.transcripts = {k: v for k, v in self.transcripts.items()
                                if v[3] > now}
            self.transcripts[key] = (body, content_type, filename, expiry)
        return f"/transcript/{key}"

    def get_transcript(self, key):
        with self.transcript_lock:
            item = self.transcripts.get(key)
            if item is None or item[3] <= time.monotonic():
                self.transcripts.pop(key, None)
                return None
            return item[:3]

    @staticmethod
    def _opencode_document(project):
        """The project's OpenCode policy file, for the Show resolved rules view.
        Reads the
        file directly: it is plain JSON, and a missing or hand-edited file is
        reported rather than treated as an error."""
        path = Path(project["path"]) / occommon.OPENCODE_FILE
        if not path.exists() or path.is_symlink():
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return None


# ------------------------------------------------------------ HTTP layer

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
HTML_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


# The project routes, in one place: each name maps to its required HTTP method
# (None = either) and its handler. The URL pattern below is built from these
# names, so a route cannot be added to the regex and forgotten in the dispatch,
# or added to the dispatch and left unroutable (the bug this replaces).
def _route_policy(app, pid, method, body):
    return app.policy(pid) if method == "GET" else app.set_policy(pid, body)


def _route_start(app, pid, method, body):
    project = app.find(pid)
    app.manager.start(project)
    return app.manager.info(project)


def _route_stop(app, pid, method, body):
    project = app.find(pid)
    app.manager.stop(project)
    return app.manager.info(project)


PROJECT_ROUTES = {
    "policy/resolved": ("GET", lambda app, pid, method, body: app.resolved_policy(pid)),
    "policy/edit": ("POST", lambda app, pid, method, body: app.edit_policy(pid, body.get("target"))),
    "policy": (None, _route_policy),
    "login": ("GET", lambda app, pid, method, body: app.manager.access(app.find(pid))),
    "log": ("GET", lambda app, pid, method, body: app.log_tail(pid)),
    "sessions": ("GET", lambda app, pid, method, body: app.transcript_sessions(pid)),
    "transcript": ("POST", lambda app, pid, method, body: app.transcript_handoff(
        pid, body.get("session"), body.get("format"), body.get("tools"))),
    "check": ("POST", lambda app, pid, method, body: app.open_check(pid)),
    "start": ("POST", _route_start),
    "stop": ("POST", _route_stop),
    "remove": ("POST", lambda app, pid, method, body: app.remove_project(
        pid, bool(body.get("delete_data")))),
    "move": ("POST", lambda app, pid, method, body: app.move_project(pid, body.get("path"))),
    "repair": ("POST", lambda app, pid, method, body: app.repair_project(pid)),
}

PROJECT_ACTION = re.compile(
    r"/api/projects/([0-9a-f]{12})/("
    + "|".join(re.escape(name)
               for name in sorted(PROJECT_ROUTES, key=len, reverse=True)) + r")")

TRANSCRIPT_CSP = "default-src 'none'; style-src 'unsafe-inline'"
TRANSCRIPT_LINK = re.compile(r"/transcript/([A-Za-z0-9_-]{16,64})")


class Handler(BaseHTTPRequestHandler):
    server_version = "ocdash"

    def log_message(self, format, *args):
        pass

    def _send(self, status, body, content_type, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in {**SECURITY_HEADERS, **(extra or {})}.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, payload):
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _html(self, text):
        self._send(200, text.encode(), "text/html; charset=utf-8",
                   {"Content-Security-Policy": HTML_CSP})

    def _serve_transcript(self, app, key):
        item = app.get_transcript(key)
        if item is None:
            raise UserError("this transcript link has expired", 404)
        body, content_type, filename = item
        extra = {}
        if content_type.startswith("text/html"):
            extra["Content-Security-Policy"] = TRANSCRIPT_CSP
        if filename:
            extra["Content-Disposition"] = f'attachment; filename="{filename}"'
        self._send(200, body, content_type, extra)

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.app.secret
        return hmac.compare_digest(header.encode(), expected.encode())

    def _read_json(self):
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise UserError("expected a JSON request", 415)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise UserError("bad Content-Length")
        if not 0 <= length <= MAX_BODY:
            raise UserError("request too large", 413)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw)
        except ValueError:
            raise UserError("invalid JSON")
        if not isinstance(data, dict):
            raise UserError("expected a JSON object")
        return data

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        app = self.server.app
        try:
            if self.headers.get("Host") not in app.allowed_hosts:
                raise UserError("unexpected Host header", 403)
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if method == "GET":
                if path == "/":
                    return self._html(INDEX_HTML)
                if re.fullmatch(r"/open/[0-9a-f]{12}", path):
                    return self._html(OPEN_HTML)
                link = TRANSCRIPT_LINK.fullmatch(path)
                if link:
                    return self._serve_transcript(app, link.group(1))
                if path == "/api/ping":
                    return self._json(200, {"app": "ocweb-dashboard"})
            if not path.startswith("/api/"):
                raise UserError("not found", 404)
            if not self._authorized():
                raise UserError("unauthorized", 401)
            body = self._read_json() if method == "POST" else {}
            query = urllib.parse.parse_qs(parsed.query)
            self._json(200, self._route(app, method, path, query, body))
        except OcError as exc:
            # UserError carries an HTTP status; occommon's OcError/PolicyError
            # (raised by shared helpers) map to 400.
            self._json(getattr(exc, "status", 400), {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - report, never crash the thread
            print(f"Internal error: {exc!r}", file=sys.stderr)
            try:
                self._json(500, {"error": "internal error"})
            except OSError:
                pass

    def _route(self, app, method, path, query, body):
        if method == "GET":
            if path == "/api/state":
                return app.state()
            if path == "/api/browse":
                return app.browse(query.get("path", [""])[0])
        else:
            if path == "/api/projects":
                return app.add_project(body.get("path"))
            if path == "/api/mkdir":
                return app.make_folder(body.get("parent"), body.get("name"))
        match = PROJECT_ACTION.fullmatch(path)
        if match:
            pid, action = match.groups()
            required, handler = PROJECT_ROUTES[action]
            if required is not None and method != required:
                raise UserError("not found", 404)
            return handler(app, pid, method, body)
        raise UserError("not found", 404)


# ------------------------------------------------------------ web pages

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenCode projects</title>
<style>
:root{color-scheme:light dark;--bg:#fafafa;--fg:#1c1c1e;--muted:#6b6b70;--line:#d8d8dc;--card:#fff;--accent:#2457d6;--ok:#1b7f3b;--bad:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#161618;--fg:#ececef;--muted:#9a9aa2;--line:#34343a;--card:#1f1f23;--accent:#7aa2ff;--ok:#5ac27a;--bad:#ff8a80}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}
main{max-width:46rem;margin:0 auto;padding:1.5rem 1rem 4rem}
h1{font-size:1.3rem;margin:0 0 1rem}
ul{list-style:none;margin:0;padding:0;display:grid;gap:.6rem}
li{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.7rem .9rem;display:flex;flex-wrap:wrap;gap:.5rem .9rem;align-items:center}
.info{flex:1 1 14rem;min-width:0}
.name{font-weight:600}
.path{color:var(--muted);font-size:.85rem;overflow-wrap:anywhere}
.state{font-size:.85rem;margin-top:.15rem}
.state.running{color:var(--ok)}.state.failed,.state.missing{color:var(--bad)}.state.starting,.state.stopped{color:var(--muted)}
.actions{display:flex;gap:.4rem;flex-wrap:wrap;align-items:center}
.more{position:relative}
.more>summary{list-style:none;cursor:pointer;border:1px solid var(--line);border-radius:6px;padding:.3rem .7rem;background:var(--card);color:var(--fg);user-select:none}
.more>summary::-webkit-details-marker{display:none}
.more[open]>summary{border-color:var(--accent)}
.more .menu{position:absolute;right:0;top:calc(100% + .25rem);z-index:5;display:grid;gap:.15rem;min-width:9rem;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.25rem}
.more .menu button{border:none;background:none;text-align:left;padding:.35rem .55rem;border-radius:6px}
.more .menu button:hover:not(:disabled){background:var(--bg)}
.orphan{color:var(--bad)}
.open-note{color:var(--bad);margin-top:.25rem}
button,a.btn{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:6px;padding:.3rem .7rem;cursor:pointer;text-decoration:none;display:inline-block}
button:hover,a.btn:hover{border-color:var(--accent)}
button:disabled{opacity:.5;cursor:default}
.primary{background:var(--accent);border-color:var(--accent);color:#fff}
#add{margin-top:1rem}
.banner{border:1px solid var(--bad);color:var(--bad);border-radius:8px;padding:.6rem .9rem;margin-bottom:1rem}
.empty{color:var(--muted)}
dialog{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:10px;width:min(32rem,92vw);padding:1rem}
dialog::backdrop{background:rgba(0,0,0,.4)}
.crumb{font-weight:600;overflow-wrap:anywhere;margin-bottom:.5rem}
.folders{display:grid;gap:.25rem;max-height:40vh;overflow:auto;margin:.5rem 0}
.folders button{text-align:left}
.row{display:flex;gap:.4rem;margin:.5rem 0;flex-wrap:wrap}
.row input[type=text]{flex:1 1 10rem;font:inherit;padding:.3rem .5rem;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg)}
.foot{display:flex;gap:.5rem;justify-content:flex-end;margin-top:.8rem}
.lbl{width:5.5rem;color:var(--muted);align-self:center}
.err{color:var(--bad);min-height:1.2em;font-size:.9rem}
.toggle{display:flex;align-items:center;gap:.4rem;color:var(--muted);font-size:.9rem;margin:.3rem 0}
pre{max-height:50vh;overflow:auto;background:var(--bg);border:1px solid var(--line);padding:.6rem;border-radius:6px;white-space:pre-wrap;overflow-wrap:anywhere;font-size:.8rem}
.pol-group{margin:.8rem 0}
.pol-head{font-weight:600;margin-bottom:.3rem}
.pol-list{display:grid;gap:.25rem}
.pol-item{display:flex;justify-content:space-between;align-items:center;gap:.5rem;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:.25rem .5rem}
.pol-item span{overflow-wrap:anywhere;font-size:.9rem;min-width:0}
.pol-warn{border:1px solid var(--bad);color:var(--bad);border-radius:8px;padding:.5rem .7rem;margin:.5rem 0;font-size:.9rem}
textarea{width:100%;min-height:11rem;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:.5rem;white-space:pre;overflow:auto;resize:vertical}
details{margin:.6rem 0}
summary{cursor:pointer;color:var(--accent);font-weight:600}
.help{margin:.4rem 0 .2rem 1.1rem;padding:0;color:var(--muted);font-size:.9rem}
.help li{margin:.25rem 0}
.row-buttons{display:flex;gap:.5rem;justify-content:flex-end;margin:.3rem 0}
</style>
</head>
<body>
<main>
<h1>OpenCode projects</h1>
<div id="banner" class="banner" hidden></div>
<ul id="list"></ul>
<p id="empty" class="empty" hidden>No projects yet.</p>
<button id="add" class="primary">Add project…</button>

<dialog id="picker">
  <div class="crumb" id="pk-path"></div>
  <div class="folders" id="pk-list"></div>
  <div class="row">
    <input type="text" id="pk-new" placeholder="New folder name" maxlength="200">
    <button id="pk-mk">Create folder</button>
  </div>
  <div class="err" id="pk-err"></div>
  <div class="foot">
    <button id="pk-cancel">Cancel</button>
    <button id="pk-use" class="primary">Add this folder</button>
  </div>
</dialog>

<dialog id="removal">
  <p id="rm-text"></p>
  <label><input type="checkbox" id="rm-data"> Also delete OpenCode's data for this project (<code>.opencode-local</code>: sessions, settings)</label>
  <div class="foot">
    <button id="rm-cancel">Cancel</button>
    <button id="rm-ok" class="primary">Remove</button>
  </div>
</dialog>

<dialog id="mover">
  <div class="crumb" id="mv-title"></div>
  <p class="empty">Choose the destination folder and, if you like, a new name. The project's <code>.opencode-local</code> moves with it, so its sessions, settings and port are kept. Stop the project first: Move is only available while it is closed.</p>
  <div class="crumb" id="mv-path"></div>
  <div class="folders" id="mv-list"></div>
  <div class="row">
    <span class="lbl">New name</span>
    <input type="text" id="mv-name" maxlength="200">
  </div>
  <div class="err" id="mv-err"></div>
  <div class="foot">
    <button id="mv-cancel">Cancel</button>
    <button id="mv-go" class="primary" disabled>Move here</button>
  </div>
</dialog>

<dialog id="repair">
  <div class="crumb" id="rp-title"></div>
  <p id="rp-text"></p>
  <p class="empty">Sessions filed under an older path are moved to this project. The older entries are hidden, not deleted, and their sessions are kept. Stop the project first.</p>
  <div class="foot">
    <button id="rp-cancel">Cancel</button>
    <button id="rp-go" class="primary">Repair</button>
  </div>
</dialog>

<dialog id="access">
  <div class="crumb" id="ac-title"></div>
  <p class="empty">For tools like curl: the password is only valid for this server run.</p>
  <div id="ac-body"></div>
  <div class="foot"><button id="ac-close">Close</button></div>
</dialog>

<dialog id="logbox">
  <div class="crumb" id="log-title"></div>
  <pre id="log-text"></pre>
  <div class="foot"><button id="log-close">Close</button></div>
</dialog>

<dialog id="transcript">
  <div class="crumb" id="tr-title"></div>
  <p class="empty">View opens the transcript in a new tab: a plain page you can print to PDF with the browser. PDF builds a file directly. Both read the project's own session database and show the conversation as the browser does.</p>
  <label class="toggle"><input type="checkbox" id="tr-tools"> Include tool calls and their output</label>
  <div class="folders" id="tr-list"></div>
  <div class="err" id="tr-err"></div>
  <div class="foot"><button id="tr-close">Close</button></div>
</dialog>

<dialog id="policy">
  <div class="crumb" id="pol-title"></div>
  <p class="path" id="pol-projpath"></p>
  <p class="empty">Extra access for this project, on top of your common Fence config. Edit it below, or with <b>Open in editor</b>; changes apply after <b>Stop</b>, then <b>Open</b>.</p>
  <details id="pol-help">
    <summary>What is this?</summary>
    <ul class="help">
      <li>A project can add <b>extra access</b> on top of the common Fence config (<code>~/.config/fence/fence.json</code>): extra read-only paths, extra read-write paths, extra web domains, and command rules.</li>
      <li>Command rules use <code>command.deny</code> to block a command in this project, and <code>command.allow</code> to permit one. An <b>allow overrides a matching deny</b> — including a deny from the common config or Fence's built-in list — so a project can relax a strict global policy for one command, e.g. allow <code>git push origin docs</code> while the common config denies <code>git push</code>.</li>
      <li>The policy file is stored <b>outside the project</b>, so it is never committed or shared through git, and the agent cannot rewrite it.</li>
      <li>Extra <b>domains</b> can optionally be <b>shared through git</b> (the toggle below); those live in <code>.ocdash/shared-domains.jsonc</code> in the project.</li>
      <li>So Fence's extra access is not blocked by OpenCode, ocdash also writes a matching <code>opencode.json</code> in the project, which OpenCode picks up automatically.</li>
      <li>Entries are merged onto the common config with Fence's merge rules: the list fields are appended and deduplicated, and other keys you add merge the same way.</li>
    </ul>
  </details>
  <p class="empty">Policy file: <code id="pol-path">…</code></p>
  <textarea id="pol-text" spellcheck="false" aria-label="Policy file contents"></textarea>
  <div class="row-buttons">
    <button id="pol-edit">Open in editor</button>
    <button id="pol-save" class="primary" disabled>Save</button>
  </div>
  <label class="toggle"><input type="checkbox" id="pol-share"> Use shared domains from <code>.ocdash/shared-domains.jsonc</code></label>
  <p class="empty" id="pol-share-note" hidden></p>
  <div id="pol-shared-block" hidden>
    <p class="empty">Shared file: <code id="pol-shared-path">…</code></p>
    <textarea id="pol-shared-text" spellcheck="false" aria-label="Shared domains file contents"></textarea>
    <div class="row-buttons">
      <button id="pol-shared-edit">Open in editor</button>
      <button id="pol-shared-save" class="primary" disabled>Save</button>
    </div>
  </div>
  <div id="pol-warn" class="pol-warn" hidden></div>
  <div class="err" id="pol-err"></div>
  <pre id="pol-resolved" hidden></pre>
  <div class="foot">
    <button id="pol-close">Close</button>
    <button id="pol-verify">Show resolved rules</button>
  </div>
</dialog>
</main>
<script>
"use strict";
const KEY = "ocdash-token";
if (location.hash.startsWith("#t=")) {
  try { localStorage.setItem(KEY, decodeURIComponent(location.hash.slice(3))); } catch (e) {}
  history.replaceState(null, "", location.pathname + location.search);
}
const $ = (id) => document.getElementById(id);

function el(tag, props, ...kids) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else if (value !== false && value != null) node.setAttribute(key, value);
  }
  for (const kid of kids) node.append(kid);
  return node;
}

// A button inside the "More" overflow menu: run fn and close the menu.
function moreItem(label, fn, extra) {
  return el("button", { ...(extra || {}), onclick: (e) => {
    const details = e.currentTarget.closest("details");
    if (details) details.open = false;
    fn();
  } }, label);
}

function banner(message) {
  $("banner").hidden = !message;
  $("banner").textContent = message || "";
}

async function api(path, body) {
  let token = "";
  try { token = localStorage.getItem(KEY) || ""; } catch (e) {}
  const options = { headers: { "Authorization": "Bearer " + token } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let data = {};
  try { data = await response.json(); } catch (e) {}
  if (response.status === 401) {
    banner("Not authorized. Run ocdash.py to open the dashboard with a fresh link.");
    throw new Error("unauthorized");
  }
  if (!response.ok) throw new Error(data.error || ("HTTP " + response.status));
  return data;
}

async function act(fn) {
  try { banner(""); await fn(); } catch (e) { if (e.message !== "unauthorized") banner(e.message); }
  refresh();
}

let lastState = "";
const openNotes = {};  // per project: why it would not open (shown in its row)
function setOpenNote(id, message) {
  if (message) openNotes[id] = message; else delete openNotes[id];
  lastState = "";  // force the next render to redraw the row's note
}
async function openProject(p) {
  const href = "/open/" + p.id;
  const name = "ocdash-" + p.id;
  // Already running: just show it (reusing its tab), no check needed.
  if (p.state === "running" || p.state === "starting") {
    setOpenNote(p.id, "");
    window.open(href, name);
    return;
  }
  setOpenNote(p.id, "");
  try {
    const d = await api("/api/projects/" + p.id + "/check", {});
    if (d.ok) { window.open(href, name); return; }
    setOpenNote(p.id, "Cannot open: " + d.problems.join(" "));
  } catch (e) {
    if (e.message !== "unauthorized") setOpenNote(p.id, "Cannot open: " + e.message);
  }
  refresh();
}
function render(state) {
  const text = JSON.stringify(state);
  if (text === lastState) return;
  lastState = text;
  const list = $("list");
  list.replaceChildren();
  $("empty").hidden = state.projects.length > 0;
  for (const p of state.projects) {
    const polNote = (p.policy === "local" ? " · custom config" : "")
      + (p.share_domains ? " · shared domains" : "");
    const ocNote = p.opencode === "shadowed" ? " · opencode: opencode.jsonc"
      : p.opencode === "foreign" ? " · opencode: unmanaged opencode.json"
      : "";
    const lockWhat = p.in_use
      ? (p.in_use.mode === "tui" ? "a terminal session (octui.py)" : "another server")
      : "";
    const lockNote = p.in_use ? " · in use by " + lockWhat : "";
    const warnNote = p.warning ? " · " + p.warning : "";
    const changedNote = p.changed ? " · config changed — Stop, then Open to apply" : "";
    const orphan = p.orphans && p.orphans.count ? p.orphans : null;
    const label = (!p.exists ? "missing: directory not found"
      : p.state === "failed" ? "failed: " + (p.error || "unknown error")
      : p.state === "running" ? "running on port " + p.port
      : p.state) + polNote + ocNote + lockNote + warnNote + changedNote;
    const cls = !p.exists ? "missing" : p.state;
    const active = p.state === "starting" || p.state === "running";
    const stateDiv = el("div", { class: "state " + cls }, label);
    if (openNotes[p.id]) {
      stateDiv.append(el("div", { class: "open-note" }, openNotes[p.id]));
    }
    if (orphan) {
      const plural = orphan.count === 1 ? "" : "s";
      stateDiv.append(el("span", {
        class: "orphan",
        title: "OpenCode still files " + orphan.count + " session" + plural
          + " under an older path:\n  " + orphan.paths.join("\n  ")
          + "\n\nUse More → Repair… to move them to this project. Stop the project first." },
        " · " + orphan.count + " session" + plural + " from an old location"));
    }
    list.append(el("li", {},
      el("div", { class: "info" },
        el("div", { class: "name" }, p.name),
        el("div", { class: "path" }, p.path),
        stateDiv),
      el("div", { class: "actions" },
        (p.in_use
          ? el("button", { class: "btn primary", disabled: true, title: "This project is already open in " + lockWhat }, "Open")
          : el("button", { class: "btn primary", title: "Open the project, reusing its tab if already open and starting its server if it is not running", onclick: () => openProject(p) }, "Open")),
        el("button", { disabled: !active, onclick: () => act(() => api("/api/projects/" + p.id + "/stop", {})) }, "Stop"),
        el("button", { onclick: () => showPolicy(p) }, "Config"),
        el("button", { onclick: () => showTranscript(p) }, "Transcript"),
        el("button", { disabled: !p.exists || !!p.in_use || active,
          title: !p.exists ? "The project directory is missing"
            : p.in_use ? "This project is already open in " + lockWhat + "; stop it first"
            : active ? "This project's server is running; stop it first"
            : "Move or rename this project's folder",
          onclick: () => askMove(p) }, "Move"),
        el("details", { class: "more" },
          el("summary", { title: "More actions: Access, Log, Repair" }, "⋯"),
          el("div", { class: "menu" },
            moreItem("Access", () => showAccess(p),
                     { disabled: p.state !== "running",
                       title: p.state !== "running"
                         ? "Available while the project's server is running"
                         : "Show this run's address and password, for curl and similar tools" }),
            moreItem("Log", () => showLog(p)),
            el("button", { disabled: !orphan || !p.exists || !!p.in_use || active,
              title: !orphan ? "No sessions from an old location"
                : !p.exists ? "The project directory is missing"
                : p.in_use ? "This project is already open in " + lockWhat + "; stop it first"
                : active ? "This project's server is running; stop it first"
                : "Move " + orphan.count + " session"
                  + (orphan.count === 1 ? "" : "s")
                  + " filed under an older path into this project",
              onclick: () => askRepair(p) }, "Repair…"))),
        el("button", { onclick: () => askRemove(p) }, "Remove"))));
  }
}

async function refresh() {
  try { render(await api("/api/state")); } catch (e) {
    if (e.message !== "unauthorized") banner(e.message);
  }
}

async function showLog(p) {
  try {
    const data = await api("/api/projects/" + p.id + "/log");
    $("log-title").textContent = p.name + " – server log";
    $("log-text").textContent = data.log || "(empty)";
    $("logbox").showModal();
  } catch (e) { banner(e.message); }
}
$("log-close").onclick = () => $("logbox").close();

let trId = null;
async function showTranscript(p) {
  trId = p.id;
  $("tr-title").textContent = p.name + " – transcript";
  $("tr-err").textContent = "";
  const box = $("tr-list");
  box.replaceChildren(el("div", { class: "empty" }, "Loading…"));
  $("transcript").showModal();
  try {
    const d = await api("/api/projects/" + p.id + "/sessions");
    box.replaceChildren();
    if (!d.sessions.length) {
      box.append(el("div", { class: "empty" }, "No sessions in this project yet."));
      return;
    }
    for (const s of d.sessions) {
      box.append(el("div", { class: "pol-item" },
        el("span", {}, (s.title || "(untitled)") + " · " + s.updated),
        el("span", { class: "actions" },
          el("button", { onclick: () => deliverTranscript(s.id, "html") }, "View"),
          el("button", { onclick: () => deliverTranscript(s.id, "pdf") }, "PDF"))));
    }
  } catch (e) { box.replaceChildren(); $("tr-err").textContent = e.message; }
}

async function deliverTranscript(session, format) {
  $("tr-err").textContent = "";
  try {
    const d = await api("/api/projects/" + trId + "/transcript",
      { session, format, tools: $("tr-tools").checked });
    const a = el("a", { href: d.url });
    if (format === "pdf") a.setAttribute("download", "");
    else { a.target = "_blank"; a.rel = "noopener"; }
    document.body.append(a);
    a.click();
    a.remove();
  } catch (e) { $("tr-err").textContent = e.message; }
}
$("tr-close").onclick = () => $("transcript").close();

async function showAccess(p) {
  try {
    const d = await api("/api/projects/" + p.id + "/login");
    $("ac-title").textContent = p.name + " – server access";
    const box = $("ac-body");
    box.replaceChildren();
    const fields = [["Address", "http://127.0.0.1:" + d.port], ["Username", d.username], ["Password", d.password]];
    for (const [label, value] of fields) {
      box.append(el("div", { class: "row" },
        el("span", { class: "lbl" }, label),
        el("input", { type: "text", readonly: true, value: value, onfocus: (e) => e.target.select() }),
        el("button", { onclick: () => { navigator.clipboard.writeText(value).catch(() => {}); } }, "Copy")));
    }
    $("access").showModal();
  } catch (e) { banner(e.message); }
}
$("ac-close").onclick = () => { $("ac-body").replaceChildren(); $("access").close(); };

let removing = null;
function askRemove(p) {
  removing = p;
  $("rm-text").textContent = "Remove " + p.name + " from the list? Your project files are not touched.";
  $("rm-data").checked = false;
  $("removal").showModal();
}
$("rm-cancel").onclick = () => $("removal").close();
$("rm-ok").onclick = () => {
  const p = removing, deleteData = $("rm-data").checked;
  $("removal").close();
  act(() => api("/api/projects/" + p.id + "/remove", { delete_data: deleteData }));
};

function folderList(box, data, onGo) {
  box.replaceChildren();
  if (data.parent !== null) box.append(el("button", { onclick: () => onGo(data.parent) }, "↑ .."));
  for (const entry of data.entries) box.append(el("button", { onclick: () => onGo(entry.path) }, "📁 " + entry.name));
  if (!data.entries.length) box.append(el("div", { class: "empty" }, "No subfolders."));
}

let current = null;
async function browse(path) {
  $("pk-err").textContent = "";
  try {
    const d = await api("/api/browse?path=" + encodeURIComponent(path || ""));
    current = d.path;
    $("pk-path").textContent = d.path || "Choose a location";
    $("pk-use").disabled = !d.path;
    $("pk-mk").disabled = !d.path;
    folderList($("pk-list"), d, browse);
  } catch (e) { $("pk-err").textContent = e.message; }
}
$("add").onclick = () => { $("pk-new").value = ""; $("picker").showModal(); browse(""); };
$("pk-cancel").onclick = () => $("picker").close();
$("pk-mk").onclick = async () => {
  const name = $("pk-new").value.trim();
  if (!name) return;
  try {
    const made = await api("/api/mkdir", { parent: current, name });
    $("pk-new").value = "";
    browse(made.path);
  } catch (e) { $("pk-err").textContent = e.message; }
};
$("pk-use").onclick = async () => {
  try {
    await api("/api/projects", { path: current });
    $("picker").close();
    refresh();
  } catch (e) { $("pk-err").textContent = e.message; }
};

let moving = null;
let mvDir = "";
async function mvBrowse(path) {
  $("mv-err").textContent = "";
  try {
    const d = await api("/api/browse?path=" + encodeURIComponent(path || ""));
    mvDir = d.path;
    $("mv-path").textContent = d.path || "Choose a destination";
    $("mv-go").disabled = !d.path;
    folderList($("mv-list"), d, mvBrowse);
  } catch (e) { $("mv-err").textContent = e.message; }
}

function askMove(p) {
  moving = p;
  $("mv-title").textContent = "Move " + p.name;
  $("mv-name").value = p.name;
  $("mv-err").textContent = "";
  $("mv-go").disabled = true;
  $("mover").showModal();
  mvBrowse(p.parent);
}
$("mv-cancel").onclick = () => $("mover").close();
$("mv-go").onclick = async () => {
  const name = $("mv-name").value.trim();
  if (!name) { $("mv-err").textContent = "a name is required"; return; }
  if (name.includes("/")) { $("mv-err").textContent = "the name cannot contain a slash"; return; }
  const target = (mvDir === "/" ? "" : mvDir) + "/" + name;
  $("mv-err").textContent = "";
  try {
    await api("/api/projects/" + moving.id + "/move", { path: target });
    $("mover").close();
    refresh();
  } catch (e) { $("mv-err").textContent = e.message; }
};

let repairing = null;
function askRepair(p) {
  repairing = p;
  const count = p.orphans ? p.orphans.count : 0;
  $("rp-title").textContent = "Repair " + p.name;
  $("rp-text").textContent = "Move " + count + " session"
    + (count === 1 ? "" : "s") + " that OpenCode still files under an older path"
    + (p.orphans && p.orphans.paths.length ? " (" + p.orphans.paths.join(", ") + ")" : "")
    + " into this project?";
  $("repair").showModal();
}
$("rp-cancel").onclick = () => $("repair").close();
$("rp-go").onclick = () => {
  const p = repairing;
  $("repair").close();
  act(async () => {
    const r = await api("/api/projects/" + p.id + "/repair", {});
    banner("Repaired " + p.name + ": moved " + (r.sessions || 0)
      + " session" + ((r.sessions || 0) === 1 ? "" : "s") + " to this project.");
  });
};

let polId = null;
let polOriginal = "";
let polShareOriginal = false;
let polSharedOriginal = "";
let polSharedPresent = false;
let polRunning = false;

function polSync() {
  $("pol-save").disabled = $("pol-text").value === polOriginal;
  const shareChanged = $("pol-share").checked !== polShareOriginal;
  const sharedChanged = !$("pol-shared-block").hidden
    && $("pol-shared-text").value !== polSharedOriginal;
  $("pol-shared-save").disabled = !(shareChanged || sharedChanged);
}

function polShowShared() {
  const shareChanged = $("pol-share").checked !== polShareOriginal;
  $("pol-shared-block").hidden =
    !($("pol-share").checked || polSharedPresent || shareChanged);
}

function polDirty() {
  return $("pol-text").value !== polOriginal
    || $("pol-share").checked !== polShareOriginal
    || (!$("pol-shared-block").hidden && $("pol-shared-text").value !== polSharedOriginal);
}

function polApplySave(d) {
  if (d.policy_text != null) { $("pol-text").value = d.policy_text; polOriginal = d.policy_text; }
  if (d.shared_text != null) { $("pol-shared-text").value = d.shared_text; polSharedOriginal = d.shared_text; }
  if ("share_domains" in d) { $("pol-share").checked = !!d.share_domains; polShareOriginal = !!d.share_domains; }
  if ("shared_present" in d) polSharedPresent = !!d.shared_present;
  if (d.policy_path) $("pol-path").textContent = d.policy_path;
  if (d.shared_path) $("pol-shared-path").textContent = d.shared_path;
  polShowShared();
  polSync();
}

function polApplyEdit(d, target) {
  if (target === "shared") {
    if (d.policy_text != null) { $("pol-shared-text").value = d.policy_text; polSharedOriginal = d.policy_text; }
    if (d.path) $("pol-shared-path").textContent = d.path;
    polSharedPresent = true;
  } else {
    if (d.policy_text != null) { $("pol-text").value = d.policy_text; polOriginal = d.policy_text; }
    if (d.path) $("pol-path").textContent = d.path;
  }
  polShowShared();
  polSync();
}

$("pol-text").addEventListener("input", polSync);
$("pol-shared-text").addEventListener("input", polSync);
$("pol-share").addEventListener("change", () => { polShowShared(); polSync(); });

$("pol-close").onclick = () => {
  if (polDirty() && !confirm("Discard the unsaved changes?")) return;
  $("policy").close();
};

async function showPolicy(p) {
  try {
    const d = await api("/api/projects/" + p.id + "/policy");
    polId = p.id;
    polRunning = (p.state === "running" || p.state === "starting");
    $("pol-title").textContent = p.name + " – project policy";
    $("pol-projpath").textContent = p.path;
    $("pol-path").textContent = d.policy_path || "(created when you first open or save)";
    $("pol-text").value = d.policy_text || "";
    polOriginal = $("pol-text").value;
    $("pol-share").checked = !!d.share_domains;
    polShareOriginal = !!d.share_domains;
    polSharedPresent = !!d.shared_present;
    $("pol-shared-path").textContent = d.shared_path || "";
    $("pol-shared-text").value = d.shared_text || "";
    polSharedOriginal = $("pol-shared-text").value;
    const notes = [];
    if (d.migrated_from) {
      notes.push("Imported the project's " + d.migrated_from + " into the host policy; ocdash no longer reads that file. Remove " + d.migrated_from + " from the project to clear this note.");
    }
    if (d.opencode === "shadowed") {
      notes.push("This project has an opencode.jsonc, which OpenCode prefers; the derived permissions are not used.");
    } else if (d.opencode === "foreign") {
      notes.push("This project has an opencode.json this dashboard did not create; it is left untouched.");
    }
    const warn = $("pol-warn");
    warn.hidden = notes.length === 0;
    warn.textContent = notes.join(" ");
    const shareNote = $("pol-share-note");
    if (!d.shared_present) {
      shareNote.hidden = true;
    } else if (d.share_domains) {
      shareNote.hidden = false;
      shareNote.textContent = "Sharing is on: domains are added from the project's committed file.";
    } else {
      shareNote.hidden = false;
      shareNote.textContent = "This project has .ocdash/shared-domains.jsonc, but sharing is off on this machine; it is ignored.";
    }
    $("pol-err").textContent = "";
    $("pol-resolved").hidden = true;
    polShowShared();
    polSync();
    $("policy").showModal();
  } catch (e) { banner(e.message); }
}

$("pol-save").onclick = async () => {
  $("pol-err").textContent = "";
  try {
    const d = await api("/api/projects/" + polId + "/policy",
                        { policy_text: $("pol-text").value });
    polApplySave(d);
    $("pol-err").textContent = polRunning
      ? "Saved. To apply: Stop the server, then Open the project."
      : "Saved.";
  } catch (e) { $("pol-err").textContent = e.message; }
};

$("pol-shared-save").onclick = async () => {
  $("pol-err").textContent = "";
  try {
    const d = await api("/api/projects/" + polId + "/policy",
                        { share_domains: $("pol-share").checked,
                          shared_text: $("pol-shared-text").value });
    polApplySave(d);
    $("pol-err").textContent = "Saved the shared domains file. Commit it to share it with clones."
      + (polRunning ? " To apply: Stop the server, then Open the project." : "");
  } catch (e) { $("pol-err").textContent = e.message; }
};

async function polEdit(target) {
  $("pol-err").textContent = "";
  const button = target === "shared" ? $("pol-shared-edit") : $("pol-edit");
  button.disabled = true;
  try {
    const d = await api("/api/projects/" + polId + "/policy/edit", { target: target });
    polApplyEdit(d, target);
    $("pol-err").textContent = d.still_open
      ? "The editor is still open; reopen this dialog to see the result."
      : "Edited with " + d.command + ". Reopen the project (Stop, then Open) to apply Fence changes.";
  } catch (e) { $("pol-err").textContent = e.message; }
  finally { button.disabled = false; }
}

$("pol-edit").onclick = () => polEdit("policy");
$("pol-shared-edit").onclick = () => polEdit("shared");

$("pol-verify").onclick = async () => {
  const box = $("pol-resolved");
  box.hidden = false;
  box.textContent = "Running fence config show…";
  try {
    const d = await api("/api/projects/" + polId + "/policy/resolved");
    if (d.error) { box.textContent = d.error; return; }
    const parts = [];
    parts.push("filesystem: " + JSON.stringify(d.filesystem, null, 2));
    parts.push("network: " + JSON.stringify(d.network, null, 2));
    parts.push("commands: " + JSON.stringify(d.commands, null, 2));
    parts.push("opencode.json permissions: " +
      (d.opencode ? JSON.stringify(d.opencode.permissions, null, 2) : "none"));
    box.textContent = parts.join("\n");
  } catch (e) { box.textContent = e.message; }
};

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 2000);
</script>
</body>
</html>
"""

OPEN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Opening project…</title>
<style>
:root{color-scheme:light dark}
body{font:16px/1.5 system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;margin:0}
main{max-width:30rem;padding:1rem;text-align:center}
pre{text-align:left;max-height:40vh;overflow:auto;font-size:.8rem;white-space:pre-wrap}
</style>
</head>
<body>
<main>
<p id="msg">Starting project…</p>
<pre id="log" hidden></pre>
<p><a href="/">Back to the dashboard</a></p>
</main>
<script>
"use strict";
// The dashboard opens this page by name (target "ocdash-<id>") so that a later
// Open reuses the tab instead of piling up connections. Keep the opener
// relation: the browser only lets the dashboard re-target this window by name
// (across origins) while the dashboard is still its opener, so we must not null
// window.opener here.
const id = location.pathname.split("/")[2];
const say = (text) => { document.getElementById("msg").textContent = text; };

async function api(path, body) {
  let token = "";
  try { token = localStorage.getItem("ocdash-token") || ""; } catch (e) {}
  const options = { headers: { "Authorization": "Bearer " + token } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let data = {};
  try { data = await response.json(); } catch (e) {}
  if (response.status === 401) throw new Error("Not authorized. Run ocdash.py to open the dashboard with a fresh link.");
  if (!response.ok) throw new Error(data.error || ("HTTP " + response.status));
  return data;
}

(async () => {
  const showLog = async () => {
    try {
      const d = await api("/api/projects/" + id + "/log");
      const pre = document.getElementById("log");
      pre.hidden = false;
      pre.textContent = d.log || "(no output yet)";
    } catch (e) { /* the log is best-effort */ }
  };
  try {
    await api("/api/projects/" + id + "/start", {});
    const started = Date.now();
    for (;;) {
      const state = await api("/api/state");
      const p = state.projects.find((x) => x.id === id);
      if (!p) { say("This project is no longer in the list."); return; }
      if (p.state === "running") {
        const login = await api("/api/projects/" + id + "/login");
        say("Opening " + p.name + "…");
        location.replace(login.url);
        return;
      }
      if (p.state === "failed" || p.state === "stopped") {
        say("Could not start " + p.name + ": " + (p.error || p.state));
        await showLog();
        return;
      }
      say("Starting " + p.name + "…");
      // A slow start is silent otherwise; show what the server has said so far.
      if (Date.now() - started > 2500) await showLog();
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
  } catch (e) { say(e.message); }
})();
</script>
</body>
</html>
"""


# ------------------------------------------------------------ entry point


def is_dashboard(port):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping")
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return json.load(response).get("app") == "ocweb-dashboard"
    except (OSError, ValueError, AttributeError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, help="dashboard port (default: from config.json)")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open a browser; print the dashboard link instead")
    parser.add_argument("--check", action="store_true",
                        help="run the start-up preflight and exit")
    args = parser.parse_args()

    # Report what is missing before touching anything else, so a new user is
    # told what to do (and `--check` can be used in a script without side
    # effects: no config is written, no port is bound).
    errors, warnings = preflight(include_hints=args.check)
    fatal = report_preflight(errors, warnings)
    if args.check:
        if not errors and not warnings:
            print("Preflight: all checks passed.", flush=True)
        return fatal
    if fatal:
        print("Fix the error(s) above, then start ocdash again.",
              file=sys.stderr, flush=True)
        return 1

    config = load_config(args.port)
    secret = load_secret()
    port = config["port"]
    url = f"http://127.0.0.1:{port}/#t={secret}"

    def show():
        if args.no_browser:
            print(f"Dashboard link (contains the access token): {url}", flush=True)
        else:
            webbrowser.open(url)

    if occommon.listening(port):
        if is_dashboard(port):
            print(f"Dashboard already running on port {port}.", flush=True)
            show()
            return 0
        print(f"Port {port} is in use by another program.", file=sys.stderr)
        return 1

    app = App(config, secret)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"Cannot listen on port {port}: {exc}", file=sys.stderr)
        return 1
    httpd.app = app

    def request_stop(signum, frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, request_stop)

    print(f"Dashboard: http://127.0.0.1:{port}/", flush=True)
    print("Press Ctrl+C to stop the dashboard and all project servers.", flush=True)
    show()
    try:
        httpd.serve_forever()
    finally:
        print("Stopping project servers...", flush=True)
        app.manager.stop_all()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
