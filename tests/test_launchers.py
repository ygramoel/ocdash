"""Launcher tests that use the stub sandbox tools in ``tests/stubs``.

``bwrap``/``fence``/``opencode`` are shadowed by stubs placed first on PATH, so
the real launchers run their whole code path (argument handling, storage, lock,
readiness poll) without creating a real sandbox. This is what makes it possible
to exercise ``ocweb.py`` and ``octui.py`` from inside an ocdash sandbox, where a
nested sandbox cannot be created.
"""

import json
import re
import socket
import tempfile
import unittest
from pathlib import Path

from tests import support  # noqa: F401  (puts the repository root on sys.path)


class LauncherCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        self.log = self.base / "stub.log"
        self.env = support.stub_path_env()
        self.env[support.STUB_LOG_VAR] = str(self.log)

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
        self.assertIn(f"fence -p {port} -- opencode serve "
                      f"--hostname 127.0.0.1 --port {port}", output)

        entry = self.stub_entries("bwrap")[-1]
        argv = entry["argv"]
        self.assertEqual(argv[:5], ["--dev-bind", "/", "/", "--tmpfs", "/tmp"])
        self.assertEqual(argv[5], "--sync-fd")
        self.assertEqual(argv[7:],
                         ["fence", "-p", str(port), "--", "opencode", "serve",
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

    def test_policy_flags_update_fence_json(self):
        shared = self.base / "shared"
        shared.mkdir()
        port = support.free_port()
        proc = self.launcher("ocweb.py", ["--init", "--no-browser", "--port",
                                          str(port), "--allow-read", str(shared),
                                          "--allow-domain", "example.com",
                                          str(self.project)])
        try:
            self.assertTrue(proc.wait_for("Server ready", timeout=30),
                            proc.output())
        finally:
            proc.stop()
        document = json.loads((self.project / "fence.json").read_text())
        self.assertEqual(document["extends"], "@base")
        self.assertEqual(document["filesystem"]["allowRead"], [str(shared.resolve())])
        self.assertEqual(document["network"]["allowedDomains"], ["example.com"])
        # The same entries are mirrored into OpenCode's own permission layer.
        opencode = json.loads((self.project / "opencode.json").read_text())
        resources = {rule["resource"] for rule in opencode["permissions"]}
        self.assertIn(str(shared.resolve()), resources)
        self.assertIn("https://example.com/*", resources)


class TuiLauncherTests(LauncherCase):
    def test_builds_the_documented_command(self):
        code, output = support.run_in_pty("octui.py", ["--init", str(self.project)],
                                          self.env, cwd=self.base)
        self.assertEqual(code, 0, output)
        argv = self.stub_entries("bwrap")[-1]["argv"]
        self.assertEqual(argv[:5], ["--dev-bind", "/", "/", "--tmpfs", "/tmp"])
        self.assertEqual(argv[5], "--sync-fd")
        self.assertEqual(argv[7:], ["fence", "--", "opencode", "--standalone"])


if __name__ == "__main__":
    unittest.main()
