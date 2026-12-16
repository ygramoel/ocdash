"""Unit tests for ocdash: helpers, the store, the config loader, App routes and
the HTTP layer.

An isolated dashboard CONFIG_DIR/LOG_DIR is used throughout, so nothing here
touches a real ``~/.config/ocweb``. These run anywhere, including inside an
ocdash sandbox (the HTTP tests bind loopback, which needs no namespaces).
"""

import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  (puts the repository root on sys.path)
from tests.test_octranscript import write_session_db
import occommon
import octranscript
import ocdash


class HelperTests(unittest.TestCase):
    def test_in_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "r"
            root.mkdir()
            (root / "child").mkdir()
            (root / ".hidden").mkdir()
            root = root.resolve()
            self.assertTrue(ocdash.in_roots(root, [root]))
            self.assertTrue(ocdash.in_roots((root / "child").resolve(), [root]))
            self.assertFalse(ocdash.in_roots((root / ".hidden").resolve(), [root]))
            self.assertFalse(ocdash.in_roots(root.parent, [root]))

    def test_project_id_is_stable_and_short(self):
        self.assertEqual(ocdash.project_id("/some/path"), ocdash.project_id("/some/path"))
        self.assertEqual(len(ocdash.project_id("/some/path")), 12)
        self.assertNotEqual(ocdash.project_id("/a"), ocdash.project_id("/b"))

    def test_new_port_gives_up_when_nothing_is_free(self):
        taken = set(range(*ocdash.PROJECT_PORT_RANGE))
        with self.assertRaises(ocdash.UserError):
            ocdash.new_port(taken)


class EditorCommandTests(unittest.TestCase):
    def test_prefers_visual_then_editor(self):
        with mock.patch.dict(os.environ, {"VISUAL": "code -w"}, clear=True):
            self.assertEqual(ocdash.editor_command("/p/x.jsonc"),
                             ["code", "-w", "/p/x.jsonc"])
        with mock.patch.dict(os.environ, {"EDITOR": "vi -n"}, clear=True):
            self.assertEqual(ocdash.editor_command("/p/x.jsonc"),
                             ["vi", "-n", "/p/x.jsonc"])

    def test_falls_back_to_xdg_open_then_none(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(ocdash.shutil, "which",
                                  return_value="/usr/bin/xdg-open"):
            self.assertEqual(ocdash.editor_command("/p/x.jsonc"),
                             ["xdg-open", "/p/x.jsonc"])
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(ocdash.shutil, "which", return_value=None):
            self.assertIsNone(ocdash.editor_command("/p/x.jsonc"))


class CaseWithConfig(unittest.TestCase):
    """A test case with an isolated dashboard CONFIG_DIR and LOG_DIR."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_dir = self.base / "config"
        self.config_dir.mkdir()
        self._patchers = []
        self._patch("CONFIG_DIR", self.config_dir)
        self._patch("LOG_DIR", self.base / "logs")
        # occommon keeps the host-side project config under XDG_CONFIG_HOME.
        self._patch_env = mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": str(self.config_dir)})
        self._patch_env.start()
        self.roots = [self.base / "work"]
        self.roots[0].mkdir()
        self.app = ocdash.App({"port": support.free_port(), "roots": self.roots},
                              "secret")

    def tearDown(self):
        for patcher in self._patchers:
            patcher.stop()
        self._patch_env.stop()
        self.tmp.cleanup()

    def _patch(self, name, value):
        patcher = mock.patch.object(ocdash, name, value)
        patcher.start()
        self._patchers.append(patcher)

    def make_dir(self, name):
        directory = self.base / "work" / name
        directory.mkdir()
        return directory


class StoreTests(CaseWithConfig):
    def test_add_persist_and_reload(self):
        path = self.config_dir / "projects.json"
        store = ocdash.Store(path)
        project = {"id": "a" * 12, "path": "/p", "port": 1234}
        store.add(project)
        self.assertEqual(json.loads(path.read_text()), [project])
        self.assertEqual(ocdash.Store(path).projects, [project])
        store.remove("a" * 12)
        self.assertEqual(json.loads(path.read_text()), [])

    def test_rename_moves_id_and_path(self):
        path = self.config_dir / "projects.json"
        store = ocdash.Store(path)
        store.add({"id": "a" * 12, "path": "/p", "port": 1234})
        store.rename("a" * 12, "b" * 12, "/q")
        self.assertEqual(store.projects,
                         [{"id": "b" * 12, "path": "/q", "port": 1234}])
        self.assertEqual(json.loads(path.read_text())[0]["path"], "/q")

    def test_legacy_password_field_is_dropped(self):
        path = self.config_dir / "projects.json"
        path.write_text(json.dumps([{"id": "a" * 12, "path": "/p", "port": 1,
                                     "password": "old"}]))
        ocdash.Store(path)
        self.assertNotIn("password", json.loads(path.read_text())[0])


class ConfigTests(CaseWithConfig):
    def test_missing_config_writes_a_default(self):
        data = ocdash.load_config()
        self.assertTrue((self.config_dir / "config.json").exists())
        self.assertTrue(data["roots"])

    def test_invalid_port_stops(self):
        (self.config_dir / "config.json").write_text(
            json.dumps({"port": 0, "roots": [str(self.roots[0])]}))
        with self.assertRaises(SystemExit):
            ocdash.load_config()

    def test_missing_roots_are_ignored(self):
        (self.config_dir / "config.json").write_text(json.dumps(
            {"port": 8750, "roots": [str(self.roots[0]), "/no/such/dir"]}))
        data = ocdash.load_config()
        self.assertEqual(data["roots"], [self.roots[0].resolve()])

    def test_no_usable_roots_stops(self):
        (self.config_dir / "config.json").write_text(
            json.dumps({"port": 8750, "roots": ["/no/such/dir"]}))
        with self.assertRaises(SystemExit):
            ocdash.load_config()


class AppTests(CaseWithConfig):
    def test_add_and_describe_a_project(self):
        directory = self.make_dir("proj")
        info = self.app.add_project(str(directory))
        self.assertEqual(info["path"], str(directory.resolve()))
        self.assertEqual(info["state"], "stopped")
        self.assertTrue(info["exists"])
        self.assertTrue((directory / ".opencode-local" / "port").exists())
        state = self.app.state()
        self.assertEqual(len(state["projects"]), 1)
        self.assertEqual(state["roots"], [str(self.roots[0].resolve())])

    def test_add_rejects_a_project_outside_the_roots(self):
        outside = self.base / "outside"
        outside.mkdir()
        with self.assertRaises(ocdash.UserError):
            self.app.add_project(str(outside))

    def test_add_rejects_duplicates(self):
        directory = self.make_dir("proj")
        self.app.add_project(str(directory))
        with self.assertRaises(ocdash.UserError):
            self.app.add_project(str(directory))

    def test_find_unknown_project(self):
        with self.assertRaises(ocdash.UserError):
            self.app.find("0" * 12)

    def test_make_folder_and_browse(self):
        directory = self.make_dir("proj")
        (directory / ".hidden").mkdir()
        (directory / "visible").mkdir()
        self.app.make_folder(str(directory), "child")
        names = {entry["name"] for entry in self.app.browse(str(directory))["entries"]}
        self.assertEqual(names, {"child", "visible"})
        with self.assertRaises(ocdash.UserError):
            self.app.make_folder(str(directory), ".nope")

    def test_policy_round_trip(self):
        directory = self.make_dir("proj")
        shared = self.make_dir("shared")
        pid = self.app.add_project(str(directory))["id"]
        result = self.app.set_policy(pid, {"allow_read": [str(shared)],
                                           "allow_domains": ["Example.com"]})
        self.assertEqual(result["allow_read"], [str(shared.resolve())])
        self.assertEqual(result["allow_domains"], ["example.com"])
        self.assertEqual(result["opencode"], "local")
        self.assertEqual(self.app.policy(pid)["allow_read"], [str(shared.resolve())])
        opencode = json.loads((directory / "opencode.json").read_text())
        resources = {rule["resource"] for rule in opencode["permissions"]}
        self.assertIn(str(shared.resolve()), resources)
        self.assertIn("https://example.com/*", resources)

    def test_policy_rejects_the_catch_all_domain(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        with self.assertRaises(occommon.OcError):
            self.app.set_policy(pid, {"allow_domains": ["*"]})

    def test_resolved_policy_uses_fence(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        env = support.stub_path_env()
        env["XDG_CONFIG_HOME"] = str(self.config_dir)
        with mock.patch.dict(os.environ, env, clear=True):
            result = self.app.resolved_policy(pid)
        self.assertIn("filesystem", result)
        self.assertEqual(result["network"]["allowedDomains"], ["example.com"])

    def test_share_toggle_round_trip(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        self.assertFalse(self.app.policy(pid)["share_domains"])
        (directory / ".ocdash").mkdir()
        (directory / ".ocdash" / "shared-domains.jsonc").write_text(
            '{"allowedDomains": ["shared.example"]}')
        result = self.app.set_policy(pid, {"share_domains": True})
        self.assertTrue(result["share_domains"])
        self.assertTrue(result["shared_present"])
        self.assertTrue(self.app.policy(pid)["share_domains"])
        # Turning it off leaves the committed file in place but unused.
        result = self.app.set_policy(pid, {"share_domains": False})
        self.assertFalse(result["share_domains"])
        self.assertTrue(result["shared_present"])

    def test_existing_project_fence_json_is_migrated(self):
        directory = self.make_dir("proj")
        (directory / "fence.json").write_text(json.dumps(
            {"extends": "@base", "filesystem": {"allowRead": ["/r"]},
             "network": {"allowedDomains": ["example.com"]}}))
        pid = self.app.add_project(str(directory))["id"]
        result = self.app.set_policy(pid, {})
        self.assertEqual(result["allow_read"], ["/r"])
        self.assertEqual(result["allow_domains"], ["example.com"])
        self.assertEqual(result["migrated_from"], "fence.json")
        self.assertTrue(result["policy_path"].endswith("policy.jsonc"))

    def test_migration_note_clears_when_the_old_file_is_removed(self):
        directory = self.make_dir("proj")
        (directory / "fence.json").write_text(json.dumps(
            {"filesystem": {"allowRead": ["/r"]}}))
        pid = self.app.add_project(str(directory))["id"]
        self.assertEqual(self.app.set_policy(pid, {})["migrated_from"], "fence.json")
        (directory / "fence.json").unlink()
        self.assertIsNone(self.app.policy(pid)["migrated_from"])

    def test_edit_policy_runs_the_editor(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        with mock.patch.dict(os.environ, {"VISUAL": "", "EDITOR": "true"}), \
                mock.patch.object(ocdash.subprocess, "Popen") as popen:
            result = self.app.edit_policy(pid)
        self.assertTrue(popen.called)
        self.assertTrue(result["path"].endswith("policy.jsonc"))
        self.assertEqual(result["command"], "true " + result["path"])
        self.assertIsNotNone(result["policy_text"])
        self.assertFalse(result["still_open"])

    def test_policy_text_is_returned_and_saved(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        # Before anything is saved, the dialog shows the template.
        self.assertIn("allowRead", self.app.policy(pid)["policy_text"])
        saved = self.app.set_policy(pid, {"policy_text": json.dumps(
            {"network": {"allowedDomains": ["saved.example"]}})})
        self.assertEqual(saved["allow_domains"], ["saved.example"])
        self.assertIn("saved.example", saved["policy_text"])
        with self.assertRaises(occommon.OcError):
            self.app.set_policy(pid, {"policy_text": "{ not json"})

    def test_shared_domains_text_round_trip(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        info = self.app.policy(pid)
        self.assertTrue(info["shared_path"].endswith("shared-domains.jsonc"))
        self.assertIn("allowedDomains", info["shared_text"])
        result = self.app.set_policy(pid, {"shared_text": json.dumps(
            {"allowedDomains": ["shared.example"]})})
        self.assertIn("shared.example", result["shared_text"])
        self.assertTrue(result["shared_present"])
        with self.assertRaises(occommon.OcError):
            self.app.set_policy(pid, {"shared_text": "{ not json"})

    def test_edit_shared_domains_runs_the_editor(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        with mock.patch.dict(os.environ, {"VISUAL": "", "EDITOR": "true"}), \
                mock.patch.object(ocdash.subprocess, "Popen") as popen:
            result = self.app.edit_policy(pid, "shared")
        self.assertTrue(popen.called)
        self.assertTrue(result["path"].endswith("shared-domains.jsonc"))

    def test_changed_flag_when_the_policy_moved_on_from_the_run(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        occommon.write_project_files(Path(directory))
        run = ocdash.Run(None, "pw")
        run.state = "running"
        run.settings_digest = occommon.policy_digest(Path(directory))
        self.app.manager.runs[pid] = run
        self.assertFalse(self.app.manager.info(self.app.find(pid))["changed"])
        self.app.set_policy(pid, {"allow_domains": ["new.example"]})
        self.assertTrue(self.app.manager.info(self.app.find(pid))["changed"])

    def test_changed_flag_notices_a_hand_edited_policy(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        occommon.write_project_files(Path(directory))
        run = ocdash.Run(None, "pw")
        run.state = "running"
        run.settings_digest = occommon.policy_digest(Path(directory))
        self.app.manager.runs[pid] = run
        self.assertFalse(self.app.manager.info(self.app.find(pid))["changed"])
        # An edit straight to the source file is noticed too (not only a save).
        occommon.set_policy_text(Path(directory), json.dumps(
            {"network": {"allowedDomains": ["hand.example"]}}))
        self.assertTrue(self.app.manager.info(self.app.find(pid))["changed"])

    def test_log_tail_without_a_log_is_empty(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        self.assertEqual(self.app.log_tail(pid), {"log": ""})


class MoveTests(CaseWithConfig):
    """The dashboard's move/rename action: it stops the server, moves the folder
    on disk and follows it in the project list."""

    def setUp(self):
        super().setUp()
        self.directory = self.make_dir("proj")
        self.info = self.app.add_project(str(self.directory))
        self.pid = self.info["id"]

    def test_rename_keeps_data_and_port(self):
        marker = self.directory / ".opencode-local" / "marker"
        marker.write_text("keep me")
        target = self.base / "work" / "renamed"
        info = self.app.move_project(self.pid, str(target))
        self.assertEqual(info["path"], str(target.resolve()))
        self.assertEqual(info["name"], "renamed")
        self.assertFalse(self.directory.exists())
        self.assertTrue((target / ".opencode-local" / "marker").exists())
        self.assertEqual(info["port"], self.info["port"])
        self.assertEqual([p["path"] for p in self.app.store.projects],
                         [str(target.resolve())])
        self.assertEqual(info["id"], ocdash.project_id(str(target.resolve())))
        self.assertNotEqual(info["id"], self.pid)

    def test_move_into_a_subfolder(self):
        destination = self.directory.parent / "dest"
        destination.mkdir()
        target = destination / "proj"
        info = self.app.move_project(self.pid, str(target))
        self.assertEqual(info["path"], str(target.resolve()))
        self.assertTrue((target / ".opencode-local").is_dir())

    def test_move_carries_the_log_over(self):
        log = ocdash.LOG_DIR / f"{self.pid}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("server output")
        target = self.base / "work" / "renamed"
        info = self.app.move_project(self.pid, str(target))
        self.assertFalse(log.exists())
        self.assertEqual((ocdash.LOG_DIR / f"{info['id']}.log").read_text(),
                         "server output")

    def test_move_to_the_same_path_is_a_noop(self):
        info = self.app.move_project(self.pid, str(self.directory.resolve()))
        self.assertEqual(info["path"], self.info["path"])
        self.assertTrue(self.directory.is_dir())

    def test_move_rejects_an_existing_target(self):
        existing = self.make_dir("taken")
        with self.assertRaises(ocdash.UserError):
            self.app.move_project(self.pid, str(existing))
        self.assertTrue(self.directory.is_dir())

    def test_move_rejects_outside_the_roots(self):
        outside = self.base / "outside"
        outside.mkdir()
        with self.assertRaises(ocdash.UserError):
            self.app.move_project(self.pid, str(outside / "proj"))
        self.assertTrue(self.directory.is_dir())

    def test_move_rejects_a_hidden_name(self):
        with self.assertRaises(ocdash.UserError):
            self.app.move_project(self.pid, str(self.base / "work" / ".hidden"))

    def test_move_rejects_a_relative_path(self):
        with self.assertRaises(ocdash.UserError):
            self.app.move_project(self.pid, "relative/name")

    def test_move_rejects_moving_into_itself(self):
        with self.assertRaises(ocdash.UserError):
            self.app.move_project(self.pid, str(self.directory / "inner"))

    def test_move_refuses_while_locked(self):
        lock = occommon.acquire_lock(self.directory / ".opencode-local", "tui")
        try:
            with self.assertRaises(ocdash.UserError):
                self.app.move_project(self.pid, str(self.base / "work" / "renamed"))
        finally:
            lock.release()
        self.assertTrue(self.directory.is_dir())

    def test_move_refuses_while_its_own_server_runs(self):
        # This dashboard's server holds the same lock (mode "server"), so an open
        # project cannot be moved out from under it either.
        lock = occommon.acquire_lock(self.directory / ".opencode-local", "server")
        try:
            with self.assertRaises(ocdash.UserError):
                self.app.move_project(self.pid, str(self.base / "work" / "renamed"))
        finally:
            lock.release()
        self.assertTrue(self.directory.is_dir())

    def test_move_drops_a_finished_run(self):
        run = ocdash.Run(None, "pw")
        run.state = "stopped"
        self.app.manager.runs[self.pid] = run
        info = self.app.move_project(self.pid, str(self.base / "work" / "renamed"))
        self.assertNotIn(self.pid, self.app.manager.runs)
        self.assertNotIn(info["id"], self.app.manager.runs)

    def test_move_missing_directory(self):
        shutil.rmtree(self.directory)
        with self.assertRaises(ocdash.UserError):
            self.app.move_project(self.pid, str(self.base / "work" / "renamed"))

    def test_move_unknown_project(self):
        with self.assertRaises(ocdash.UserError):
            self.app.move_project("0" * 12, str(self.base / "work" / "renamed"))


class TranscriptTests(CaseWithConfig):
    def setUp(self):
        super().setUp()
        self.directory = self.make_dir("proj")
        self.pid = self.app.add_project(str(self.directory))["id"]
        self.sid = write_session_db(self.directory)

    def test_sessions_listing(self):
        data = self.app.transcript_sessions(self.pid)
        self.assertEqual([s["id"] for s in data["sessions"]], [self.sid])
        self.assertIn("updated", data["sessions"][0])

    def test_sessions_listing_without_a_database(self):
        empty = self.make_dir("empty")
        pid = self.app.add_project(str(empty))["id"]
        with self.assertRaises(ocdash.UserError):
            self.app.transcript_sessions(pid)

    def test_html_handoff_and_retrieval(self):
        result = self.app.transcript_handoff(self.pid, self.sid, "html")
        self.assertTrue(result["url"].startswith("/transcript/"))
        key = result["url"].rsplit("/", 1)[1]
        body, content_type, filename = self.app.get_transcript(key)
        self.assertEqual(content_type, "text/html; charset=utf-8")
        self.assertIsNone(filename)
        self.assertIn(b"<h4>Answer</h4>", body)
        self.assertNotIn(b'class="tool"', body)  # hidden by default

    def test_tool_calls_can_be_included(self):
        result = self.app.transcript_handoff(self.pid, self.sid, "html",
                                             tools=True)
        key = result["url"].rsplit("/", 1)[1]
        body, _, _ = self.app.get_transcript(key)
        self.assertIn(b'class="tool"', body)
        self.assertIn(b"file body", body)

    def test_unknown_session_raises(self):
        with self.assertRaises(ocdash.UserError):
            self.app.transcript_handoff(self.pid, "ses_missing", "html")

    def test_bad_format_raises(self):
        with self.assertRaises(ocdash.UserError):
            self.app.transcript_handoff(self.pid, self.sid, "docx")

    def test_pdf_handoff(self):
        def fake(html_path, pdf_path, engine=None):
            Path(pdf_path).write_bytes(b"%PDF-1.4 test")
            return "fake", None

        with mock.patch.object(octranscript, "html_to_pdf", fake):
            result = self.app.transcript_handoff(self.pid, self.sid, "pdf")
        key = result["url"].rsplit("/", 1)[1]
        body, content_type, filename = self.app.get_transcript(key)
        self.assertEqual(content_type, "application/pdf")
        self.assertEqual(body, b"%PDF-1.4 test")
        self.assertTrue(filename.endswith(".pdf"))

    def test_pdf_without_a_converter_raises(self):
        with mock.patch.object(octranscript, "html_to_pdf",
                               lambda *a, **k: (None, ["chromium: no"])):
            with self.assertRaises(ocdash.UserError):
                self.app.transcript_handoff(self.pid, self.sid, "pdf")

    def test_unknown_handoff_key_is_gone(self):
        self.assertIsNone(self.app.get_transcript("a" * 22))


class HttpTests(CaseWithConfig):
    def setUp(self):
        super().setUp()
        self.port = self.app.port
        self.httpd = ocdash.ThreadingHTTPServer(("127.0.0.1", self.port),
                                                ocdash.Handler)
        self.httpd.app = self.app
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close)

    def _close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def raw(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True)
        for key, value in {"Host": f"127.0.0.1:{self.port}",
                           **(headers or {})}.items():
            conn.putheader(key, value)
        conn.endheaders(body)
        response = conn.getresponse()
        data = response.read()
        response_headers = dict(response.getheaders())
        conn.close()
        return response.status, data, response_headers

    def test_ping_sets_security_headers(self):
        status, body, headers = self.raw("GET", "/api/ping")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"app": "ocweb-dashboard"})
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")

    def test_index_is_html_with_a_csp(self):
        status, body, headers = self.raw("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<!doctype html>", body.lower())
        self.assertIn("default-src 'none'",
                      headers.get("Content-Security-Policy", ""))

    def test_api_requires_a_token(self):
        self.assertEqual(self.raw("GET", "/api/state")[0], 401)
        self.assertEqual(self.raw(
            "GET", "/api/state", {"Authorization": "Bearer secret"})[0], 200)

    def test_unknown_path_is_404(self):
        self.assertEqual(self.raw("GET", "/nope")[0], 404)

    def test_wrong_host_is_403(self):
        self.assertEqual(
            self.raw("GET", "/api/ping", {"Host": "evil.example"})[0], 403)

    def test_post_requires_json(self):
        status, _, _ = self.raw(
            "POST", "/api/projects",
            {"Authorization": "Bearer secret", "Content-Type": "text/plain",
             "Content-Length": "2"}, b"{}")
        self.assertEqual(status, 415)

    def test_oversized_body_is_413(self):
        status, _, _ = self.raw(
            "POST", "/api/projects",
            {"Authorization": "Bearer secret",
             "Content-Type": "application/json",
             "Content-Length": str(ocdash.MAX_BODY + 1)})
        self.assertEqual(status, 413)

    def _project_with_db(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        return pid, write_session_db(directory)

    def test_transcript_endpoints_require_a_token(self):
        pid, _ = self._project_with_db()
        self.assertEqual(self.raw("GET", f"/api/projects/{pid}/sessions")[0], 401)
        status, _, _ = self.raw("POST", f"/api/projects/{pid}/transcript",
                                {"Content-Type": "application/json",
                                 "Content-Length": "2"}, b"{}")
        self.assertEqual(status, 401)

    def test_sessions_and_transcript_through_http(self):
        pid, sid = self._project_with_db()
        auth = {"Authorization": "Bearer secret"}
        status, body, _ = self.raw("GET", f"/api/projects/{pid}/sessions", auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["sessions"][0]["id"], sid)

        payload = json.dumps({"session": sid, "format": "html"}).encode()
        status, body, _ = self.raw(
            "POST", f"/api/projects/{pid}/transcript",
            {**auth, "Content-Type": "application/json",
             "Content-Length": str(len(payload))}, payload)
        self.assertEqual(status, 200)
        url = json.loads(body)["url"]
        # The hand-off link is reached by ordinary navigation, so it is not
        # Bearer-protected; its unguessable key protects it instead.
        status, body, headers = self.raw("GET", url)
        self.assertEqual(status, 200)
        self.assertIn(b"<h4>Answer</h4>", body)
        self.assertIn("style-src 'unsafe-inline'",
                      headers.get("Content-Security-Policy", ""))

    def test_unknown_transcript_link_is_404(self):
        self.assertEqual(self.raw("GET", "/transcript/" + "a" * 22)[0], 404)

    def test_move_through_http(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        target = str((self.base / "work" / "renamed").resolve())
        payload = json.dumps({"path": target}).encode()
        status, body, _ = self.raw(
            "POST", f"/api/projects/{pid}/move",
            {"Authorization": "Bearer secret", "Content-Type": "application/json",
             "Content-Length": str(len(payload))}, payload)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["path"], target)

    def test_move_is_post_only(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        status = self.raw("GET", f"/api/projects/{pid}/move",
                          {"Authorization": "Bearer secret"})[0]
        self.assertEqual(status, 404)

    def test_transcript_tools_toggle_through_http(self):
        pid, sid = self._project_with_db()
        payload = json.dumps({"session": sid, "format": "html",
                              "tools": True}).encode()
        status, body, _ = self.raw(
            "POST", f"/api/projects/{pid}/transcript",
            {"Authorization": "Bearer secret", "Content-Type": "application/json",
             "Content-Length": str(len(payload))}, payload)
        self.assertEqual(status, 200)
        url = json.loads(body)["url"]
        _, served, _ = self.raw("GET", url)
        self.assertIn(b'class="tool"', served)


if __name__ == "__main__":
    unittest.main()
