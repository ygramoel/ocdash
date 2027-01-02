#!/usr/bin/env python3
"""Shared building blocks for the OpenCode/Fence launchers.

Used by ocweb.py and octui.py (and, in time, ocdash.py). Nothing here talks to
the user directly: it creates per-project storage, builds the Fence environment
and sandbox command, and manages the project-local Fence policy.
"""

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PRIVATE_NAME = ".opencode-local"
PORT_FILE = "port"
LOCK_FILE = "lock"
PROJECT_ID_FILE = "project-id"
SNAPSHOT_FILE = "enforced-policy.md"
USERNAME = "opencode"
POLICY_BASE = "@base"
# The tools a project's server needs; the dashboard and the launchers check them
# before starting one.
SANDBOX_BINARIES = ("bwrap", "fence", "opencode", "socat")

# Host-side, per-project configuration: ~/.config/ocdash/projects/<id>/.
HOST_CONFIG_NAME = "ocdash"
HOST_POLICY_FILE = "policy.jsonc"      # personal, hand- or scaffold-authored
HOST_POLICY_GENERATED = "fence.jsonc"  # generated effective policy (--settings)
HOST_METADATA_FILE = "project.json"

# Committed, opt-in shared domains inside the project.
SHARE_DIR = ".ocdash"
SHARE_FILE = "shared-domains.jsonc"

# Project files that feed the effective policy: the agent must never write them.
DENY_WRITE = (
    "fence.json",
    "fence.jsonc",
    "opencode.json",
    "opencode.jsonc",
    ".opencode/opencode.json",
    ".opencode/opencode.jsonc",
    f"{SHARE_DIR}/{SHARE_FILE}",
)

# A project's own Fence policy from before the host-side design; imported once.
LEGACY_POLICY_FILES = ("fence.jsonc", "fence.json")

OPENCODE_FILE = "opencode.json"
OPENCODE_JSONC = "opencode.jsonc"
OPENCODE_SCHEMA = "https://opencode.ai/config.json"
# A hostname, optionally with a leading wildcard label, or a plain label.
DOMAIN_RE = re.compile(
    r"^(?:\*\.)?[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")


class OcError(Exception):
    """A problem whose message is safe to show to the user."""


class PolicyError(OcError):
    """A per-project policy problem whose message is safe to show."""


# --------------------------------------------------------------- networking


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def port_free(port):
    if listening(port):
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def auth_token(password):
    """Base64 of "user:password", as expected by OpenCode's ?auth_token=."""
    return base64.b64encode(f"{USERNAME}:{password}".encode()).decode()


def login_url(port, password):
    # Always 127.0.0.1 (never "localhost"): browser storage is per origin.
    token = urllib.parse.quote(auth_token(password), safe="")
    return f"http://127.0.0.1:{port}/?auth_token={token}"


def answering(port, password):
    """True once the HTTP server itself responds (not just the TCP port)."""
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


def register_project(port, password):
    """Resolve the server's own location, which registers its project on the
    server, so it shows up in OpenCode's list of recent projects. A failure is
    not fatal, so it warns and returns False rather than raising."""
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


# ------------------------------------------------------------------ storage


def write_private_file(path, text):
    """Atomically write a file readable only by the current user."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.replace(tmp, path)


def project_tmp_dir(private):
    """A short, project-specific temporary directory for Fence.

    Fence puts its bridge and argv-exec Unix sockets under ``os.TempDir()``, and
    a Unix socket path is limited to about 107 bytes; a deep project path would
    push those sockets past the limit. The directory therefore lives under the
    system temporary directory with a short, stable name derived from the
    project. Fence binds only this directory into the sandbox, so the rest of
    the host /tmp (X11 sockets and all) stays hidden."""
    token = hashlib.sha256(str(private.resolve()).encode()).hexdigest()[:16]
    base = os.environ.get("TMPDIR") or "/tmp"
    return Path(base) / f"ocdash-{token}"


def ensure_private(project):
    """Create and return <project>/.opencode-local, refusing symlinks.

    Also creates the short temp directory Fence uses (see ``project_tmp_dir``)
    and keeps Git (including OpenCode's snapshot repository, which lives inside
    this folder and snapshots the project's work tree) away from the folder with
    a .gitignore holding '*'."""
    private = project / PRIVATE_NAME
    if private.is_symlink():
        raise OcError(f"private storage must not be a symlink: {private}")
    if private.exists() and not private.is_dir():
        raise OcError(f"private storage is not a directory: {private}")
    private.mkdir(mode=0o700, exist_ok=True)
    for name in ("data", "state", "cache"):
        folder = private / name
        if folder.is_symlink():
            raise OcError(f"private storage subdirectory must not be a symlink: {folder}")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("npm-cache", "npm-logs"):
        folder = private / name
        if folder.is_symlink():
            raise OcError(f"private storage subdirectory must not be a symlink: {folder}")
        folder.mkdir(exist_ok=True, mode=0o700)
    tmp = project_tmp_dir(private)
    if tmp.is_symlink():
        raise OcError(f"temporary storage must not be a symlink: {tmp}")
    try:
        tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        # The name is predictable, so insist on our own private directory even
        # if something else already created it (chmod fails if we are not owner).
        os.chmod(tmp, 0o700)
    except OSError as exc:
        raise OcError(f"cannot prepare {tmp}: {exc.strerror or exc}")
    try:
        with open(private / ".gitignore", "x") as handle:
            handle.write("*\n")
    except FileExistsError:
        pass
    except OSError as exc:
        raise OcError(f"cannot write {private / '.gitignore'}: {exc.strerror or exc}")
    return private


def resolve_project(raw):
    """Expand and validate a project directory given on the command line."""
    try:
        project = Path(raw).expanduser().resolve(strict=True)
    except OSError as exc:
        raise OcError(str(exc))
    if not project.is_dir():
        raise OcError(f"not a directory: {project}")
    if project == Path.home().resolve():
        raise OcError("refusing to use your home directory as a project")
    if project == Path(project.anchor):
        raise OcError("refusing to use the filesystem root as a project")
    return project


def require_binaries(names):
    for binary in names:
        if not shutil.which(binary):
            raise OcError(f"{binary} not found in PATH")


def sqlite3_hint(python=None):
    """The message shown when the running Python has no sqlite3 support."""
    python = python or sys.executable
    script = Path(sys.argv[0]).name or "ocdash.py"
    return (
        f"This Python has no working sqlite3 module:\n"
        f"  {python}\n\n"
        f"ocdash keeps each project's sessions in a SQLite database, so it needs\n"
        f"the sqlite3 module. The compiled '_sqlite3' part is missing, which\n"
        f"usually means this Python was built from source (pyenv, conda or a\n"
        f"manual build) without the SQLite development files.\n\n"
        f"Pick one:\n"
        f"  * Use your system Python:  /usr/bin/python3 {script}\n"
        f"  * Debian/Ubuntu/Mint:      sudo apt install python3-full\n"
        f"  * pyenv or source Python:  sudo apt install libsqlite3-dev, then\n"
        f"                             rebuild it, e.g. pyenv install --force <version>"
    )


def require_sqlite3():
    """Return the sqlite3 module, or exit with a hint a new user can act on.

    A Python built without the SQLite development files has no compiled
    ``_sqlite3`` extension, so ``import sqlite3`` fails with a bare
    ModuleNotFoundError that says nothing about the cure."""
    try:
        import sqlite3
    except ModuleNotFoundError as exc:
        if exc.name not in ("sqlite3", "_sqlite3"):
            raise
        raise SystemExit(sqlite3_hint()) from None
    return sqlite3


# --------------------------------------------------------------------- lock


# One project's OpenCode data (sessions, snapshots, the SQLite database) may
# only be used by one server/TUI at a time. The lock is an advisory flock(2) on
# <private>/lock: the kernel releases it when the last holder exits, so there is
# no stale-lock case to detect or override. The launcher passes the fd to Fence
# (a server via subprocess pass_fds, the TUI by clearing close-on-exec before
# exec). Fence outlives the launcher, so the lock lives exactly as long as the
# sandboxed process, even if the launcher is killed and the server is orphaned.
LOCK_MODE_LABELS = {
    "tui": "a terminal session (octui.py)",
    "server": "a browser server (ocdash.py or ocweb.py)",
}


def lock_holder_message(holder):
    """A human message for a lock held by someone else."""
    holder = holder or {}
    who = LOCK_MODE_LABELS.get(holder.get("mode"), "another OpenCode instance")
    detail = ""
    pid, since = holder.get("pid"), holder.get("since")
    if isinstance(pid, int):
        when = (", since " + time.strftime("%Y-%m-%d %H:%M", time.localtime(since))
                if isinstance(since, int) else "")
        detail = f" (pid {pid}{when})"
    return (f"this project is already open in {who}{detail}; stop it before "
            f"opening it here")


class ProjectLock:
    """An acquired lock; keep it (and its fd, passed to Fence) alive for as long
    as the project is open, then release()."""

    def __init__(self, path, fd, info):
        self.path = path
        self.fd = fd
        self.info = info

    def release(self):
        if self.fd < 0:
            return
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = -1

    def __del__(self):
        # Safety net: a dropped lock must not keep the project locked for the
        # rest of the process's life. (The sandbox holds its own fd copy, so
        # this only drops the launcher's reference.)
        try:
            self.release()
        except Exception:  # noqa: BLE001 - never raise from __del__
            pass


def read_lock(private):
    """The holder's recorded info, or None. This is for the error message only;
    whether the lock is actually held is decided by flock, not by this file."""
    path = Path(private) / LOCK_FILE
    if path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def acquire_lock(private, mode):
    """Take the project's lock for `mode`, or raise OcError naming the holder.

    The lock file is created once and never unlinked, so the flock always
    refers to the same inode."""
    private = Path(private)
    if private.is_symlink():
        raise OcError(f"private storage must not be a symlink: {private}")
    path = private / LOCK_FILE
    if path.is_symlink():
        raise OcError(f"lock file must not be a symlink: {path}")
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise OcError(f"cannot create lock file {path}: {exc.strerror or exc}")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = read_lock(private)
        os.close(fd)
        raise OcError(lock_holder_message(holder))
    info = {"pid": os.getpid(), "mode": mode, "since": int(time.time())}
    try:
        os.ftruncate(fd, 0)
        os.write(fd, (json.dumps(info) + "\n").encode())
    except OSError:
        pass
    return ProjectLock(path, fd, info)


def lock_status(private):
    """The holder's info if the project is currently locked by someone, else
    None. Uses flock, so a lock left behind by a dead process reads as free."""
    path = Path(private) / LOCK_FILE
    if not path.exists() or path.is_symlink():
        return None
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return read_lock(private) or {}
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


# -------------------------------------------------------------------- fence


# Fence runs the sandbox itself (it invokes bubblewrap internally), so ocdash
# must not wrap Fence in another bwrap: on systems that restrict unprivileged
# user namespaces (Ubuntu 24.04+/Mint 22+), the nested user namespace is refused
# and the sandbox never starts.
#
# `fence -p` shares the directory holding its bridge sockets with the sandbox,
# and that directory is `os.TempDir()`. `sandbox_env` therefore points TMPDIR at
# a short per-project directory (see `project_tmp_dir`), so Fence binds only that
# into the sandbox while its own `--tmpfs /tmp` keeps the rest of the host /tmp
# hidden. Left at the default, Fence would bind the whole host /tmp into the
# sandbox, exposing unrelated files and pathname sockets (for example X11).
def sandbox_env(private, password=None):
    """Environment for an OpenCode process running inside Fence for `private`."""
    env = os.environ.copy()
    env.update({
        "XDG_DATA_HOME": str(private / "data"),
        "XDG_STATE_HOME": str(private / "state"),
        "XDG_CACHE_HOME": str(private / "cache"),
        # Fence shares the directory holding its bridge sockets (os.TempDir())
        # with the sandbox. Point TMPDIR at the short per-project directory (see
        # project_tmp_dir) so it binds only that, not the host's /tmp.
        "TMPDIR": str(project_tmp_dir(private)),
        # npm (used for OpenCode plugins) keeps its cache and logs inside the
        # project instead of the shared ~/.npm. Both cases are set to be safe.
        "npm_config_cache": str(private / "npm-cache"),
        "NPM_CONFIG_CACHE": str(private / "npm-cache"),
        "npm_config_logs_dir": str(private / "npm-logs"),
        "NPM_CONFIG_LOGS_DIR": str(private / "npm-logs"),
    })
    if password is not None:
        env["OPENCODE_SERVER_USERNAME"] = USERNAME
        env["OPENCODE_PASSWORD"] = password
    return env


def server_command(port, settings, expose=()):
    extra = []
    for path in expose:
        extra += ["--expose-host-path", str(path)]
    return ["fence", *extra, "--settings", str(settings), "-p", str(port),
            "--", "opencode", "serve", "--hostname", "127.0.0.1",
            "--port", str(port)]


def tui_command(settings, expose=()):
    # --standalone runs the TUI with a private server, so one terminal is one
    # project: no shared background service, no per-user session database.
    extra = []
    for path in expose:
        extra += ["--expose-host-path", str(path)]
    return ["fence", *extra, "--settings", str(settings), "--", "opencode",
            "--standalone"]


# ------------------------------------------------------------------- policy
#
# A project's configuration lives on the host, in
# ~/.config/ocdash/projects/<id>/, never in the project directory: the agent
# can write the project, so a policy file there would let it rewrite its own
# confinement. The project keeps only its identity (.opencode-local/project-id)
# and the two files Fence and OpenCode read from the working directory, all
# named in the generated policy's denyWrite.


# Written when a project has no personal entries yet, so the file documents what
# a project can add. Whole-line comments and empty arrays only.
POLICY_TEMPLATE = """// Extra access for this project, on this computer. Not shared with clones.
// Whole-line // comments are allowed. List items are comma-separated (not
// comma-terminated); a trailing comma before ] or } is accepted too.
//
// These entries are merged onto your common Fence config
// (~/.config/fence/fence.json) with Fence's merge rules: the list fields below
// are appended and deduplicated, so you add only what is missing.
{
  "filesystem": {
    "allowRead": [
      // one path per line, e.g. "~/shared/reference-data"
    ],
    "allowWrite": [
      // one path per line, e.g. "~/shared/scratch"
    ]
  },
  "network": {
    "allowedDomains": [
      // one domain per line, e.g. "docs.example.com"
    ]
  },
  "command": {
    "deny": [
      // commands to block in this project, one whole command prefix per line,
      // e.g. "npm publish"
    ],
    "allow": [
      // commands to permit here even when the common config denies them: an
      // entry here overrides a matching "deny" (and Fence's built-in deny
      // list), which is how a project relaxes a strict global policy.
      // One whole command prefix per line, e.g. "git push origin docs"
    ]
  }
}
"""


SHARED_TEMPLATE = """// Domains this project may reach, shared with every clone through git.
// Review before enabling: each domain is an egress path for the agent.
// Whole-line // comments are allowed. List items are comma-separated (not
// comma-terminated); a trailing comma before ] or } is accepted too.
{
  "allowedDomains": [
    // one domain per line, e.g. "docs.example.com"
  ]
}
"""


def empty_policy():
    return {"allowRead": [], "allowWrite": [], "allowedDomains": [],
            "allowCommands": [], "denyCommands": []}


def _string_list(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _extend(entries, key, values):
    for value in values:
        if value not in entries[key]:
            entries[key].append(value)


# ------------------------------------------------------------ host location


def _xdg_config_home():
    value = os.environ.get("XDG_CONFIG_HOME")
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / ".config"


def host_root():
    return _xdg_config_home() / HOST_CONFIG_NAME / "projects"


def host_dir(project_id):
    return host_root() / project_id


# -------------------------------------------------------- project identity
#
# The id travels with a filesystem copy (.opencode-local is gitignored, so a
# git clone starts fresh). The host records the project's path, so a copy is
# forked to a new id while a move keeps the id.


PROJECT_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def new_project_id():
    return secrets.token_hex(16)


def read_project_id(private):
    path = Path(private) / PROJECT_ID_FILE
    if path.is_symlink():
        return None
    try:
        value = path.read_text().strip()
    except OSError:
        return None
    return value if PROJECT_ID_RE.match(value) else None


def write_project_id(private, project_id):
    write_private_file(Path(private) / PROJECT_ID_FILE, project_id + "\n")


def read_metadata(host):
    path = Path(host) / HOST_METADATA_FILE
    if path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def update_metadata(host, **fields):
    """Merge `fields` into the host metadata, preserving the rest."""
    host = Path(host)
    host.mkdir(parents=True, mode=0o700, exist_ok=True)
    document = read_metadata(host) or {}
    document.update(fields)
    write_private_file(host / HOST_METADATA_FILE, json.dumps(document, indent=2) + "\n")
    return document


def _copy_host_settings(source, target):
    target = Path(target)
    target.mkdir(parents=True, mode=0o700, exist_ok=True)
    policy = Path(source) / HOST_POLICY_FILE
    if policy.is_file() and not policy.is_symlink():
        write_private_file(target / HOST_POLICY_FILE, policy.read_text())


def _is_copy(recorded, current):
    """True when the recorded path is a different folder that still exists: this
    project is a copy of it, not a move to a new location."""
    return isinstance(recorded, str) and recorded != current and Path(recorded).is_dir()


def copied_from(project):
    """The folder this project was copied from, or None.

    A copy keeps the source's id and settings, so its recorded path differs and
    still exists (see ``sync_identity``). It is used to give a copy its own port:
    two different projects must not share one browser origin."""
    private = Path(project) / PRIVATE_NAME
    project_id = read_project_id(private)
    metadata = read_metadata(host_dir(project_id)) if project_id else None
    current = str(Path(project).resolve())
    recorded = (metadata or {}).get("path")
    return recorded if _is_copy(recorded, current) else None


def sync_identity(project):
    """Resolve a project's id and host directory, handling a copy or a move.

    - same path                    -> use the id as is;
    - different path, old one live -> a copy: fork a new id and its settings;
    - different path, old one gone -> a move: keep the id and retarget it.
    """
    project = Path(project).resolve()
    private = project / PRIVATE_NAME
    if private.is_symlink() or not private.is_dir():
        raise OcError(f"private storage is missing: {private}")
    current = str(project)
    project_id = read_project_id(private)
    if project_id is None:
        project_id = new_project_id()
        write_project_id(private, project_id)
        update_metadata(host_dir(project_id), path=current, share_domains=False)
        return project_id, host_dir(project_id)
    host = host_dir(project_id)
    metadata = read_metadata(host)
    if metadata is None or not isinstance(metadata.get("path"), str):
        update_metadata(host, path=current,
                        share_domains=bool((metadata or {}).get("share_domains")))
        return project_id, host
    recorded = metadata["path"]
    if recorded == current:
        return project_id, host
    if _is_copy(recorded, current):
        new_id = new_project_id()
        new_host = host_dir(new_id)
        _copy_host_settings(host, new_host)
        write_project_id(private, new_id)
        update_metadata(new_host, path=current,
                        share_domains=bool(metadata.get("share_domains")))
        return new_id, new_host
    update_metadata(host, path=current, share_domains=bool(metadata.get("share_domains")))
    return project_id, host


# --------------------------------------------------------- policy documents


def _strip_line_comments(text):
    """Blank out whole-line // comments. ocdash's JSONC keeps it that simple
    (the templates say so); the standard library has no JSONC parser. A comment
    line becomes spaces of the same length, so line numbers and character
    offsets in a parse error still point at the person's own text."""
    return "\n".join(" " * len(line) if line.lstrip().startswith("//") else line
                     for line in text.splitlines())


def _strip_trailing_commas(text):
    """Drop a comma followed only by whitespace before `]` or `}`, so a trailing
    comma is accepted; the standard library rejects it. Commas inside strings
    are left alone."""
    out = []
    in_string = escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
            out.append(char)
        elif char == ",":
            following = index + 1
            while following < len(text) and text[following] in " \t\r\n":
                following += 1
            if following < len(text) and text[following] in "}]":
                index += 1
                continue
            out.append(char)
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _parse_jsonc(text):
    """Parse ocdash's JSONC: whole-line // comments, then an optional trailing
    comma, then strict JSON."""
    return json.loads(_strip_trailing_commas(_strip_line_comments(text)))


def _invalid_json(label, text, exc):
    """A parse-error message that names the person's own line. The line number
    is trustworthy because _strip_line_comments keeps line positions."""
    message = f"{label}: {exc}"
    line = getattr(exc, "lineno", None)
    lines = text.splitlines()
    if isinstance(line, int) and 1 <= line <= len(lines):
        snippet = lines[line - 1].strip()
        if snippet:
            message += f" near: {snippet}"
    return message


def _read_json_object(path):
    path = Path(path)
    if path.is_symlink() or not path.exists():
        return None
    try:
        text = path.read_text()
    except (OSError, ValueError) as exc:
        raise PolicyError(f"cannot read {path}: {exc}")
    try:
        return _parse_jsonc(text)
    except ValueError as exc:
        raise PolicyError(_invalid_json(f"cannot read {path}", text, exc))


def read_policy_entries(path):
    """The allowRead/allowWrite/allowedDomains and command allow/deny of a JSONC
    policy file."""
    entries = empty_policy()
    data = _read_json_object(path)
    if not isinstance(data, dict):
        return entries
    filesystem = data.get("filesystem") or {}
    network = data.get("network") or {}
    command = data.get("command") or {}
    if isinstance(filesystem, dict):
        entries["allowRead"] = _string_list(filesystem.get("allowRead"))
        entries["allowWrite"] = _string_list(filesystem.get("allowWrite"))
    if isinstance(network, dict):
        entries["allowedDomains"] = _string_list(network.get("allowedDomains"))
    if isinstance(command, dict):
        entries["allowCommands"] = _string_list(command.get("allow"))
        entries["denyCommands"] = _string_list(command.get("deny"))
    return entries


def write_policy_entries(path, entries):
    """Write the host-side personal policy (policy.jsonc). With no entries the
    commented template is written instead, so the file documents itself."""
    entries = {**empty_policy(), **entries}
    if not any(entries[key] for key in ("allowRead", "allowWrite", "allowedDomains",
                                        "allowCommands", "denyCommands")):
        write_private_file(Path(path), POLICY_TEMPLATE)
        return
    document = {}
    filesystem = {}
    if entries["allowRead"]:
        filesystem["allowRead"] = entries["allowRead"]
    if entries["allowWrite"]:
        filesystem["allowWrite"] = entries["allowWrite"]
    if filesystem:
        document["filesystem"] = filesystem
    if entries["allowedDomains"]:
        document["network"] = {"allowedDomains": entries["allowedDomains"]}
    command = {}
    if entries["denyCommands"]:
        command["deny"] = entries["denyCommands"]
    if entries["allowCommands"]:
        command["allow"] = entries["allowCommands"]
    if command:
        document["command"] = command
    header = ("// Personal access for this project, on this computer. Not shared\n"
              "// with clones. Whole-line // comments are allowed; list items are\n"
              "// comma-separated, and a trailing comma is accepted.\n"
              "// A command in \"command\".\"allow\" overrides a matching one in\n"
              "// \"command\".\"deny\", including the common config's deny list.\n")
    write_private_file(Path(path), header + json.dumps(document, indent=2) + "\n")


def read_shared_domains(project):
    data = _read_json_object(Path(project) / SHARE_DIR / SHARE_FILE)
    if not isinstance(data, dict):
        return []
    return _string_list(data.get("allowedDomains"))


def compose_fence_policy(project, host, share_domains):
    """The effective Fence policy: the personal entries, plus the opt-in shared
    domains, plus the denyWrite rules that protect every policy-feeding file."""
    entries = read_policy_entries(Path(host) / HOST_POLICY_FILE)
    domains = list(entries["allowedDomains"])
    if share_domains:
        for domain in read_shared_domains(project):
            if domain not in domains:
                domains.append(domain)
    filesystem = {"denyWrite": list(DENY_WRITE)}
    if entries["allowRead"]:
        filesystem["allowRead"] = entries["allowRead"]
    if entries["allowWrite"]:
        filesystem["allowWrite"] = entries["allowWrite"]
    document = {"extends": POLICY_BASE, "filesystem": filesystem}
    if domains:
        document["network"] = {"allowedDomains": domains}
    command = {}
    if entries["denyCommands"]:
        command["deny"] = entries["denyCommands"]
    if entries["allowCommands"]:
        command["allow"] = entries["allowCommands"]
    if command:
        document["command"] = command
    return document


def write_fence_settings(host, document, project):
    """Write the generated (host-side) policy and return its path for
    `fence --settings`. Fence accepts JSONC regardless of extension."""
    host = Path(host)
    header = [
        "// Generated by ocdash. Do not edit.",
        f"// Personal settings: {host / HOST_POLICY_FILE}",
        f"// Shared domains (if enabled): {Path(project) / SHARE_DIR / SHARE_FILE}",
    ]
    path = host / HOST_POLICY_GENERATED
    write_private_file(path, "\n".join(header) + "\n"
                       + json.dumps(document, indent=2) + "\n")
    return path


def resolved_policy(settings):
    """`fence config show --settings <settings>` -> the resolved policy, or
    None. Runs on the host, outside the sandbox, so it sees the real config."""
    if not shutil.which("fence"):
        return None
    try:
        proc = subprocess.run(
            ["fence", "config", "show", "--settings", str(settings)],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# Fence reads these paths read-only on its own when defaultDenyRead is on, so
# they are readable even though no config lists them (Fence 0.1.67,
# GetDefaultReadablePaths; the same lists are in examples/fence.jsonc).
# strictDenyRead removes them. denyRead is applied last and wins over any of
# them, which is how a policy hides e.g. /run or /tmp/.X11-unix.
FENCE_SYSTEM_READ_PATHS = ("/bin", "/sbin", "/usr", "/lib", "/lib64", "/etc",
                           "/opt", "/run", "/usr/local", "/nix", "/snap", "/proc",
                           "/sys", "/dev", "/tmp")
FENCE_TOOLING_READ_PATHS = ("~/.nvm", "~/.fnm", "~/.volta", "~/.n", "~/.pyenv",
                            "~/.local/pipx", "~/.rbenv", "~/.rvm", "~/.cargo/bin",
                            "~/.rustup", "~/go/bin", "~/.go", "~/.local/bin",
                            "~/bin", "~/.bun/bin", "~/.deno/bin")

# How a blocked action actually looks from inside. Measured by hand in a running
# sandbox: the point is that a denial does not always announce itself (listing a
# hidden directory looks like an empty one), so an agent that only sees "no such
# file" cannot tell the sandbox from an absent file.
DENIAL_SYMPTOMS = (
    ("read a path that is not allowed", 'fails with "Permission denied"'),
    ("list a directory that is not allowed", "looks like an empty directory and "
     'exits 0 -- no error, so do not read that as "the directory is empty"'),
    ("write outside the write paths", 'fails with "Read-only file system"'),
    ("reach a domain that is not allowed", "fails to resolve or connect; it looks "
     "like a network error, not a message from the sandbox"),
    ("run a denied command", "the command does not run"),
)


def write_enforced_summary(host, resolved):
    """Write an agent-readable note of the resolved policy (requirement 4) and
    return its path. It lives on the host and is exposed read-only to the
    sandbox, so the agent cannot tamper with it (see `server_command`'s
    `expose`).

    The note answers the questions the agent actually has: which way round each
    list goes, what a blocked action looks like, and what the sandbox's own /tmp
    is. It only claims what the resolved policy and Fence's documented defaults
    support, because a wrong reassurance here is worse than a terse one."""
    filesystem = (resolved or {}).get("filesystem") or {}
    network = (resolved or {}).get("network") or {}
    commands = (resolved or {}).get("command") or {}
    lines = ["# Enforced access for this project", "",
             "Generated by ocdash from the resolved Fence policy. Advisory only: "
             "the sandbox, not this file, is the boundary.", ""]
    if resolved:
        deny_read = bool(filesystem.get("defaultDenyRead"))
        strict_read = bool(filesystem.get("strictDenyRead"))
        lines.append("## Filesystem")
        if deny_read:
            lines.append("- Reads are denied by default, so the Read list is the "
                         "whole allowlist.")
        else:
            lines.append("- Reads are open by default: Fence mounts the whole "
                         "filesystem read-only, and only `denyRead` is hidden. "
                         "The Read list names paths that matter, not a limit.")
        for label, key in (("Read", "allowRead"), ("Write", "allowWrite"),
                           ("Read denied", "denyRead"), ("Write denied", "denyWrite")):
            values = _string_list(filesystem.get(key))
            lines.append(f"- {label}: " + (", ".join(values) if values else "(none)"))
        lines.append("- Writes are allowed only under the Write paths; everywhere "
                     "else the filesystem is read-only.")
        if deny_read and not strict_read:
            lines.append("")
            lines.append("Fence also reads its own system and tooling paths, "
                         "though no list names them (Fence 0.1.67): "
                         + ", ".join(FENCE_SYSTEM_READ_PATHS)
                         + "; and under your home directory "
                         + ", ".join(FENCE_TOOLING_READ_PATHS)
                         + ". `strictDenyRead` would turn these off, and Read "
                         "denied is applied last and wins over any of them.")
        elif strict_read:
            lines.append("")
            lines.append("`strictDenyRead` is on, so Fence does not add its own "
                         "readable paths: only the Read list above is readable.")
        lines.append("")
        lines.append("## Network")
        lines.append("- Allowed domains (Fence denies every domain that is not "
                     "here): "
                     + (", ".join(_string_list(network.get("allowedDomains")))
                        or "(none)"))
        lines.append("- Denied domains: "
                     + (", ".join(_string_list(network.get("deniedDomains")))
                        or "(none)"))
        lines.append("")
        lines.append("## Commands")
        allowed = _string_list(commands.get("allow"))
        denied = _string_list(commands.get("deny"))
        if allowed:
            lines.append("- Allowed (overrides a matching deny): " + ", ".join(allowed))
        lines.append("- Denied (explicit): "
                     + (", ".join(denied) if denied else "(none)"))
        if commands.get("useDefaults"):
            lines.append("- Fence also applies its built-in default deny list, which "
                         "is longer than the list above.")
        lines.append("")
        lines.append("## What a denial looks like")
        for action, symptom in DENIAL_SYMPTOMS:
            lines.append(f"- {action}: {symptom}")
        lines.append("")
        lines.append("The sandbox has its own private /tmp: writing there works, "
                     "but it is not the host's /tmp, it starts empty, and the "
                     "files vanish when the sandbox exits. Anything you want to "
                     "keep belongs in the project.")
        lines.append("")
    else:
        lines.extend(["The resolved policy could not be read.", ""])
    path = Path(host) / SNAPSHOT_FILE
    write_private_file(path, "\n".join(lines))
    return path


NOT_WRITABLE_WARNING = ("the Fence base policy does not grant write access to the "
                        "project, so the agent cannot edit it; add "
                        "\"allowWrite\": [\".\"] to the base config")


def project_write_warning(resolved, project):
    """A warning if the resolved policy does not let the agent write the project
    directory, else None. None also when the policy could not be read."""
    if not resolved:
        return None
    allow = (resolved.get("filesystem") or {}).get("allowWrite") or []
    project = Path(project).resolve()
    for raw in allow:
        if not isinstance(raw, str):
            continue
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = project / candidate
        try:
            candidate = candidate.resolve()
        except OSError:
            continue
        if candidate == project or candidate in project.parents:
            return None
    return NOT_WRITABLE_WARNING


def readiness_problems(project, resolved):
    """What stops a project's sandboxed server from starting, as messages.

    ``resolved`` is the parsed ``fence config show --settings`` output, or None
    when the policy could not be resolved. An empty list means the project is
    ready. A project the agent cannot write cannot run: OpenCode keeps its
    database and snapshots under ``<project>/.opencode-local``, so a read-only
    project makes the server fail (see docs/design-notes.md, "Getting started").
    Binaries are checked separately, with ``require_binaries``."""
    path = Path(project)
    if not path.is_dir():
        return [f"the project directory no longer exists: {path}"]
    if resolved is None:
        return ["the project's Fence policy could not be resolved; "
                "use Config > Show resolved rules to see why"]
    warning = project_write_warning(resolved, path)
    return [warning] if warning else []


def _entries_from_document(document):
    filesystem = document.get("filesystem") or {}
    network = document.get("network") or {}
    return {
        "allowRead": _string_list(filesystem.get("allowRead")),
        "allowWrite": _string_list(filesystem.get("allowWrite")),
        "allowedDomains": _string_list(network.get("allowedDomains")),
    }


def read_personal_policy(project):
    """The project's personal entries from the host. Read-only, so it is safe
    to call from a status request."""
    project_id = read_project_id(Path(project) / PRIVATE_NAME)
    if project_id is None:
        return empty_policy()
    return read_policy_entries(host_dir(project_id) / HOST_POLICY_FILE)


def policy_status(project):
    """One of "absent" / "local", for the dashboard's labels."""
    entries = read_personal_policy(project)
    if entries["allowRead"] or entries["allowWrite"] or entries["allowedDomains"]:
        return "local"
    return "absent"


def read_project_metadata(project):
    """The host metadata for a project, read-only ({} if there is no id yet)."""
    project_id = read_project_id(Path(project) / PRIVATE_NAME)
    if project_id is None:
        return {}
    return read_metadata(host_dir(project_id)) or {}


def policy_path(project):
    """The host-side personal policy file for a project, or None."""
    project_id = read_project_id(Path(project) / PRIVATE_NAME)
    if project_id is None:
        return None
    return host_dir(project_id) / HOST_POLICY_FILE


def policy_digest(project):
    """A digest of the effective policy as it would be composed *now*, from the
    source files. The dashboard uses it to tell when a running server's policy
    is stale (its sandbox read an older composed policy). None if it cannot be
    composed."""
    project = Path(project)
    project_id = read_project_id(project / PRIVATE_NAME)
    if project_id is None:
        return None
    host = host_dir(project_id)
    metadata = read_metadata(host) or {}
    try:
        document = compose_fence_policy(project, host, bool(metadata.get("share_domains")))
    except PolicyError:
        return None
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()


def set_policy_text(project, text):
    """Write the personal policy verbatim, after validating it as JSONC. Backs
    the dashboard's in-place editor; equivalent to a hand edit."""
    if not isinstance(text, str):
        raise PolicyError("the policy must be text")
    try:
        data = _parse_jsonc(text)
    except ValueError as exc:
        raise PolicyError(_invalid_json("invalid policy", text, exc))
    if not isinstance(data, dict):
        raise PolicyError("the policy must be a JSON object")
    project = Path(project)
    ensure_private(project)
    _, host = sync_identity(project)
    write_private_file(host / HOST_POLICY_FILE, text.rstrip("\n") + "\n")
    return text


def shared_domains_present(project):
    path = shared_domains_path(project)
    return path.is_file() and not path.is_symlink()


def shared_domains_path(project):
    return Path(project) / SHARE_DIR / SHARE_FILE


def ensure_shared_domains(project):
    """Create the shared-domains file (and its .ocdash directory) from the
    template if it is missing. Returns its path."""
    path = shared_domains_path(project)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SHARED_TEMPLATE)
    return path


def set_shared_text(project, text):
    """Write the shared-domains file verbatim, after validating it as JSONC."""
    if not isinstance(text, str):
        raise PolicyError("the shared domains file must be text")
    try:
        data = _parse_jsonc(text)
    except ValueError as exc:
        raise PolicyError(_invalid_json("invalid shared domains file", text, exc))
    if not isinstance(data, dict):
        raise PolicyError("the shared domains file must be a JSON object")
    path = ensure_shared_domains(project)
    path.write_text(text.rstrip("\n") + "\n")
    return text


def set_share_domains(project, value):
    """Turn the opt-in shared-domains merge on or off for this project."""
    project = Path(project)
    ensure_private(project)
    _, host = sync_identity(project)
    update_metadata(host, share_domains=bool(value))
    return bool(value)


def migrate_project_policy(project, host):
    """Seed the host policy from an existing project fence.json(c), once.

    Runs only when the host policy does not exist yet: an existing project file
    (which Fence discovers normally but which --settings would ignore) is
    imported, and the file is left in place. A project with no such file is
    scaffolded with an empty policy. Returns the source file name, or None.
    """
    path = Path(host) / HOST_POLICY_FILE
    if path.exists():
        return None
    source = None
    for name in LEGACY_POLICY_FILES:
        candidate = Path(project) / name
        if candidate.is_file() and not candidate.is_symlink():
            source = candidate
            break
    if source is None:
        write_policy_entries(path, empty_policy())
        return None
    try:
        entries = read_policy_entries(source)
    except PolicyError:
        entries = empty_policy()
    write_policy_entries(path, entries)
    update_metadata(host, path=str(Path(project).resolve()), migrated_from=source.name)
    return source.name


def write_project_files(project):
    """Compose and write a project's host-side policy and its derived OpenCode
    permissions. Returns the path to pass to `fence --settings`."""
    project = Path(project)
    ensure_private(project)
    _, host = sync_identity(project)
    migrate_project_policy(project, host)
    metadata = read_metadata(host) or {}
    document = compose_fence_policy(project, host, bool(metadata.get("share_domains")))
    settings = write_fence_settings(host, document, project)
    try:
        write_opencode_policy(project, _entries_from_document(document),
                              instructions=[str(host / SNAPSHOT_FILE)])
    except PolicyError:
        # A hand-written opencode.json(c) is left alone; the agent then loses
        # its `instructions` pointer to the snapshot. That is reported as a
        # warning (opencode_snapshot_warning), never as a failed start: the
        # sandbox itself is unaffected.
        pass
    return settings


def prepare_project(project):
    """Write the project files, resolve the policy and refresh the snapshot.

    Returns ``(settings, snapshot, resolved, warning)``: the path for
    `fence --settings`, the host snapshot path (expose it read-only with
    `expose=`), the parsed `fence config show --settings` output (or None if it
    could not be read), and a non-fatal warning when the agent will not be shown
    the snapshot (``opencode_snapshot_warning``), else None."""
    project = Path(project)
    settings = write_project_files(project)
    _, host = sync_identity(project)
    resolved = resolved_policy(settings)
    snapshot = write_enforced_summary(host, resolved)
    return settings, snapshot, resolved, opencode_snapshot_warning(project)


def set_personal_policy(project, allow_read, allow_write, allow_domains,
                        allow_commands=None, deny_commands=None):
    """Replace the host-side personal policy with the given entries."""
    project = Path(project)
    ensure_private(project)
    _, host = sync_identity(project)
    entries = empty_policy()
    _extend(entries, "allowRead", [policy_folder(v) for v in allow_read or []])
    _extend(entries, "allowWrite", [policy_folder(v) for v in allow_write or []])
    _extend(entries, "allowedDomains", [policy_domain(v) for v in allow_domains or []])
    _extend(entries, "allowCommands", [policy_command(v) for v in allow_commands or []])
    _extend(entries, "denyCommands", [policy_command(v) for v in deny_commands or []])
    write_policy_entries(host / HOST_POLICY_FILE, entries)
    return entries


def update_personal_policy(project, allow_read, allow_write, allow_domains,
                           allow_commands=None, deny_commands=None):
    """Add entries to the host-side personal policy, keeping what is there."""
    project = Path(project)
    ensure_private(project)
    _, host = sync_identity(project)
    path = host / HOST_POLICY_FILE
    entries = read_policy_entries(path)
    _extend(entries, "allowRead", [policy_folder(v) for v in allow_read or []])
    _extend(entries, "allowWrite", [policy_folder(v) for v in allow_write or []])
    _extend(entries, "allowedDomains", [policy_domain(v) for v in allow_domains or []])
    _extend(entries, "allowCommands", [policy_command(v) for v in allow_commands or []])
    _extend(entries, "denyCommands", [policy_command(v) for v in deny_commands or []])
    write_policy_entries(path, entries)
    return entries


# OpenCode keeps its own permission layer on top of the sandbox. A folder Fence
# allows is still refused by OpenCode unless its `permissions` agree: the Fence
# plugin only inspects the shell tool, and Fence's own filesystem layer sits
# below OpenCode, so the read/edit tools ask OpenCode first. The project
# therefore also gets an OpenCode policy derived from the same entries:
#
#     read folder  -> external_directory allow
#     write folder -> external_directory allow and edit allow
#     web domain   -> webfetch allow
#
# The `read` action itself is left to the shared config (whose default is
# `* allow`); only the path needs opening here. A shared config that denied
# `read` for everything would need the read allows added.
#
# A project's rules are combined with the shared config's, not substituted for
# them, and they win for the paths they name (verified on OpenCode 2.3.0: the
# shared `external_directory: * deny` loses to a project allow). The file also
# carries an `instructions` entry pointing at the advisory snapshot of the
# resolved policy (the host-side <id>/enforced-policy.md, exposed read-only into
# the sandbox). It is strict JSON so it can be rewritten safely, and OpenCode
# prefers a hand-written `opencode.jsonc` over it -- exactly as Fence prefers
# `fence.jsonc` over `fence.json` -- so its presence means "leave the OpenCode
# config to the user".
OPENCODE_ACTIONS = ("external_directory", "read", "edit", "webfetch")


def _managed_opencode(data):
    """True if `data` is a project OpenCode policy file written by this tool. We
    only rewrite files we recognise, so a hand-written opencode.json survives."""
    if not isinstance(data, dict) or set(data) - {"$schema", "permissions", "instructions"}:
        return False
    if data.get("$schema") != OPENCODE_SCHEMA:
        return False
    permissions = data.get("permissions")
    if not isinstance(permissions, list):
        return False
    for rule in permissions:
        if not isinstance(rule, dict) or set(rule) != {"action", "resource", "effect"}:
            return False
        if rule["action"] not in OPENCODE_ACTIONS:
            return False
        if rule["effect"] not in ("allow", "deny", "ask"):
            return False
        if not isinstance(rule["resource"], str):
            return False
    instructions = data.get("instructions", [])
    if not isinstance(instructions, list) or not all(isinstance(i, str) for i in instructions):
        return False
    return True


def opencode_status(project):
    """One of:
      absent   - no project OpenCode policy file
      local    - our managed opencode.json
      shadowed - an opencode.jsonc exists, which OpenCode prefers over opencode.json
      foreign  - an opencode.json exists that we did not write, or cannot parse
    """
    if (project / OPENCODE_JSONC).exists():
        return "shadowed"
    path = project / OPENCODE_FILE
    if not path.exists():
        return "absent"
    if path.is_symlink():
        return "foreign"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return "foreign"
    return "local" if _managed_opencode(data) else "foreign"


# ocdash tells OpenCode about the advisory snapshot of the resolved policy with
# an `instructions` entry in the derived <project>/opencode.json. It only writes
# that file when it owns it (see write_opencode_policy), so a hand-written
# opencode.jsonc -- or an opencode.json it did not write -- leaves the agent
# without the pointer. The sandbox still confines it; the agent is simply not
# told what the sandbox allows. That is a warning, not a reason to refuse.
OPENCODE_SNAPSHOT_WARNING = (
    "the agent is not shown what its sandbox allows: {name} is not managed by "
    "ocdash, so nothing points OpenCode at the enforced-policy snapshot; add an "
    "\"instructions\" entry for it yourself, or remove {name}")


def opencode_snapshot_warning(project):
    """The warning that the agent is not shown the enforced-policy snapshot, or
    None. A project's own OpenCode config makes ocdash leave that config alone,
    and the snapshot's `instructions` entry lives in it."""
    status = opencode_status(Path(project))
    if status == "shadowed":
        return OPENCODE_SNAPSHOT_WARNING.format(name=OPENCODE_JSONC)
    if status == "foreign":
        return OPENCODE_SNAPSHOT_WARNING.format(name=OPENCODE_FILE)
    return None


def _opencode_folder_rules(folder, write):
    rules = [
        {"action": "external_directory", "resource": folder, "effect": "allow"},
        {"action": "external_directory", "resource": str(Path(folder) / "**"),
         "effect": "allow"},
    ]
    if write:
        # Fence's allowWrite already implies read; OpenCode needs the edit
        # action allowed too, since the shared config leaves it at "ask".
        rules += [
            {"action": "edit", "resource": folder, "effect": "allow"},
            {"action": "edit", "resource": str(Path(folder) / "**"), "effect": "allow"},
        ]
    return rules


def opencode_permissions(entries):
    """The OpenCode permission rules for a project's policy entries."""
    rules = []
    for folder in entries["allowRead"]:
        rules.extend(_opencode_folder_rules(folder, write=False))
    for folder in entries["allowWrite"]:
        rules.extend(_opencode_folder_rules(folder, write=True))
    for domain in entries["allowedDomains"]:
        rules.append({"action": "webfetch", "resource": f"https://{domain}/*",
                      "effect": "allow"})
    return rules


def write_opencode_policy(project, entries, instructions=()):
    """Write (or remove) the project's derived OpenCode policy file. Only ever
    rewrites a file this tool created; a hand-written opencode.jsonc (which
    OpenCode prefers) or opencode.json is left alone."""
    status = opencode_status(project)
    if status == "shadowed":
        raise PolicyError(
            f"{OPENCODE_JSONC} exists in this project and takes precedence over "
            f"{OPENCODE_FILE}; edit that file instead")
    if status == "foreign":
        raise PolicyError(
            f"{OPENCODE_FILE} exists but was not written by this tool; edit it by hand")
    path = project / OPENCODE_FILE
    if path.is_symlink():
        raise PolicyError(f"{path} must not be a symlink")
    rules = opencode_permissions(entries)
    snapshot = [value for value in instructions if isinstance(value, str)]
    if not rules and not snapshot:
        # No extra access: leave no file behind, so OpenCode falls back to the
        # shared config alone.
        if path.exists():
            path.unlink()
        return
    document = {"$schema": OPENCODE_SCHEMA, "permissions": rules}
    if snapshot:
        document["instructions"] = snapshot
    write_private_file(path, json.dumps(document, indent=2) + "\n")


# ------------------------------------------------------------ validation


def policy_folder(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise PolicyError("a folder path is required")
    path = Path(raw.strip()).expanduser()
    if not path.is_absolute():
        raise PolicyError(f"the folder must be absolute (or start with ~): {raw}")
    try:
        path = path.resolve(strict=True)
    except OSError as exc:
        raise PolicyError(f"cannot use folder {raw}: {exc.strerror or exc}")
    if not path.is_dir():
        raise PolicyError(f"not a directory: {path}")
    return str(path)


def policy_domain(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise PolicyError("a domain is required")
    value = raw.strip().lower()
    if value == "*":
        raise PolicyError(
            "refusing the catch-all domain '*'; edit the file by hand if you want it")
    if not DOMAIN_RE.match(value):
        raise PolicyError(f"not a valid domain: {raw}")
    return value


def policy_command(raw):
    """A command prefix for Fence's command deny/allow list, e.g. "git push".

    Fence matches whole command prefixes and normalizes internal whitespace, so
    the value is collapsed the same way; a bare executable and a prefix with
    arguments ("sudo", "git push origin docs") are both valid."""
    if not isinstance(raw, str) or not raw.strip():
        raise PolicyError("a command is required")
    value = " ".join(raw.split())
    if any(ord(ch) < 32 for ch in value):
        raise PolicyError(f"not a valid command: {raw!r}")
    if len(value) > 200:
        raise PolicyError("a command prefix is too long (200 characters max)")
    return value


def _extend(entries, key, values):
    for value in values:
        if value not in entries[key]:
            entries[key].append(value)
