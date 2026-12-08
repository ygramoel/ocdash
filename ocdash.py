#!/usr/bin/env python3
"""Dashboard for project-specific OpenCode servers running inside Fence.

Usage: ocdash.py [--port PORT] [--no-browser]

Starts a small web dashboard on 127.0.0.1 (or, if one is already running,
just opens it). From the dashboard you can add, open, stop and remove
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
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PRIVATE_NAME = ".opencode-local"
PORT_FILE = "port"
USERNAME = "opencode"
POLICY_FILE = "fence.json"
POLICY_JSONC = "fence.jsonc"
POLICY_BASE = "@base"
# A hostname, optionally with a leading wildcard label, or a plain label.
DOMAIN_RE = re.compile(
    r"^(?:\*\.)?[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")
DEFAULT_DASHBOARD_PORT = 8750
PROJECT_PORT_RANGE = (10000, 32000)  # below Linux's ephemeral port range
STARTUP_TIMEOUT = 30
MAX_BODY = 64 * 1024
LOG_TAIL_BYTES = 20000


def _xdg(variable, fallback):
    value = os.environ.get(variable)
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config") / "ocweb"
STATE_DIR = _xdg("XDG_STATE_HOME", ".local/state") / "ocweb"
LOG_DIR = STATE_DIR / "logs"


class UserError(Exception):
    """An error whose message is safe to show to the person using the UI."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- helpers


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


def new_port(taken):
    for _ in range(500):
        port = random.randint(*PROJECT_PORT_RANGE)
        if port not in taken and port_free(port):
            return port
    raise UserError("could not find a free port")


def auth_token(password):
    """Base64 of "user:password", as expected by OpenCode's ?auth_token=."""
    return base64.b64encode(f"{USERNAME}:{password}".encode()).decode()


def login_url(port, password):
    # Always 127.0.0.1 (never "localhost"): browser storage is per origin.
    token = urllib.parse.quote(auth_token(password), safe="")
    return f"http://127.0.0.1:{port}/?auth_token={token}"


def answering(port, password):
    """True once the HTTP server itself responds, not just the TCP port."""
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
    """Resolve the server's own location, which registers its project."""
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
    """The port saved by ocweb.py for this project, or None."""
    path = private / PORT_FILE
    if path.is_symlink():
        return None
    try:
        value = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return value if 1 <= value <= 65535 else None


def ensure_private(project):
    """Create the project's private OpenCode storage, refusing symlinks."""
    private = project / PRIVATE_NAME
    if private.is_symlink():
        raise UserError(f"private storage must not be a symlink: {private}")
    if private.exists() and not private.is_dir():
        raise UserError(f"private storage is not a directory: {private}")
    private.mkdir(mode=0o700, exist_ok=True)
    for name in ("data", "state", "cache"):
        folder = private / name
        if folder.is_symlink():
            raise UserError(f"private storage subdirectory must not be a symlink: {folder}")
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("npm-cache", "npm-logs"):
        folder = private / name
        if folder.is_symlink():
            raise UserError(f"private storage subdirectory must not be a symlink: {folder}")
        folder.mkdir(exist_ok=True, mode=0o700)
    # Keep Git (including OpenCode's snapshot repository, which lives inside
    # this folder and snapshots the project's work tree) away from this
    # folder. Otherwise every snapshot captures the snapshot store itself.
    try:
        with open(private / ".gitignore", "x") as handle:
            handle.write("*\n")
    except FileExistsError:
        pass
    except OSError as exc:
        raise UserError(f"cannot write {private / '.gitignore'}: {exc.strerror or exc}")
    return private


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


def write_private_file(path, text):
    """Atomically write a file readable only by the current user."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.replace(tmp, path)


def project_id(path):
    return hashlib.sha256(path.encode()).hexdigest()[:12]


def empty_policy():
    return {"allowRead": [], "allowWrite": [], "allowedDomains": []}


def _policy_string_list(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _managed_policy(data):
    """True if `data` is a project policy file written by this program. We only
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
    entries["allowRead"] = _policy_string_list(filesystem.get("allowRead"))
    entries["allowWrite"] = _policy_string_list(filesystem.get("allowWrite"))
    entries["allowedDomains"] = _policy_string_list(network.get("allowedDomains"))
    return "local", entries


def write_policy(project, entries):
    status, _ = read_policy(project)
    if status == "shadowed":
        raise UserError(
            f"{POLICY_JSONC} exists in this project and takes precedence over "
            f"{POLICY_FILE}; edit that file instead")
    if status == "foreign":
        raise UserError(
            f"{POLICY_FILE} exists but was not written by this dashboard; edit it by hand")
    path = project / POLICY_FILE
    if path.is_symlink():
        raise UserError(f"{path} must not be a symlink")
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
        raise UserError("a folder path is required")
    path = Path(raw.strip()).expanduser()
    if not path.is_absolute():
        raise UserError(f"the folder must be absolute (or start with ~): {raw}")
    try:
        path = path.resolve(strict=True)
    except OSError as exc:
        raise UserError(f"cannot use folder {raw}: {exc.strerror or exc}")
    if not path.is_dir():
        raise UserError(f"not a directory: {path}")
    return str(path)


def policy_domain(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise UserError("a domain is required")
    value = raw.strip().lower()
    if value == "*":
        raise UserError(
            "refusing the catch-all domain '*'; edit the file by hand if you want it")
    if not DOMAIN_RE.match(value):
        raise UserError(f"not a valid domain: {raw}")
    return value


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
        write_private_file(path, json.dumps(config, indent=2) + "\n")
        print(f"Wrote default configuration: {path}", flush=True)
    port = port_override or config.get("port", DEFAULT_DASHBOARD_PORT)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise SystemExit(f"Invalid port in {path}")
    roots = []
    for raw in config.get("roots") or []:
        try:
            root = Path(raw).expanduser().resolve(strict=True)
        except (OSError, TypeError):
            print(f"Warning: ignoring root that does not exist: {raw}", file=sys.stderr)
            continue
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
        write_private_file(path, value + "\n")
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
        write_private_file(self.path, json.dumps(self.projects, indent=2) + "\n")

    def add(self, project):
        with self.lock:
            self.projects.append(project)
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
        self.stopping = False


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
        return {
            "id": project["id"],
            "name": path.name or str(path),
            "path": project["path"],
            "port": project["port"],
            "exists": path.is_dir(),
            "state": state,
            "error": error,
        }

    def start(self, project):
        with self.lock:
            run = self.runs.get(project["id"])
            if run and run.state in ("starting", "running"):
                return
            path = Path(project["path"])
            if not path.is_dir():
                raise UserError(f"project directory no longer exists: {path}")
            for binary in ("bwrap", "fence", "opencode"):
                if not shutil.which(binary):
                    raise UserError(f"{binary} not found in PATH")
            private = ensure_private(path)
            port = project["port"]
            if listening(port):
                raise UserError(
                    f"port {port} is already in use (a leftover server of this project?)")
            password = secrets.token_hex(24)
            env = os.environ.copy()
            env.update({
                "XDG_DATA_HOME": str(private / "data"),
                "XDG_STATE_HOME": str(private / "state"),
                "XDG_CACHE_HOME": str(private / "cache"),
                # npm (used for OpenCode plugins) keeps its cache and logs
                # inside the project instead of the shared ~/.npm. npm reads
                # these variables in either case; both are set to be safe.
                "npm_config_cache": str(private / "npm-cache"),
                "NPM_CONFIG_CACHE": str(private / "npm-cache"),
                "npm_config_logs_dir": str(private / "npm-logs"),
                "NPM_CONFIG_LOGS_DIR": str(private / "npm-logs"),
                "OPENCODE_SERVER_USERNAME": USERNAME,
                "OPENCODE_PASSWORD": password,
            })
            # No generated Fence configuration: Fence discovers its own
            # policy, using the project as the working directory, and fails
            # if there is none. OpenCode is never started without Fence.
            #
            # With `fence -p`, Fence mounts the host's real /tmp into the
            # sandbox, exposing its files and unix sockets (X11, other
            # sandboxes' sockets, ...). The outer bwrap gives Fence an empty,
            # private /tmp instead, whatever Fence does with it. Do not add
            # --die-with-parent here: servers are started from short-lived
            # request threads, and the signal is tied to the forking thread.
            cmd = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
                   "fence", "-p", str(port), "--", "opencode", "serve",
                   "--hostname", "127.0.0.1", "--port", str(port)]
            LOG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                with open(LOG_DIR / f"{project['id']}.log", "wb") as log:
                    proc = subprocess.Popen(
                        cmd, cwd=path, env=env, stdin=subprocess.DEVNULL,
                        stdout=log, stderr=subprocess.STDOUT,
                        start_new_session=True)
            except OSError as exc:
                raise UserError(f"could not start Fence: {exc}")
            run = Run(proc, password)
            self.runs[project["id"]] = run
        threading.Thread(target=self._watch, args=(project, run), daemon=True).start()

    def _watch(self, project, run):
        port, password = project["port"], run.password
        deadline = time.monotonic() + STARTUP_TIMEOUT
        ready = False
        while time.monotonic() < deadline and run.proc.poll() is None:
            if run.stopping:
                break
            if listening(port) and answering(port, password):
                ready = True
                break
            time.sleep(0.2)
        if ready:
            register_project(port, password)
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
                run.error = run.error or f"server exited with code {code}"

    def access(self, project):
        """Login link and credentials of a running server (current run only)."""
        with self.lock:
            run = self.runs.get(project["id"])
            if not run or run.state != "running":
                raise UserError("the server is not running")
            return {
                "url": login_url(project["port"], run.password),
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


# ------------------------------------------------------------ application


class App:
    def __init__(self, config, secret):
        self.port = config["port"]
        self.roots = config["roots"]
        self.secret = secret
        self.allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.store = Store(CONFIG_DIR / "projects.json")
        self.manager = Manager()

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
            info["policy"] = read_policy(Path(project["path"]))[0]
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
            private = ensure_private(path)
            # Keep the port an earlier ocweb.py run saved, so the browser
            # origin (and the browser's list of used projects) stays the same.
            port = stored_port(private)
            if port is None or port in taken or not port_free(port):
                port = new_port(taken)
            if stored_port(private) != port and not (private / PORT_FILE).is_symlink():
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
            if private.is_dir():
                shutil.rmtree(private)
        self.store.remove(pid)
        return {}

    def log_tail(self, pid):
        self.find(pid)
        try:
            with open(LOG_DIR / f"{pid}.log", "rb") as log:
                log.seek(0, os.SEEK_END)
                log.seek(max(0, log.tell() - LOG_TAIL_BYTES))
                return {"log": log.read().decode("utf-8", "replace")}
        except OSError:
            return {"log": ""}

    def policy(self, pid):
        project = self.find(pid)
        status, entries = read_policy(Path(project["path"]))
        return {
            "status": status,
            "allow_read": entries["allowRead"],
            "allow_write": entries["allowWrite"],
            "allow_domains": entries["allowedDomains"],
        }

    def set_policy(self, pid, body):
        project = self.find(pid)
        entries = empty_policy()
        for item in body.get("allow_read") or []:
            value = policy_folder(item)
            if value not in entries["allowRead"]:
                entries["allowRead"].append(value)
        for item in body.get("allow_write") or []:
            value = policy_folder(item)
            if value not in entries["allowWrite"]:
                entries["allowWrite"].append(value)
        for item in body.get("allow_domains") or []:
            value = policy_domain(item)
            if value not in entries["allowedDomains"]:
                entries["allowedDomains"].append(value)
        write_policy(Path(project["path"]), entries)
        return self.policy(pid)

    def resolved_policy(self, pid):
        """Run `fence config show` in the project directory and return the
        resolved policy. Runs outside the sandbox, so it sees the real config."""
        project = self.find(pid)
        if not shutil.which("fence"):
            raise UserError("fence not found in PATH")
        try:
            proc = subprocess.run(["fence", "config", "show"], cwd=project["path"],
                                  capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            raise UserError(f"could not run fence: {exc}")
        result = {"chain": (proc.stderr or "").strip()}
        if proc.returncode != 0:
            result["error"] = (proc.stderr or "fence config show failed").strip()
            return result
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            result["error"] = "could not parse the output of 'fence config show'"
            return result
        result["filesystem"] = data.get("filesystem", {})
        result["network"] = data.get("network", {})
        return result


# ------------------------------------------------------------ HTTP layer

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
HTML_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

PROJECT_ACTION = re.compile(
    r"/api/projects/([0-9a-f]{12})/(policy/resolved|policy|login|log|start|stop|remove)")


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
                if path == "/api/ping":
                    return self._json(200, {"app": "ocweb-dashboard"})
            if not path.startswith("/api/"):
                raise UserError("not found", 404)
            if not self._authorized():
                raise UserError("unauthorized", 401)
            body = self._read_json() if method == "POST" else {}
            query = urllib.parse.parse_qs(parsed.query)
            self._json(200, self._route(app, method, path, query, body))
        except UserError as exc:
            self._json(exc.status, {"error": str(exc)})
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
            get_only = ("login", "log", "policy/resolved")
            post_only = ("start", "stop", "remove")
            if (action in get_only and method != "GET") or \
                    (action in post_only and method != "POST"):
                raise UserError("not found", 404)
            if action == "policy":
                return app.policy(pid) if method == "GET" else app.set_policy(pid, body)
            if action == "policy/resolved":
                return app.resolved_policy(pid)
            project = app.find(pid)
            if action == "login":
                return app.manager.access(project)
            if action == "log":
                return app.log_tail(pid)
            if action == "start":
                app.manager.start(project)
                return app.manager.info(project)
            if action == "stop":
                app.manager.stop(project)
                return app.manager.info(project)
            if action == "remove":
                return app.remove_project(pid, bool(body.get("delete_data")))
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
.actions{display:flex;gap:.4rem;flex-wrap:wrap}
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
pre{max-height:50vh;overflow:auto;background:var(--bg);border:1px solid var(--line);padding:.6rem;border-radius:6px;white-space:pre-wrap;overflow-wrap:anywhere;font-size:.8rem}
.pol-group{margin:.8rem 0}
.pol-head{font-weight:600;margin-bottom:.3rem}
.pol-list{display:grid;gap:.25rem}
.pol-item{display:flex;justify-content:space-between;align-items:center;gap:.5rem;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:.25rem .5rem}
.pol-item span{overflow-wrap:anywhere;font-size:.9rem;min-width:0}
.pol-warn{border:1px solid var(--bad);color:var(--bad);border-radius:8px;padding:.5rem .7rem;margin:.5rem 0;font-size:.9rem}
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

<dialog id="policy">
  <div class="crumb" id="pol-title"></div>
  <p class="empty">Extra access for this project, on top of your shared Fence config. Changes take effect when the project's server is restarted: use Stop, then Open. The file fence.json holds personal paths, so add it to .gitignore if the project is shared.</p>
  <div id="pol-warn" class="pol-warn" hidden></div>

  <div class="pol-group">
    <div class="pol-head">Read folders</div>
    <div class="pol-list" id="pol-read"></div>
    <div class="row">
      <input type="text" id="pol-read-in" placeholder="/absolute/path or ~/path">
      <button id="pol-read-add">Add</button>
    </div>
  </div>

  <div class="pol-group">
    <div class="pol-head">Write folders</div>
    <div class="pol-list" id="pol-write"></div>
    <div class="row">
      <input type="text" id="pol-write-in" placeholder="/absolute/path or ~/path">
      <button id="pol-write-add">Add</button>
    </div>
  </div>

  <div class="pol-group">
    <div class="pol-head">Web domains</div>
    <div class="pol-list" id="pol-domains"></div>
    <div class="row">
      <input type="text" id="pol-domain-in" placeholder="example.com or *.example.com">
      <button id="pol-domain-add">Add</button>
    </div>
  </div>

  <div class="err" id="pol-err"></div>
  <pre id="pol-resolved" hidden></pre>
  <div class="foot">
    <button id="pol-close">Close</button>
    <button id="pol-verify">Verify</button>
    <button id="pol-save" class="primary">Save</button>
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
function render(state) {
  const text = JSON.stringify(state);
  if (text === lastState) return;
  lastState = text;
  const list = $("list");
  list.replaceChildren();
  $("empty").hidden = state.projects.length > 0;
  for (const p of state.projects) {
    const polNote = p.policy === "shadowed" ? " · config: fence.jsonc"
      : p.policy === "foreign" ? " · config: unmanaged fence.json"
      : p.policy === "local" ? " · custom config"
      : "";
    const label = (!p.exists ? "missing: directory not found"
      : p.state === "failed" ? "failed: " + (p.error || "unknown error")
      : p.state === "running" ? "running on port " + p.port
      : p.state) + polNote;
    const cls = !p.exists ? "missing" : p.state;
    const active = p.state === "starting" || p.state === "running";
    list.append(el("li", {},
      el("div", { class: "info" },
        el("div", { class: "name" }, p.name),
        el("div", { class: "path" }, p.path),
        el("div", { class: "state " + cls }, label)),
      el("div", { class: "actions" },
        el("a", { class: "btn primary", href: "/open/" + p.id, target: "_blank", rel: "noopener", title: "Open the project in a new tab, starting its server if it is not running" }, "Open"),
        el("button", { disabled: !active, onclick: () => act(() => api("/api/projects/" + p.id + "/stop", {})) }, "Stop"),
        el("button", { disabled: p.state !== "running", onclick: () => showAccess(p) }, "Access"),
        el("button", { onclick: () => showPolicy(p) }, "Config"),
        el("button", { onclick: () => showLog(p) }, "Log"),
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

let current = null;
async function browse(path) {
  $("pk-err").textContent = "";
  try {
    const d = await api("/api/browse?path=" + encodeURIComponent(path || ""));
    current = d.path;
    $("pk-path").textContent = d.path || "Choose a location";
    $("pk-use").disabled = !d.path;
    $("pk-mk").disabled = !d.path;
    const box = $("pk-list");
    box.replaceChildren();
    if (d.parent !== null) box.append(el("button", { onclick: () => browse(d.parent) }, "↑ .."));
    for (const entry of d.entries) box.append(el("button", { onclick: () => browse(entry.path) }, "📁 " + entry.name));
    if (!d.entries.length) box.append(el("div", { class: "empty" }, "No subfolders."));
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

let polId = null;
let polData = { allow_read: [], allow_write: [], allow_domains: [] };
let polEditable = true;

function polRender() {
  for (const [boxId, key] of [["pol-read", "allow_read"], ["pol-write", "allow_write"], ["pol-domains", "allow_domains"]]) {
    const box = $(boxId);
    box.replaceChildren();
    polData[key].forEach((value, index) => {
      box.append(el("div", { class: "pol-item" },
        el("span", {}, value),
        el("button", { disabled: !polEditable, onclick: () => { polData[key].splice(index, 1); polRender(); } }, "Remove")));
    });
    if (!polData[key].length) box.append(el("div", { class: "empty" }, "none"));
  }
}

function polAdd(inputId, key) {
  const input = $(inputId);
  const value = input.value.trim();
  if (!value) return;
  if (!polData[key].includes(value)) polData[key].push(value);
  input.value = "";
  polRender();
}

for (const [inputId, key] of [["pol-read-in", "allow_read"], ["pol-write-in", "allow_write"], ["pol-domain-in", "allow_domains"]]) {
  $(inputId).addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); polAdd(inputId, key); } });
}
$("pol-read-add").onclick = () => polAdd("pol-read-in", "allow_read");
$("pol-write-add").onclick = () => polAdd("pol-write-in", "allow_write");
$("pol-domain-add").onclick = () => polAdd("pol-domain-in", "allow_domains");
$("pol-close").onclick = () => $("policy").close();

async function showPolicy(p) {
  try {
    const d = await api("/api/projects/" + p.id + "/policy");
    polId = p.id;
    polData = { allow_read: d.allow_read || [], allow_write: d.allow_write || [], allow_domains: d.allow_domains || [] };
    polEditable = d.status === "absent" || d.status === "local";
    $("pol-title").textContent = p.name + " – project config";
    const warn = $("pol-warn");
    if (d.status === "shadowed") {
      warn.hidden = false;
      warn.textContent = "This project has a fence.jsonc, which Fence prefers over fence.json. Edit that file by hand; anything saved here would be ignored.";
    } else if (d.status === "foreign") {
      warn.hidden = false;
      warn.textContent = "This project has a fence.json that this dashboard did not create. It is left untouched; edit it by hand.";
    } else {
      warn.hidden = true;
    }
    for (const id of ["pol-read-in", "pol-write-in", "pol-domain-in"]) $(id).value = "";
    $("pol-err").textContent = "";
    $("pol-resolved").hidden = true;
    $("pol-save").disabled = !polEditable;
    polRender();
    $("policy").showModal();
  } catch (e) { banner(e.message); }
}

$("pol-save").onclick = async () => {
  $("pol-err").textContent = "";
  try {
    const d = await api("/api/projects/" + polId + "/policy", polData);
    polData = { allow_read: d.allow_read, allow_write: d.allow_write, allow_domains: d.allow_domains };
    polRender();
    $("pol-err").textContent = "Saved. To apply: if the server is running, Stop it, then Open the project.";
  } catch (e) { $("pol-err").textContent = e.message; }
};

$("pol-verify").onclick = async () => {
  const box = $("pol-resolved");
  box.hidden = false;
  box.textContent = "Running fence config show…";
  try {
    const d = await api("/api/projects/" + polId + "/policy/resolved");
    if (d.error) { box.textContent = d.error; return; }
    const parts = [];
    if (d.chain) parts.push(d.chain, "");
    parts.push("filesystem: " + JSON.stringify(d.filesystem, null, 2));
    parts.push("network: " + JSON.stringify(d.network, null, 2));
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
</style>
</head>
<body>
<main>
<p id="msg">Starting project…</p>
<p><a href="/">Back to the dashboard</a></p>
</main>
<script>
"use strict";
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
  try {
    await api("/api/projects/" + id + "/start", {});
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
        return;
      }
      say("Starting " + p.name + "…");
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
    args = parser.parse_args()

    config = load_config(args.port)
    secret = load_secret()
    port = config["port"]
    url = f"http://127.0.0.1:{port}/#t={secret}"

    def show():
        if args.no_browser:
            print(f"Dashboard link (contains the access token): {url}", flush=True)
        else:
            webbrowser.open(url)

    if listening(port):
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
