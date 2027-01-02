"""Unit tests for occommon: storage, locking, policy and command construction.

These use only the standard library and temporary directories, so they run
anywhere, including inside an ocdash sandbox.
"""

import base64
import json
import os
import shutil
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


class PythonRequirementTests(unittest.TestCase):
    def test_require_sqlite3_returns_the_module(self):
        self.assertTrue(callable(occommon.require_sqlite3().connect))

    def test_hint_names_the_python_and_the_cure(self):
        hint = occommon.sqlite3_hint("/opt/python/bin/python3")
        self.assertIn("/opt/python/bin/python3", hint)
        self.assertIn("_sqlite3", hint)
        self.assertIn("libsqlite3-dev", hint)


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


class IdentityTests(unittest.TestCase):
    """Project identity: id creation, and copy/move detection."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.project = self.base / "proj"
        self.project.mkdir()
        occommon.ensure_private(self.project)
        self._env = mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": str(self.base / "config")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def test_id_is_created_and_stable(self):
        project_id, host = occommon.sync_identity(self.project)
        self.assertTrue(host.is_dir())
        self.assertEqual(host.parent, occommon.host_root())
        again, host2 = occommon.sync_identity(self.project)
        self.assertEqual((project_id, host), (again, host2))
        self.assertEqual(occommon.read_metadata(host)["path"],
                         str(self.project.resolve()))

    def test_a_copy_is_forked_to_a_new_id(self):
        project_id, host = occommon.sync_identity(self.project)
        occommon.write_policy_entries(host / occommon.HOST_POLICY_FILE,
                                      {"allowRead": ["/r"], "allowWrite": [],
                                       "allowedDomains": ["example.com"]})
        copy = self.base / "copy"
        shutil.copytree(self.project, copy)
        copy_id, copy_host = occommon.sync_identity(copy)
        self.assertNotEqual(copy_id, project_id)
        self.assertNotEqual(copy_host, host)
        self.assertEqual(occommon.read_metadata(copy_host)["path"], str(copy.resolve()))
        # The copy inherited the settings; the original is untouched.
        self.assertEqual(
            occommon.read_policy_entries(copy_host / occommon.HOST_POLICY_FILE)["allowedDomains"],
            ["example.com"])
        self.assertEqual(occommon.read_metadata(host)["path"],
                         str(self.project.resolve()))

    def test_a_move_keeps_the_id(self):
        project_id, host = occommon.sync_identity(self.project)
        target = self.base / "moved"
        shutil.move(str(self.project), str(target))
        moved_id, moved_host = occommon.sync_identity(target)
        self.assertEqual(moved_id, project_id)
        self.assertEqual(moved_host, host)
        self.assertEqual(occommon.read_metadata(host)["path"], str(target.resolve()))

    def test_copied_from_reports_the_source_folder(self):
        occommon.sync_identity(self.project)
        self.assertIsNone(occommon.copied_from(self.project))  # same path: not a copy
        copy = self.base / "copy"
        shutil.copytree(self.project, copy)
        self.assertEqual(occommon.copied_from(copy), str(self.project.resolve()))

    def test_copied_from_is_none_after_a_move(self):
        occommon.sync_identity(self.project)
        target = self.base / "moved"
        shutil.move(str(self.project), str(target))
        self.assertIsNone(occommon.copied_from(target))

    def test_set_policy_text_validates_and_writes(self):
        self.assertIsNone(occommon.policy_path(self.project))  # no id yet
        occommon.set_policy_text(
            self.project, '{"network": {"allowedDomains": ["x.example"]}}')
        path = occommon.policy_path(self.project)
        self.assertTrue(path.is_file())
        self.assertEqual(occommon.read_policy_entries(path)["allowedDomains"],
                         ["x.example"])
        with self.assertRaises(PolicyError):
            occommon.set_policy_text(self.project, "{ not json")

    def test_set_policy_text_accepts_a_trailing_comma(self):
        occommon.set_policy_text(
            self.project,
            '{\n  "network": {"allowedDomains": ["x.example",]},\n}')
        path = occommon.policy_path(self.project)
        self.assertEqual(occommon.read_policy_entries(path)["allowedDomains"],
                         ["x.example"])

    def test_policy_error_points_at_the_offending_line(self):
        text = ("// first comment\n"
                "// second comment\n"
                "{\n"
                '  "allowedDomains": [bare.example]\n'
                "}\n")
        with self.assertRaises(PolicyError) as caught:
            occommon.set_policy_text(self.project, text)
        message = str(caught.exception)
        self.assertIn("line 4", message)          # not shifted by the comments
        self.assertIn("bare.example", message)     # the person's own line


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.host = Path(self.tmp.name) / "host"
        self.host.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_then_read_entries_round_trip(self):
        entries = occommon.empty_policy()
        entries["allowRead"].append("/tmp/read")
        entries["allowedDomains"].append("example.com")
        path = self.host / occommon.HOST_POLICY_FILE
        occommon.write_policy_entries(path, entries)
        back = occommon.read_policy_entries(path)
        self.assertEqual(back["allowRead"], ["/tmp/read"])
        self.assertEqual(back["allowedDomains"], ["example.com"])

    def test_missing_file_is_empty_and_broken_file_raises(self):
        self.assertEqual(occommon.read_policy_entries(self.host / "nope"),
                         occommon.empty_policy())
        path = self.host / occommon.HOST_POLICY_FILE
        path.write_text("{ not json")
        with self.assertRaises(PolicyError):
            occommon.read_policy_entries(path)

    def test_comment_lines_are_stripped(self):
        path = self.host / occommon.HOST_POLICY_FILE
        path.write_text('// a comment\n{\n  // another\n'
                        '  "network": {"allowedDomains": ["x.example"]}\n}\n')
        self.assertEqual(occommon.read_policy_entries(path)["allowedDomains"],
                         ["x.example"])

    def test_trailing_comma_is_accepted(self):
        path = self.host / occommon.HOST_POLICY_FILE
        path.write_text('{\n  "network": {"allowedDomains": ["x.example",]},\n}\n')
        self.assertEqual(occommon.read_policy_entries(path)["allowedDomains"],
                         ["x.example"])

    def test_a_comma_inside_a_string_survives(self):
        path = self.host / occommon.HOST_POLICY_FILE
        path.write_text('{"filesystem": {"allowRead": ["/data,}"]}}')
        self.assertEqual(occommon.read_policy_entries(path)["allowRead"],
                         ["/data,}"])

    def test_templates_show_a_quoted_example(self):
        self.assertIn('"docs.example.com"', occommon.POLICY_TEMPLATE)
        self.assertIn('"docs.example.com"', occommon.SHARED_TEMPLATE)

    def test_empty_entries_write_the_self_documenting_template(self):
        path = self.host / occommon.HOST_POLICY_FILE
        occommon.write_policy_entries(path, occommon.empty_policy())
        text = path.read_text()
        self.assertIn("allowRead", text)
        self.assertIn("//", text)
        self.assertEqual(occommon.read_policy_entries(path), occommon.empty_policy())

    def test_shared_domains_text_round_trip(self):
        path = occommon.shared_domains_path(self.project)
        self.assertFalse(path.exists())
        occommon.set_shared_text(self.project, '{"allowedDomains": ["s.example"]}')
        self.assertTrue(path.is_file())
        self.assertEqual(occommon.read_shared_domains(self.project), ["s.example"])
        self.assertTrue(occommon.shared_domains_present(self.project))
        with self.assertRaises(PolicyError):
            occommon.set_shared_text(self.project, "{ not json")
        # ensure_shared_domains writes the template when the file is absent.
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        created = occommon.ensure_shared_domains(other)
        self.assertIn("allowedDomains", created.read_text())

    def test_compose_adds_deny_write_and_merges_shared_domains(self):
        occommon.write_policy_entries(
            self.host / occommon.HOST_POLICY_FILE,
            {"allowRead": ["/r"], "allowWrite": [], "allowedDomains": ["a.example"]})
        share = self.project / occommon.SHARE_DIR
        share.mkdir()
        (share / occommon.SHARE_FILE).write_text(
            json.dumps({"allowedDomains": ["b.example"]}))
        document = occommon.compose_fence_policy(self.project, self.host, True)
        self.assertEqual(document["extends"], "@base")
        self.assertEqual(document["filesystem"]["allowRead"], ["/r"])
        self.assertEqual(document["filesystem"]["denyWrite"],
                         list(occommon.DENY_WRITE))
        self.assertEqual(document["network"]["allowedDomains"],
                         ["a.example", "b.example"])
        # With sharing off, the committed file is ignored.
        document = occommon.compose_fence_policy(self.project, self.host, False)
        self.assertEqual(document["network"]["allowedDomains"], ["a.example"])

    def test_write_then_read_carries_command_rules(self):
        entries = occommon.empty_policy()
        entries["denyCommands"].append("npm publish")
        entries["allowCommands"].append("git push origin docs")
        path = self.host / occommon.HOST_POLICY_FILE
        occommon.write_policy_entries(path, entries)
        back = occommon.read_policy_entries(path)
        self.assertEqual(back["denyCommands"], ["npm publish"])
        self.assertEqual(back["allowCommands"], ["git push origin docs"])

    def test_compose_carries_command_rules(self):
        entries = occommon.empty_policy()
        entries["denyCommands"].append("npm publish")
        entries["allowCommands"].append("git push origin docs")
        occommon.write_policy_entries(self.host / occommon.HOST_POLICY_FILE, entries)
        document = occommon.compose_fence_policy(self.project, self.host, False)
        self.assertEqual(document["command"]["deny"], ["npm publish"])
        self.assertEqual(document["command"]["allow"], ["git push origin docs"])

    def test_policy_command_validation(self):
        self.assertEqual(occommon.policy_command("  git   push "), "git push")
        self.assertEqual(occommon.policy_command("sudo"), "sudo")
        for bad in ("", "   ", "git\x00push", "x" * 201):
            with self.assertRaises(PolicyError):
                occommon.policy_command(bad)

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

    def test_migrate_imports_an_existing_project_file(self):
        (self.project / "fence.json").write_text(json.dumps(
            {"extends": "@base", "filesystem": {"allowRead": ["/r"]},
             "network": {"allowedDomains": ["example.com"]}}))
        source = occommon.migrate_project_policy(self.project, self.host)
        self.assertEqual(source, "fence.json")
        entries = occommon.read_policy_entries(self.host / occommon.HOST_POLICY_FILE)
        self.assertEqual(entries["allowRead"], ["/r"])
        self.assertEqual(entries["allowedDomains"], ["example.com"])
        self.assertEqual(occommon.read_metadata(self.host)["migrated_from"], "fence.json")
        # It runs once: a second call leaves the host policy alone.
        (self.project / "fence.json").write_text("{}")
        self.assertIsNone(occommon.migrate_project_policy(self.project, self.host))
        self.assertEqual(
            occommon.read_policy_entries(self.host / occommon.HOST_POLICY_FILE)["allowRead"],
            ["/r"])

    def test_migrate_prefers_jsonc_and_scaffolds_when_absent(self):
        (self.project / "fence.json").write_text(
            json.dumps({"filesystem": {"allowRead": ["/a"]}}))
        (self.project / "fence.jsonc").write_text('{"filesystem": {"allowRead": ["/b"]}}')
        occommon.migrate_project_policy(self.project, self.host)
        self.assertEqual(
            occommon.read_policy_entries(self.host / occommon.HOST_POLICY_FILE)["allowRead"],
            ["/b"])
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        host2 = Path(self.tmp.name) / "host2"
        host2.mkdir()
        self.assertIsNone(occommon.migrate_project_policy(other, host2))
        self.assertTrue((host2 / occommon.HOST_POLICY_FILE).exists())


class EnforcedSummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host = Path(self.tmp.name) / "host"
        self.host.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _summary(self, resolved):
        return occommon.write_enforced_summary(self.host, resolved).read_text()

    def test_lists_the_explicit_command_deny_list_and_the_defaults_note(self):
        text = self._summary({
            "filesystem": {"allowRead": ["/data"]},
            "command": {"useDefaults": True, "deny": ["git push", "sudo"]},
        })
        self.assertIn("## Commands", text)
        self.assertIn("- Denied (explicit): git push, sudo", text)
        self.assertIn("built-in default deny list", text)

    def test_lists_allowed_commands_that_override_a_deny(self):
        text = self._summary({"command": {"allow": ["git push origin docs"]}})
        self.assertIn("- Allowed (overrides a matching deny): git push origin docs",
                      text)

    def test_no_defaults_note_when_fence_defaults_are_off(self):
        text = self._summary({"command": {"deny": ["gh api"]}})
        self.assertIn("gh api", text)
        self.assertNotIn("built-in default deny list", text)

    def test_no_command_policy_says_none(self):
        text = self._summary({"filesystem": {}, "network": {}})
        self.assertIn("- Denied (explicit): (none)", text)

    def test_default_deny_read_states_the_polarity_and_fences_own_paths(self):
        text = self._summary({"filesystem": {"defaultDenyRead": True,
                                             "allowRead": ["/data"]}})
        self.assertIn("Reads are denied by default", text)
        self.assertIn("the Read list is the whole allowlist", text)
        # Fence's silently-added paths are named, so they are not a surprise.
        self.assertIn("/usr", text)
        self.assertIn("~/bin", text)
        self.assertIn("strictDenyRead", text)

    def test_without_default_deny_read_reads_are_open(self):
        text = self._summary({"filesystem": {"allowRead": ["/data"]}})
        self.assertIn("Reads are open by default", text)
        self.assertNotIn("Fence also reads its own system", text)

    def test_strict_deny_read_says_fences_defaults_are_off(self):
        text = self._summary({"filesystem": {"defaultDenyRead": True,
                                             "strictDenyRead": True}})
        self.assertIn("does not add its own readable paths", text)
        self.assertNotIn("Fence also reads its own system", text)

    def test_network_is_stated_as_an_allowlist(self):
        text = self._summary({"network": {"allowedDomains": ["example.com"]}})
        self.assertIn("Fence denies every domain that is not here", text)
        self.assertIn("example.com", text)

    def test_lists_what_a_denial_looks_like_and_the_private_tmp(self):
        text = self._summary({"filesystem": {}, "network": {}})
        self.assertIn("## What a denial looks like", text)
        self.assertIn('fails with "Permission denied"', text)
        self.assertIn('fails with "Read-only file system"', text)
        self.assertIn("looks like an empty directory", text)
        self.assertIn("its own private /tmp", text)


class WriteWarningTests(unittest.TestCase):
    def test_warning_when_the_project_is_not_writable(self):
        self.assertEqual(
            occommon.project_write_warning(
                {"filesystem": {"allowWrite": ["/elsewhere"]}}, "/home/j/o/proj"),
            occommon.NOT_WRITABLE_WARNING)

    def test_no_warning_for_the_project_or_an_ancestor(self):
        self.assertIsNone(occommon.project_write_warning(
            {"filesystem": {"allowWrite": ["."]}}, "/home/j/o/proj"))
        self.assertIsNone(occommon.project_write_warning(
            {"filesystem": {"allowWrite": ["/home/j/o"]}}, "/home/j/o/proj"))
        self.assertIsNone(occommon.project_write_warning(None, "/home/j/o/proj"))


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_ready_when_the_project_is_writable(self):
        self.assertEqual(occommon.readiness_problems(
            self.project, {"filesystem": {"allowWrite": ["."]}}), [])

    def test_unresolved_policy_is_a_problem(self):
        problems = occommon.readiness_problems(self.project, None)
        self.assertTrue(any("could not be resolved" in p for p in problems))

    def test_no_write_access_is_a_problem(self):
        self.assertEqual(occommon.readiness_problems(
            self.project, {"filesystem": {"allowWrite": ["/elsewhere"]}}),
            [occommon.NOT_WRITABLE_WARNING])

    def test_missing_directory_is_a_problem(self):
        problems = occommon.readiness_problems(Path(self.tmp.name) / "gone",
                                               {"filesystem": {}})
        self.assertTrue(any("no longer exists" in p for p in problems))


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
        self.assertTrue(occommon._managed_opencode(
            {"$schema": occommon.OPENCODE_SCHEMA, "permissions": [],
             "instructions": ["/host/enforced-policy.md"]}))
        self.assertFalse(occommon._managed_opencode({"permissions": []}))
        self.assertFalse(occommon._managed_opencode(
            {"$schema": occommon.OPENCODE_SCHEMA, "permissions": [], "extra": 1}))
        self.assertFalse(occommon._managed_opencode(
            {"$schema": occommon.OPENCODE_SCHEMA, "permissions": [],
             "instructions": "not a list"}))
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

    def test_instructions_are_written_and_stay_managed(self):
        occommon.write_opencode_policy(self.project, self.entries(read=["/r"]),
                                       instructions=["/host/snapshot.md"])
        document = json.loads((self.project / "opencode.json").read_text())
        self.assertEqual(document["instructions"], ["/host/snapshot.md"])
        self.assertEqual(occommon.opencode_status(self.project), "local")

    def test_no_snapshot_warning_for_a_managed_config(self):
        occommon.write_opencode_policy(self.project, self.entries(read=["/r"]))
        self.assertIsNone(occommon.opencode_snapshot_warning(self.project))

    def test_snapshot_warning_names_the_unmanaged_config(self):
        self.assertIsNone(occommon.opencode_snapshot_warning(self.project))
        (self.project / "opencode.json").write_text('{"permissions": []}')
        self.assertIn("opencode.json", occommon.opencode_snapshot_warning(self.project))
        (self.project / "opencode.json").unlink()
        (self.project / "opencode.jsonc").write_text("{}")
        self.assertIn("opencode.jsonc",
                      occommon.opencode_snapshot_warning(self.project))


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
                    "fence", "--settings", "/tmp/policy.jsonc", "-p", "1234",
                    "--", "opencode", "serve", "--hostname", "127.0.0.1",
                    "--port", "1234"]
        self.assertEqual(occommon.server_command(1234, "/tmp/policy.jsonc"), expected)

    def test_server_command_carries_the_lock_fd(self):
        cmd = occommon.server_command(1234, "/tmp/p.jsonc", 5)
        self.assertEqual(cmd[:8], ["bwrap", "--dev-bind", "/", "/", "--tmpfs",
                                   "/tmp", "--sync-fd", "5"])
        self.assertEqual(cmd[8:], ["fence", "--settings", "/tmp/p.jsonc", "-p",
                                   "1234", "--", "opencode", "serve",
                                   "--hostname", "127.0.0.1", "--port", "1234"])

    def test_tui_command(self):
        self.assertEqual(occommon.tui_command("/tmp/p.jsonc"),
                         ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp",
                          "fence", "--settings", "/tmp/p.jsonc", "--", "opencode",
                          "--standalone"])

    def test_server_command_exposes_read_only_paths(self):
        cmd = occommon.server_command(1234, "/tmp/p.jsonc",
                                      expose=["/host/enforced-policy.md"])
        self.assertEqual(cmd[6:10], ["fence", "--expose-host-path",
                                     "/host/enforced-policy.md", "--settings"])
        cmd = occommon.tui_command("/tmp/p.jsonc", expose=["/host/snap.md"])
        self.assertEqual(cmd[6:10], ["fence", "--expose-host-path",
                                     "/host/snap.md", "--settings"])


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
