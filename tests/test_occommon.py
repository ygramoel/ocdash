"""Unit tests for occommon: storage, locking, policy and command construction.

These use only the standard library and temporary directories, so they run
anywhere, including inside an ocdash sandbox.
"""

import base64
import json
import os
import socket
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  (puts the repository root on sys.path)
import occommon
from occommon import OcError, PolicyError


class AuthTests(unittest.TestCase):
    def test_auth_token_is_base64_of_user_and_password(self):
        self.assertEqual(occommon.auth_token("secret"),
                         base64.b64encode(b"opencode:secret").decode())

    def test_login_url_is_loopback_and_quotes_the_token(self):
        token = urllib.parse.quote(occommon.auth_token("p:w"), safe="")
        self.assertEqual(occommon.login_url(8750, "p:w"),
                         f"http://127.0.0.1:8750/?auth_token={token}")


class PortTests(unittest.TestCase):
    def test_free_port_is_actually_free(self):
        port = occommon.free_port()
        self.assertTrue(1 <= port <= 65535)
        self.assertTrue(occommon.port_free(port))
        self.assertFalse(occommon.listening(port))

    def test_listening_detects_a_bound_socket(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            self.assertTrue(occommon.listening(port))
            self.assertFalse(occommon.port_free(port))


class PrivateStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ensure_private_creates_layout_and_gitignore(self):
        private = occommon.ensure_private(self.project)
        self.assertEqual(private, self.project / ".opencode-local")
        for name in ("data", "state", "cache", "npm-cache", "npm-logs"):
            self.assertTrue((private / name).is_dir(), name)
        self.assertEqual((private / ".gitignore").read_text(), "*\n")

    def test_ensure_private_refuses_a_symlink(self):
        (self.project / ".opencode-local").symlink_to(self.project / "elsewhere")
        with self.assertRaises(OcError):
            occommon.ensure_private(self.project)

    def test_write_private_file_is_mode_600(self):
        target = self.project / "sub" / "file"
        occommon.write_private_file(target, "hello\n")
        self.assertEqual(target.read_text(), "hello\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_resolve_project_accepts_a_directory(self):
        self.assertEqual(occommon.resolve_project(self.project),
                         self.project.resolve())

    def test_resolve_project_rejects_missing_home_and_root(self):
        with self.assertRaises(OcError):
            occommon.resolve_project(self.project / "missing")
        with self.assertRaises(OcError):
            occommon.resolve_project(Path.home())
        with self.assertRaises(OcError):
            occommon.resolve_project(Path("/"))


class StoredPortTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.private = Path(self.tmp.name) / ".opencode-local"
        self.private.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_or_invalid_is_none(self):
        self.assertIsNone(occommon.stored_port(self.private))
        (self.private / "port").write_text("nonsense")
        self.assertIsNone(occommon.stored_port(self.private))
        (self.private / "port").write_text("70000")
        self.assertIsNone(occommon.stored_port(self.private))

    def test_valid_port_is_read(self):
        (self.private / "port").write_text("8750\n")
        self.assertEqual(occommon.stored_port(self.private), 8750)

    def test_symlink_is_ignored(self):
        (self.private / "port").symlink_to(self.private / "elsewhere")
        self.assertIsNone(occommon.stored_port(self.private))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_absent(self):
        self.assertEqual(occommon.read_policy(self.project)[0], "absent")

    def test_managed_policy_detection(self):
        self.assertTrue(occommon._managed_policy({"extends": "@base"}))
        self.assertFalse(occommon._managed_policy({"allowRead": []}))
        self.assertFalse(occommon._managed_policy(
            {"extends": "@base", "unexpected": 1}))
        self.assertFalse(occommon._managed_policy(
            {"extends": "@base", "filesystem": {"bogus": 1}}))

    def test_write_then_read_is_local(self):
        entries = occommon.empty_policy()
        entries["allowRead"].append("/tmp/read")
        entries["allowedDomains"].append("example.com")
        occommon.write_policy(self.project, entries)
        status, back = occommon.read_policy(self.project)
        self.assertEqual(status, "local")
        self.assertEqual(back["allowRead"], ["/tmp/read"])
        self.assertEqual(back["allowedDomains"], ["example.com"])

    def test_jsonc_shadows_json(self):
        (self.project / "fence.jsonc").write_text("{}")
        self.assertEqual(occommon.read_policy(self.project)[0], "shadowed")
        with self.assertRaises(PolicyError):
            occommon.write_policy(self.project, occommon.empty_policy())

    def test_foreign_json_is_left_alone(self):
        (self.project / "fence.json").write_text('{"filesystem": {}}')
        self.assertEqual(occommon.read_policy(self.project)[0], "foreign")
        with self.assertRaises(PolicyError):
            occommon.write_policy(self.project, occommon.empty_policy())

    def test_symlinked_json_is_foreign(self):
        target = self.project / "elsewhere"
        target.write_text("{}")
        (self.project / "fence.json").symlink_to(target)
        self.assertEqual(occommon.read_policy(self.project)[0], "foreign")

    def test_update_policy_extends_and_deduplicates(self):
        shared = self.project / "shared"
        shared.mkdir()
        occommon.update_policy(self.project, [str(shared)], None, ["Example.com"])
        entries = occommon.update_policy(self.project, [str(shared)], None,
                                         ["example.com"])
        self.assertEqual(entries["allowRead"], [str(shared)])
        self.assertEqual(entries["allowedDomains"], ["example.com"])

    def test_policy_folder_validation(self):
        shared = self.project / "shared"
        shared.mkdir()
        self.assertEqual(occommon.policy_folder(str(shared)), str(shared.resolve()))
        with self.assertRaises(PolicyError):
            occommon.policy_folder("relative/path")
        with self.assertRaises(PolicyError):
            occommon.policy_folder(str(self.project / "missing"))
        with self.assertRaises(PolicyError):
            occommon.policy_folder("")

    def test_policy_domain_validation(self):
        self.assertEqual(occommon.policy_domain("Example.COM"), "example.com")
        self.assertEqual(occommon.policy_domain("*.example.com"), "*.example.com")
        with self.assertRaises(PolicyError):
            occommon.policy_domain("*")
        with self.assertRaises(PolicyError):
            occommon.policy_domain("not a domain")


class OpenCodePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def entries(read=(), write=(), domains=()):
        entries = occommon.empty_policy()
        entries["allowRead"].extend(read)
        entries["allowWrite"].extend(write)
        entries["allowedDomains"].extend(domains)
        return entries

    def test_managed_detection(self):
        good = {"$schema": occommon.OPENCODE_SCHEMA, "permissions": []}
        self.assertTrue(occommon._managed_opencode(good))
        self.assertFalse(occommon._managed_opencode({"permissions": []}))
        self.assertFalse(occommon._managed_opencode(
            {"$schema": occommon.OPENCODE_SCHEMA, "permissions": [], "extra": 1}))
        self.assertFalse(occommon._managed_opencode(
            {"$schema": occommon.OPENCODE_SCHEMA,
             "permissions": [{"action": "bogus", "resource": "*", "effect": "allow"}]}))

    def test_permissions_derive_from_entries(self):
        rules = occommon.opencode_permissions(
            self.entries(read=["/r"], write=["/w"], domains=["example.com"]))
        self.assertEqual(rules, [
            {"action": "external_directory", "resource": "/r", "effect": "allow"},
            {"action": "external_directory", "resource": "/r/**", "effect": "allow"},
            {"action": "external_directory", "resource": "/w", "effect": "allow"},
            {"action": "external_directory", "resource": "/w/**", "effect": "allow"},
            {"action": "edit", "resource": "/w", "effect": "allow"},
            {"action": "edit", "resource": "/w/**", "effect": "allow"},
            {"action": "webfetch", "resource": "https://example.com/*", "effect": "allow"},
        ])

    def test_write_then_status_is_local(self):
        occommon.write_opencode_policy(self.project, self.entries(read=["/r"]))
        self.assertEqual(occommon.opencode_status(self.project), "local")
        path = self.project / "opencode.json"
        document = json.loads(path.read_text())
        self.assertEqual(document["$schema"], occommon.OPENCODE_SCHEMA)
        self.assertEqual(len(document["permissions"]), 2)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_empty_entries_leave_no_file(self):
        occommon.write_opencode_policy(self.project, self.entries(read=["/r"]))
        occommon.write_opencode_policy(self.project, self.entries())
        self.assertEqual(occommon.opencode_status(self.project), "absent")
        self.assertFalse((self.project / "opencode.json").exists())

    def test_jsonc_shadows_json(self):
        (self.project / "opencode.jsonc").write_text("{}")
        self.assertEqual(occommon.opencode_status(self.project), "shadowed")
        with self.assertRaises(PolicyError):
            occommon.write_opencode_policy(self.project, self.entries(read=["/r"]))

    def test_foreign_json_is_left_alone(self):
        (self.project / "opencode.json").write_text('{"permissions": []}')
        self.assertEqual(occommon.opencode_status(self.project), "foreign")
        with self.assertRaises(PolicyError):
            occommon.write_opencode_policy(self.project, self.entries(read=["/r"]))

    def test_symlinked_json_is_foreign(self):
        target = self.project / "elsewhere"
        target.write_text("{}")
        (self.project / "opencode.json").symlink_to(target)
        self.assertEqual(occommon.opencode_status(self.project), "foreign")

    def test_apply_policy_writes_both_files(self):
        shared = self.project / "shared"
        shared.mkdir()
        occommon.update_policy(self.project, [str(shared)], None, ["example.com"])
        self.assertEqual(occommon.read_policy(self.project)[0], "local")
        self.assertEqual(occommon.opencode_status(self.project), "local")
        document = json.loads((self.project / "opencode.json").read_text())
        actions = {rule["action"] for rule in document["permissions"]}
        self.assertEqual(actions, {"external_directory", "webfetch"})

    def test_apply_policy_refuses_when_opencode_is_shadowed(self):
        (self.project / "opencode.jsonc").write_text("{}")
        with self.assertRaises(PolicyError):
            occommon.apply_policy(self.project, self.entries(read=["/r"]))
        self.assertFalse((self.project / "fence.json").exists())

    def test_apply_policy_refuses_a_dangling_opencode_symlink(self):
        # A dangling symlink reads as "absent" to opencode_status, so this
        # guards the "both targets checked before either is written" promise.
        (self.project / "opencode.json").symlink_to(self.project / "missing")
        with self.assertRaises(PolicyError):
            occommon.apply_policy(self.project, self.entries(read=["/r"]))
        self.assertFalse((self.project / "fence.json").exists())

    def test_apply_policy_refuses_a_dangling_fence_symlink(self):
        (self.project / "fence.json").symlink_to(self.project / "missing")
        with self.assertRaises(PolicyError):
            occommon.apply_policy(self.project, self.entries(read=["/r"]))
        self.assertFalse((self.project / "opencode.json").exists())


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.private = occommon.ensure_private(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_acquire_status_conflict_and_release(self):
        lock = occommon.acquire_lock(self.private, "tui")
        try:
            info = occommon.lock_status(self.private)
            self.assertIsInstance(info, dict)
            self.assertEqual(info["mode"], "tui")
            with self.assertRaises(OcError):
                occommon.acquire_lock(self.private, "server")
        finally:
            lock.release()
        self.assertIsNone(occommon.lock_status(self.private))

    def test_sandbox_fd_is_inheritable(self):
        lock = occommon.acquire_lock(self.private, "server")
        try:
            self.assertTrue(os.get_inheritable(lock.sandbox_fd()))
        finally:
            lock.release()


class CommandTests(unittest.TestCase):
    def test_sandbox_prefix(self):
        self.assertEqual(occommon.sandbox_prefix(),
                         ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp"])
        self.assertEqual(occommon.sandbox_prefix(9),
                         ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
                          "--sync-fd", "9"])

    def test_server_command(self):
        expected = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
                    "fence", "-p", "1234", "--", "opencode", "serve",
                    "--hostname", "127.0.0.1", "--port", "1234"]
        self.assertEqual(occommon.server_command(1234), expected)

    def test_server_command_carries_the_lock_fd(self):
        cmd = occommon.server_command(1234, 5)
        self.assertEqual(cmd[:8], ["bwrap", "--dev-bind", "/", "/", "--tmpfs",
                                   "/tmp", "--sync-fd", "5"])
        self.assertEqual(cmd[8:], ["fence", "-p", "1234", "--", "opencode",
                                   "serve", "--hostname", "127.0.0.1",
                                   "--port", "1234"])

    def test_tui_command(self):
        self.assertEqual(occommon.tui_command(),
                         ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
                          "fence", "--", "opencode", "--standalone"])


class SandboxEnvTests(unittest.TestCase):
    def setUp(self):
        self.private = Path("/tmp/ocdash-test-private")

    def test_paths_and_password(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            env = occommon.sandbox_env(self.private, "pw")
        self.assertEqual(env["XDG_DATA_HOME"], str(self.private / "data"))
        self.assertEqual(env["XDG_STATE_HOME"], str(self.private / "state"))
        self.assertEqual(env["XDG_CACHE_HOME"], str(self.private / "cache"))
        self.assertEqual(env["npm_config_cache"], str(self.private / "npm-cache"))
        self.assertEqual(env["NPM_CONFIG_CACHE"], str(self.private / "npm-cache"))
        self.assertEqual(env["npm_config_logs_dir"], str(self.private / "npm-logs"))
        self.assertEqual(env["OPENCODE_PASSWORD"], "pw")
        self.assertEqual(env["OPENCODE_SERVER_USERNAME"], "opencode")

    def test_without_password_it_is_not_set(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            env = occommon.sandbox_env(self.private)
        self.assertNotIn("OPENCODE_PASSWORD", env)


if __name__ == "__main__":
    unittest.main()
