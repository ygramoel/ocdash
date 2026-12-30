"""Host-only end-to-end tests: the real launchers inside the real sandbox.

These need the *real* ``bwrap`` and ``fence``, so they are skipped when the
suite itself runs inside a sandbox (for example inside ocdash). A nested sandbox
cannot be created there: Fence's Landlock layer denies the
``/proc/self/uid_map`` write that a nested user namespace needs, and its seccomp
filter denies ``mount``. Run this file from a normal login shell instead:

    tests/run_smoke.sh

They exercise the real wrapping command ``bwrap --dev-bind / / --tmpfs /tmp
fence ...`` with a stub ``opencode`` placed inside the project, so no model
provider or outbound network is required.
"""

import http.client
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from tests import support  # noqa: F401  (puts the repository root on sys.path)


def _host_sandbox_available():
    if os.environ.get("FENCE_SANDBOX") == "1":
        return False
    if not (shutil.which("bwrap") and shutil.which("fence")
            and shutil.which("socat")):
        return False
    try:
        subprocess.run(["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
                        "/bin/true"], check=True, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


HOST_ONLY = not _host_sandbox_available()
SKIP_REASON = ("needs the real bwrap/fence/socat outside ocdash; skipped when "
               "the suite itself runs in a sandbox")


def _fake_opencode(path):
    """Install the opencode stub as an executable at ``path``."""
    path.write_text((support.STUBS / "opencode").read_text())
    path.chmod(0o755)


def _write_base_policy(config):
    """A minimal Fence base config ($XDG_CONFIG_HOME/fence/fence.json) that lets
    a project be read and written, as a normal setup does. The launchers pass
    the generated policy with --settings and inherit this through
    ``extends: "@base"``."""
    fence = config / "fence"
    fence.mkdir(parents=True, exist_ok=True)
    (fence / "fence.json").write_text(
        json.dumps({"filesystem": {"allowWrite": ["."]}}))


_PRIVATE_TMP = Path("/tmp")


def _outside_tmp(path):
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    return resolved != _PRIVATE_TMP and _PRIVATE_TMP not in resolved.parents


def _cache_base():
    """The XDG cache directory: ``$XDG_CACHE_HOME`` or ``~/.cache``."""
    override = os.environ.get("XDG_CACHE_HOME")
    return override if override else str(Path.home() / ".cache")


def _scratch():
    """A scratch TemporaryDirectory the sandbox can actually see.

    The real command (``bwrap --dev-bind / / --tmpfs /tmp fence ...``) mounts a
    private tmpfs on ``/tmp``, so a fixture created there would be hidden; the
    scratch directory must live elsewhere. Nothing else about the location
    matters: the fixtures Fence needs are bound explicitly -- the project as
    ``.`` (``allowWrite``) and ``shared`` via ``allowRead``.

    Default to the XDG cache directory (``$XDG_CACHE_HOME`` or ``~/.cache``) so
    the suite runs with no configuration and leaves the checkout untouched;
    override with ``OCDASH_SMOKE_TMP``.
    """
    for base in (os.environ.get("OCDASH_SMOKE_TMP"), _cache_base(),
                 str(Path.home()), str(support.REPO_ROOT)):
        if not base or not _outside_tmp(base):
            continue
        try:
            Path(base).mkdir(parents=True, exist_ok=True)
            return tempfile.TemporaryDirectory(prefix="ocdash-smoke-", dir=base)
        except OSError:
            continue
    raise RuntimeError(
        "the smoke tests need a writable scratch directory outside /tmp; set "
        "OCDASH_SMOKE_TMP to one")


def _get(port, secret, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Authorization": "Bearer " + secret})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, json.loads(data or b"{}")


def _post(port, secret, path, payload):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", path, body=json.dumps(payload).encode(), headers={
        "Authorization": "Bearer " + secret, "Content-Type": "application/json"})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, json.loads(data or b"{}")


@unittest.skipIf(HOST_ONLY, SKIP_REASON)
class SmokeTests(unittest.TestCase):
    def test_fence_denies_reads_outside_the_allowed_paths(self):
        with _scratch() as tmp:
            base = Path(tmp)
            project = base / "project"
            project.mkdir()
            (project / "inside.txt").write_text("INSIDE")
            shared = base / "shared"
            (shared / "secret").mkdir(parents=True)
            (shared / "public.txt").write_text("SHARED")
            (shared / "secret" / "token.txt").write_text("TOP-SECRET")
            # A strict policy, like a real project's: deny reads by default,
            # allow the project and `shared` explicitly, then deny `shared/secret`
            # back. denyRead is documented to win over allowRead, so `public.txt`
            # (a positive control, proving the directory really is visible) is
            # readable while `secret/token.txt` is not.
            (project / "fence.json").write_text(json.dumps({
                "filesystem": {
                    "defaultDenyRead": True,
                    "allowRead": [str(shared)],
                    "allowWrite": ["."],
                    "denyRead": [str(shared / "secret")],
                }}))
            result = subprocess.run(
                ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
                 "fence", "--", "bash", "-c",
                 "cat inside.txt; "
                 f"cat {shared}/public.txt; "
                 f"(cat {shared}/secret/token.txt >/dev/null 2>&1 && echo LEAKED "
                 "|| echo BLOCKED)"],
                cwd=project, capture_output=True, text=True, timeout=60)
            self.assertIn("INSIDE", result.stdout, result.stderr)
            self.assertIn("SHARED", result.stdout, result.stderr)
            self.assertIn("BLOCKED", result.stdout, result.stderr)
            self.assertNotIn("LEAKED", result.stdout)
            self.assertNotIn("TOP-SECRET", result.stdout)

    def test_browser_launcher_runs_inside_the_real_sandbox(self):
        with _scratch() as tmp:
            base = Path(tmp)
            project = base / "project"
            project.mkdir()
            bin_dir = project / ".bin"
            bin_dir.mkdir()
            _fake_opencode(bin_dir / "opencode")
            port = support.free_port()
            env = dict(os.environ)
            env["PATH"] = os.pathsep.join([str(bin_dir), env["PATH"]])
            # The launcher passes the generated policy with --settings; the base
            # policy (through "@base") lets the project be read and written.
            config = base / "config"
            _write_base_policy(config)
            env["XDG_CONFIG_HOME"] = str(config)
            launcher = support.Launcher(
                "ocweb.py", ["--init", "--no-browser", "--port", str(port),
                             str(project)], env, cwd=base)
            try:
                self.assertTrue(launcher.wait_for("Server ready", timeout=90),
                                launcher.output())
                status, body = _get(port, "unused", "/api/info")
                self.assertEqual(status, 200)
                self.assertEqual(body, {"app": "opencode"},
                                 "the stub opencode should be what answered")
            finally:
                launcher.stop()

    def test_dashboard_manages_a_real_sandbox(self):
        with _scratch() as tmp:
            base = Path(tmp)
            project = base / "project"
            project.mkdir()
            bin_dir = project / ".bin"
            bin_dir.mkdir()
            _fake_opencode(bin_dir / "opencode")

            _write_base_policy(base / "config")
            config = base / "config" / "ocweb"
            config.mkdir(parents=True)
            port = support.free_port()
            (config / "config.json").write_text(json.dumps(
                {"port": port, "roots": [str(base)]}))
            env = dict(os.environ)
            env["XDG_CONFIG_HOME"] = str(base / "config")
            env["XDG_STATE_HOME"] = str(base / "state")
            env["PATH"] = os.pathsep.join([str(bin_dir), env["PATH"]])

            dash = support.Launcher("ocdash.py", ["--no-browser", "--port",
                                                  str(port)], env, cwd=base)
            try:
                self.assertTrue(dash.wait_for("Dashboard:", timeout=20),
                                dash.output())
                secret = (config / "secret").read_text().strip()
                status, added = _post(port, secret, "/api/projects",
                                      {"path": str(project)})
                self.assertEqual(status, 200, added)
                pid = added["id"]
                status, _ = _post(port, secret, f"/api/projects/{pid}/start", {})
                self.assertEqual(status, 200)

                deadline = time.monotonic() + 90
                info = None
                while time.monotonic() < deadline:
                    _, state = _get(port, secret, "/api/state")
                    info = next(p for p in state["projects"] if p["id"] == pid)
                    if info["state"] in ("running", "failed"):
                        break
                    time.sleep(0.5)
                self.assertEqual(info["state"], "running", info)
                # The project's own port is served by the stub opencode, so a
                # real `opencode` on PATH cannot stand in for a broken fixture.
                _, app_info = _get(info["port"], "unused", "/api/info")
                self.assertEqual(app_info, {"app": "opencode"})
                _post(port, secret, f"/api/projects/{pid}/stop", {})
            finally:
                dash.stop()


if __name__ == "__main__":
    unittest.main()
