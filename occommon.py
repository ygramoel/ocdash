#!/usr/bin/env python3
"""Shared building blocks for the OpenCode/Fence launchers.

Used by ocweb.py and octui.py (and, in time, ocdash.py). Nothing here talks to
the user directly: it creates per-project storage, builds the Fence environment
and sandbox command, and manages the project-local Fence policy.
"""

import base64
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PRIVATE_NAME = ".opencode-local"
PORT_FILE = "port"
LOCK_FILE = "lock"
USERNAME = "opencode"
POLICY_FILE = "fence.json"
POLICY_JSONC = "fence.jsonc"
POLICY_BASE = "@base"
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


def ensure_private(project):
    """Create and return <project>/.opencode-local, refusing symlinks.

    Also keeps Git (including OpenCode's snapshot repository, which lives inside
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


# --------------------------------------------------------------------- lock


# One project's OpenCode data (sessions, snapshots, the SQLite database) may
# only be used by one server/TUI at a time. The lock is an advisory flock(2) on
# <private>/lock: the kernel releases it when the last holder exits, so there is
# no stale-lock case to detect or override. The launcher passes the fd to the
# sandbox as `bwrap --sync-fd`, so the lock lives exactly as long as the
# sandboxed process (even if the launcher is killed and the server is orphaned).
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
    """An acquired lock; keep it (and its fd, inherited by the sandbox) alive
    for as long as the project is open, then release()."""

    def __init__(self, path, fd, info):
        self.path = path
        self.fd = fd
        self.info = info

    def sandbox_fd(self):
        """The fd to pass to `bwrap --sync-fd`, so the sandbox holds the lock.
        Clearing close-on-exec lets it survive octui.py's exec into bwrap."""
        os.set_inheritable(self.fd, True)
        return self.fd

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


# The outer bwrap gives Fence an empty, private /tmp. With `fence -p`, Fence
# would otherwise mount the host's real /tmp into the sandbox (see the design
# notes); keep the wrapper for the TUI too, for consistency and defence in
# depth. Do not remove it. `sync_fd` is the project lock's fd: bwrap keeps it
# open for the sandbox's lifetime, holding the lock for exactly that long.
def sandbox_prefix(sync_fd=None):
    cmd = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp"]
    if sync_fd is not None:
        cmd += ["--sync-fd", str(sync_fd)]
    return cmd


def sandbox_env(private, password=None):
    """Environment for an OpenCode process running inside Fence for `private`."""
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
    })
    if password is not None:
        env["OPENCODE_SERVER_USERNAME"] = USERNAME
        env["OPENCODE_PASSWORD"] = password
    return env


def server_command(port, sync_fd=None):
    return sandbox_prefix(sync_fd) + [
        "fence", "-p", str(port), "--", "opencode", "serve",
        "--hostname", "127.0.0.1", "--port", str(port),
    ]


def tui_command(sync_fd=None):
    # --standalone runs the TUI with a private server, so one terminal is one
    # project: no shared background service, no per-user session database.
    return sandbox_prefix(sync_fd) + ["fence", "--", "opencode", "--standalone"]


# ------------------------------------------------------------------- policy


def empty_policy():
    return {"allowRead": [], "allowWrite": [], "allowedDomains": []}


def _string_list(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _managed_policy(data):
    """True if `data` is a project policy file written by this tool. We only
    rewrite files we recognise, so a hand-written fence.json is never lost."""
    if not isinstance(data, dict) or data.get("extends") != POLICY_BASE:
        return False
    if set(data) - {"extends", "filesystem", "network"}:
        return False
    filesystem = data.get("filesystem", {})
    if not isinstance(filesystem, dict) or set(filesystem) - {"allowRead", "allowWrite"}:
        return False
    network = data.get("network", {})
    if not isinstance(network, dict) or set(network) - {"allowedDomains"}:
        return False
    return True


def read_policy(project):
    """Return (status, entries). Status is one of:
      absent   - no project policy file
      local    - our managed fence.json
      shadowed - a fence.jsonc exists, which Fence prefers over fence.json
      foreign  - a fence.json exists that we did not write, or cannot parse
    """
    entries = empty_policy()
    if (project / POLICY_JSONC).exists():
        return "shadowed", entries
    path = project / POLICY_FILE
    if not path.exists():
        return "absent", entries
    if path.is_symlink():
        return "foreign", entries
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return "foreign", entries
    if not _managed_policy(data):
        return "foreign", entries
    filesystem = data.get("filesystem", {})
    network = data.get("network", {})
    entries["allowRead"] = _string_list(filesystem.get("allowRead"))
    entries["allowWrite"] = _string_list(filesystem.get("allowWrite"))
    entries["allowedDomains"] = _string_list(network.get("allowedDomains"))
    return "local", entries


def write_policy(project, entries):
    status, _ = read_policy(project)
    if status == "shadowed":
        raise PolicyError(
            f"{POLICY_JSONC} exists in this project and takes precedence over "
            f"{POLICY_FILE}; edit that file instead")
    if status == "foreign":
        raise PolicyError(
            f"{POLICY_FILE} exists but was not written by this tool; edit it by hand")
    path = project / POLICY_FILE
    if path.is_symlink():
        raise PolicyError(f"{path} must not be a symlink")
    document = {"extends": POLICY_BASE}
    filesystem = {}
    if entries["allowRead"]:
        filesystem["allowRead"] = entries["allowRead"]
    if entries["allowWrite"]:
        filesystem["allowWrite"] = entries["allowWrite"]
    if filesystem:
        document["filesystem"] = filesystem
    if entries["allowedDomains"]:
        document["network"] = {"allowedDomains": entries["allowedDomains"]}
    write_private_file(path, json.dumps(document, indent=2) + "\n")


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


def _extend(entries, key, values):
    for value in values:
        if value not in entries[key]:
            entries[key].append(value)


def update_policy(project, allow_read, allow_write, allow_domains):
    """Add entries to the project's managed policy file, keeping what is there.
    Returns the entries afterwards."""
    status, entries = read_policy(project)
    if status == "shadowed":
        raise PolicyError(
            f"{POLICY_JSONC} exists in this project and takes precedence over "
            f"{POLICY_FILE}; edit that file instead")
    if status == "foreign":
        raise PolicyError(
            f"{POLICY_FILE} exists but was not written by this tool; edit it by hand")
    _extend(entries, "allowRead", [policy_folder(v) for v in allow_read or []])
    _extend(entries, "allowWrite", [policy_folder(v) for v in allow_write or []])
    _extend(entries, "allowedDomains", [policy_domain(v) for v in allow_domains or []])
    write_policy(project, entries)
    return entries
