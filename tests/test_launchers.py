"""Launcher tests that use the stub sandbox tools in ``tests/stubs``.

``bwrap``/``fence``/``opencode``/``socat`` are shadowed by stubs placed first
on PATH, so the real launchers run their whole code path (argument handling,
storage, lock, readiness poll) without creating a real sandbox. This is what
makes it possible to exercise ``ocweb.py`` and ``octui.py`` from inside an
ocdash sandbox, where a nested sandbox cannot be created.
"""

import json
import re
import socket
import tempfile
import unittest
from pathlib import Path

from tests import support  # noqa: F401  (puts the repository root on sys.path)
import occommon


class LauncherCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        self.log = self.base / "stub.log"
        self.env = support.stub_path_env()
        self.env[support.STUB_LOG_VAR] = str(self.log)
        # Keep the host-side project config out of the real ~/.config.
        self.env["XDG_CONFIG_HOME"] = str(self.base / "config")

    def tearDown(self):
        self.tmp.cleanup()

    def launcher(self, script, args):
        return support.Launcher(script, args, self.env, cwd=self.base)

    def stub_entries(self, kind):
        return support.Recorder(self.log).of_kind(kind)


class ServerLauncherTests(LauncherCase):
    def test_builds_the_documented_command(self):
        port = support.free_port()
        proc = self.launcher("ocweb.py", ["--init", "--no-browser", "--port",
                                          str(port), str(self.project)])
        try:
            self.assertTrue(proc.wait_for("Server ready", timeout=30),
                            proc.output())
        finally:
            proc.stop()
        output = proc.output()
        self.assertIn("Starting: bwrap --dev-bind / / --tmpfs /tmp --sync-fd ",
                      output)
        self.assertIn("fence --expose-host-path ", output)
        self.assertIn("--settings ", output)
        self.assertIn(f"-p {port} -- opencode serve "
                      f"--hostname 127.0.0.1 --port {port}", output)

        entry = self.stub_entries("bwrap")[-1]
        argv = entry["argv"]
        self.assertEqual(argv[:5], ["--dev-bind", "/", "/", "--tmpfs", "/tmp"])
        self.assertEqual(argv[5], "--sync-fd")
        # fence exposes the host snapshot read-only, then --settings points at
        # the host-side generated policy.
        self.assertEqual(argv[7], "fence")
        self.assertEqual(argv[8], "--expose-host-path")
        self.assertTrue(argv[9].endswith("enforced-policy.md"))
        self.assertEqual(argv[10], "--settings")
        self.assertTrue(argv[11].endswith("fence.jsonc"))
        self.assertEqual(argv[12:], ["-p", str(port), "--", "opencode", "serve",
                                     "--hostname", "127.0.0.1", "--port", str(port)])
        self.assertEqual(entry["env"]["XDG_DATA_HOME"],
                         str(self.project / ".opencode-local" / "data"))
        self.assertEqual(entry["cwd"], str(self.project))
        # An explicit --port is not saved as the project's stable port.
        self.assertFalse((self.project / ".opencode-local" / "port").exists())

    def test_first_run_saves_the_chosen_port(self):
        proc = self.launcher("ocweb.py", ["--init", "--no-browser", str(self.project)])
        try:
            self.assertTrue(proc.wait_for("Server ready", timeout=30),
                            proc.output())
            match = re.search(r"Server ready: http://127\.0\.0\.1:(\d+)",
                              proc.output())
            self.assertIsNotNone(match, proc.output())
            port = int(match.group(1))
        finally:
            proc.stop()
        saved = (self.project / ".opencode-local" / "port").read_text().strip()
        self.assertEqual(saved, str(port))

    def test_uninitialized_project_needs_init(self):
        proc = self.launcher("ocweb.py", ["--no-browser", str(self.project)])
        self.assertNotEqual(proc.wait(timeout=15), 0)
        self.assertIn("uninitialized", proc.output())

    def test_port_already_in_use_is_refused(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            proc = self.launcher("ocweb.py", ["--init", "--no-browser", "--port",
                                              str(port), str(self.project)])
            self.assertNotEqual(proc.wait(timeout=15), 0)
        self.assertIn("already in use", proc.output())

    def test_a_second_instance_reports_the_lock(self):
        port = support.free_port()
        first = self.launcher("ocweb.py", ["--init", "--no-browser", "--port",
                                           str(port), str(self.project)])
        try:
            self.assertTrue(first.wait_for("Server ready", timeout=30),
                            first.output())
            second = self.launcher("ocweb.py", ["--no-browser", "--port",
                                                str(support.free_port()),
                                                str(self.project)])
            self.assertNotEqual(second.wait(timeout=15), 0)
            self.assertIn("already open", second.output())
        finally:
            first.stop()

    def test_policy_flags_update_the_host_policy(self):
        shared = self.base / "shared"
        shared.mkdir()
        port = support.free_port()
        proc = self.launcher("ocweb.py", ["--init", "--no-browser", "--port",
                                          str(port), "--allow-read", str(shared),
                                          "--allow-domain", "example.com",
                                          "--allow-command", "git push origin docs",
                                          "--deny-command", "npm publish",
                                          str(self.project)])
        try:
            self.assertTrue(proc.wait_for("Server ready", timeout=30),
                            proc.output())
        finally:
            proc.stop()
        project_id = occommon.read_project_id(self.project / ".opencode-local")
        self.assertTrue(project_id)
        host = self.base / "config" / occommon.HOST_CONFIG_NAME / "projects" / project_id
        entries = occommon.read_policy_entries(host / occommon.HOST_POLICY_FILE)
        self.assertEqual(entries["allowRead"], [str(shared.resolve())])
        self.assertEqual(entries["allowedDomains"], ["example.com"])
        self.assertEqual(entries["allowCommands"], ["git push origin docs"])
        self.assertEqual(entries["denyCommands"], ["npm publish"])
        # The generated policy (used with --settings) carries them plus denyWrite.
        text = (host / "fence.jsonc").read_text()
        generated = json.loads(text.split("\n", 3)[3])
        self.assertEqual(generated["extends"], "@base")
        self.assertEqual(generated["filesystem"]["allowRead"], [str(shared.resolve())])
        self.assertIn("fence.json", generated["filesystem"]["denyWrite"])
        self.assertEqual(generated["command"]["allow"], ["git push origin docs"])
        self.assertEqual(generated["command"]["deny"], ["npm publish"])
        # The same entries are mirrored into OpenCode's own permission layer,
        # together with the advisory snapshot instruction.
        opencode = json.loads((self.project / "opencode.json").read_text())
        resources = {rule["resource"] for rule in opencode["permissions"]}
        self.assertIn(str(shared.resolve()), resources)
        self.assertIn("https://example.com/*", resources)
        self.assertTrue(opencode["instructions"][0].endswith("enforced-policy.md"))


class TuiLauncherTests(LauncherCase):
    def test_builds_the_documented_command(self):
        code, output = support.run_in_pty("octui.py", ["--init", str(self.project)],
                                          self.env, cwd=self.base)
        self.assertEqual(code, 0, output)
        argv = self.stub_entries("bwrap")[-1]["argv"]
        self.assertEqual(argv[:5], ["--dev-bind", "/", "/", "--tmpfs", "/tmp"])
        self.assertEqual(argv[5], "--sync-fd")
        self.assertEqual(argv[7], "fence")
        self.assertEqual(argv[8], "--expose-host-path")
        self.assertTrue(argv[9].endswith("enforced-policy.md"))
        self.assertEqual(argv[10], "--settings")
        self.assertTrue(argv[11].endswith("fence.jsonc"))
        self.assertEqual(argv[12:], ["--", "opencode", "--standalone"])


class PreflightLauncherTests(LauncherCase):
    def test_check_warns_without_configs_and_exits_zero(self):
        proc = self.launcher("ocdash.py", ["--check"])
        code = proc.wait(timeout=15)
        self.assertEqual(code, 0, proc.output())
        self.assertIn("no Fence config", proc.output())

    def test_check_passes_with_configs_and_exits_zero(self):
        config = Path(self.env["XDG_CONFIG_HOME"])
        (config / "fence").mkdir(parents=True)
        (config / "fence" / "fence.jsonc").write_text("{}")
        (config / "opencode").mkdir()
        (config / "opencode" / "opencode.jsonc").write_text("{}")
        proc = self.launcher("ocdash.py", ["--check"])
        code = proc.wait(timeout=15)
        self.assertEqual(code, 0, proc.output())
        self.assertIn("all checks passed", proc.output())


if __name__ == "__main__":
    unittest.main()
