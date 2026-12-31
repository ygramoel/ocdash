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
import sqlite3
import subprocess
import sys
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


def write_project_db(project, projects, sessions=()):
    """Write a minimal OpenCode database with the tables the move repair touches.

    ``projects`` are ``{"id", "worktree", "vcs"?, "name"?}`` and ``sessions``
    are ``{"id", "project_id", "directory", "path"?, "title"?}``. Only the
    columns ocdash's repair reads are present."""
    db = Path(project) / ".opencode-local" / "data" / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(
        """
        create table project (
            id text primary key, worktree text not null, vcs text, name text,
            time_archived integer);
        create table session_v2 (
            id text primary key, project_id text not null, directory text,
            path text, title text);
        create table permission (id text primary key, project_id text not null);
        create table worktree (project_id text not null, directory text not null);
        create table project_directory (
            project_id text not null, directory text not null);
        """)
    for project_row in projects:
        con.execute("insert into project (id, worktree, vcs, name) values (?,?,?,?)",
                    (project_row["id"], project_row["worktree"],
                     project_row.get("vcs"), project_row.get("name")))
    for session in sessions:
        con.execute("insert into session_v2 values (?,?,?,?,?)",
                    (session["id"], session["project_id"], session["directory"],
                     session.get("path", ""), session.get("title")))
    con.commit()
    con.close()
    return db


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

    def test_every_project_route_is_matched_by_the_url_pattern(self):
        # The pattern is built from PROJECT_ROUTES; a route that is not matched
        # here would be unroutable (the class of bug that broke Open once).
        for name in ocdash.PROJECT_ROUTES:
            path = f"/api/projects/{'a' * 12}/{name}"
            self.assertIsNotNone(ocdash.PROJECT_ACTION.fullmatch(path), path)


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

    def test_add_gives_a_copy_its_own_port(self):
        # A copy inherits the port file; it must not also inherit the browser
        # origin, so a copy is added on a fresh port even though nothing else is
        # using the saved one.
        with mock.patch.dict(os.environ,
                             {"XDG_CONFIG_HOME": str(self.base / "host")}):
            source = self.base / "source"           # not under the roots, not added
            source.mkdir()
            occommon.ensure_private(source)
            occommon.sync_identity(source)           # an id and host metadata
            port = support.free_port()
            (source / ".opencode-local/port").write_text(f"{port}\n")
            copy = self.base / "work" / "copy"       # under the dashboard root
            shutil.copytree(source, copy)
            self.assertNotEqual(self.app.add_project(str(copy))["port"], port)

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

    def test_policy_command_round_trip(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        result = self.app.set_policy(pid, {"allow_commands": ["git push origin docs"],
                                           "deny_commands": ["npm publish"]})
        self.assertEqual(result["allow_commands"], ["git push origin docs"])
        self.assertEqual(result["deny_commands"], ["npm publish"])
        self.assertEqual(self.app.policy(pid)["deny_commands"], ["npm publish"])

    def test_resolved_policy_uses_fence(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        env = support.stub_path_env()
        env["XDG_CONFIG_HOME"] = str(self.config_dir)
        with mock.patch.dict(os.environ, env, clear=True):
            result = self.app.resolved_policy(pid)
        self.assertIn("filesystem", result)
        self.assertEqual(result["network"]["allowedDomains"], ["example.com"])
        self.assertEqual(result["commands"]["deny"], ["git push"])

    def test_open_check_is_ready_with_a_writable_policy(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        env = support.stub_path_env()
        env["XDG_CONFIG_HOME"] = str(self.config_dir)
        with mock.patch.dict(os.environ, env, clear=True):
            result = self.app.open_check(pid)
        self.assertTrue(result["ok"], result["problems"])

    def test_open_check_refuses_the_desktop_app_before_opening_a_tab(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        env = support.stub_path_env()
        env["XDG_CONFIG_HOME"] = str(self.config_dir)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("ocdash.opencode_version",
                           return_value="opencode-rune 2.7.0 (stable)"):
            result = self.app.open_check(pid)
        self.assertFalse(result["ok"])
        # The same words a failed start would have used, so the two paths agree.
        self.assertIn(ocdash.desktop_opencode_error(), result["problems"])

    def test_open_check_refuses_without_write_access(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        env = support.stub_path_env()
        env["XDG_CONFIG_HOME"] = str(self.config_dir)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(occommon, "resolved_policy",
                                  return_value={"filesystem": {"allowWrite": ["/elsewhere"]}}):
            result = self.app.open_check(pid)
        self.assertFalse(result["ok"])
        self.assertTrue(any("write" in p.lower() for p in result["problems"]))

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


class RepointTests(CaseWithConfig):
    """Moving a plain (non-git) project re-keys its OpenCode database, so the
    project keeps its name and sessions. A git project needs nothing: OpenCode
    keys it by something other than the directory and repairs it itself."""

    def setUp(self):
        super().setUp()
        self.directory = self.make_dir("proj")
        self.old = str(self.directory.resolve())
        self.target = self.base / "work" / "renamed"
        self.new = str(self.target.resolve())
        self.old_id = ocdash._sha1_directory(self.old)
        self.new_id = ocdash._sha1_directory(self.new)
        self.pid = self.app.add_project(str(self.directory))["id"]

    def db(self):
        return sqlite3.connect(self.target / ".opencode-local/data/opencode/"
                               "opencode.db")

    def test_rekeys_a_plain_project(self):
        write_project_db(self.directory,
                         [{"id": self.old_id, "worktree": self.old}],
                         [{"id": "ses_1", "project_id": self.old_id,
                           "directory": self.old, "title": "Greeting"}])
        self.app.move_project(self.pid, str(self.target))
        con = self.db()
        self.assertEqual(con.execute("select id, worktree from project").fetchall(),
                         [(self.new_id, self.new)])
        self.assertEqual(
            con.execute("select project_id, directory from session_v2").fetchone(),
            (self.new_id, self.new))
        con.close()

    def test_moves_sessions_in_subdirectories(self):
        write_project_db(self.directory,
                         [{"id": self.old_id, "worktree": self.old}],
                         [{"id": "ses_1", "project_id": self.old_id,
                           "directory": self.old + "/sub"}])
        self.app.move_project(self.pid, str(self.target))
        con = self.db()
        self.assertEqual(
            con.execute("select directory from session_v2").fetchone()[0],
            self.new + "/sub")
        con.close()

    def test_moves_the_per_id_shell_and_snapshot_dirs(self):
        write_project_db(self.directory,
                         [{"id": self.old_id, "worktree": self.old}])
        data = self.directory / ".opencode-local/data/opencode"
        (data / "shell" / self.old_id).mkdir(parents=True)
        (data / "shell" / self.old_id / "marker").write_text("x")
        snapshot = data / "snapshot" / self.old_id / ocdash._sha1_path(self.old)
        snapshot.mkdir(parents=True)
        (snapshot / "obj").write_text("y")
        self.app.move_project(self.pid, str(self.target))
        new_data = self.target / ".opencode-local/data/opencode"
        self.assertTrue((new_data / "shell" / self.new_id / "marker").exists())
        self.assertTrue((new_data / "snapshot" / self.new_id
                         / ocdash._sha1_path(self.new) / "obj").exists())
        self.assertFalse((new_data / "shell" / self.old_id).exists())
        self.assertFalse((new_data / "snapshot" / self.old_id).exists())

    def test_leaves_a_git_identity_alone(self):
        write_project_db(self.directory,
                         [{"id": "a" * 40, "worktree": self.old, "vcs": "git"}],
                         [{"id": "ses_1", "project_id": "a" * 40,
                           "directory": self.old}])
        self.app.move_project(self.pid, str(self.target))
        con = self.db()
        self.assertEqual(
            con.execute("select id, worktree from project").fetchone(),
            ("a" * 40, self.old))
        self.assertEqual(
            con.execute("select project_id from session_v2").fetchone()[0], "a" * 40)
        con.close()

    def test_does_not_clobber_an_existing_target_project(self):
        write_project_db(self.directory,
                         [{"id": self.old_id, "worktree": self.old},
                          {"id": self.new_id, "worktree": self.new}])
        self.app.move_project(self.pid, str(self.target))
        con = self.db()
        ids = {row[0] for row in con.execute("select id from project")}
        self.assertEqual(ids, {self.old_id, self.new_id})
        con.close()

    def test_without_a_database_the_move_still_works(self):
        info = self.app.move_project(self.pid, str(self.target))
        self.assertEqual(info["path"], self.new)
        self.assertTrue((self.target / ".opencode-local").is_dir())

    def test_folds_an_earlier_location_on_move(self):
        gone = str(self.base / "work" / "gone")  # a folder that no longer exists
        write_project_db(self.directory,
                         [{"id": self.old_id, "worktree": self.old},
                          {"id": ocdash._sha1_directory(gone), "worktree": gone}],
                         [{"id": "ses_old", "project_id": ocdash._sha1_directory(gone),
                           "directory": gone, "title": "old"}])
        self.app.move_project(self.pid, str(self.target))
        con = self.db()
        self.assertEqual(
            {row[0] for row in con.execute(
                "select id from project where time_archived is null")},
            {self.new_id})
        self.assertEqual(
            con.execute("select project_id, directory from session_v2 "
                        "where id='ses_old'").fetchone(), (self.new_id, self.new))
        self.assertIsNotNone(con.execute(
            "select time_archived from project where id=?",
            (ocdash._sha1_directory(gone),)).fetchone()[0])
        con.close()


class OrphanRepairTests(CaseWithConfig):
    """Sessions that OpenCode still files under an earlier location of a plain
    project: the dashboard reports them, and Repair folds them in."""

    def setUp(self):
        super().setUp()
        self.directory = self.make_dir("proj")
        self.path = str(self.directory.resolve())
        self.id = ocdash._sha1_directory(self.path)
        self.gone = str(self.base / "work" / "gone")
        self.gone_id = ocdash._sha1_directory(self.gone)
        self.pid = self.app.add_project(str(self.directory))["id"]

    def write_db(self):
        return write_project_db(
            self.directory,
            [{"id": self.id, "worktree": self.path},
             {"id": self.gone_id, "worktree": self.gone}],
            [{"id": "ses_old", "project_id": self.gone_id, "directory": self.gone,
              "title": "old"}])

    def orphans(self):
        info = next(p for p in self.app.state()["projects"] if p["id"] == self.pid)
        return info["orphans"]

    def test_state_reports_orphans(self):
        self.write_db()
        self.assertEqual(self.orphans(), {"count": 1, "paths": [self.gone]})

    def test_no_orphans_when_all_sessions_are_current(self):
        write_project_db(self.directory, [{"id": self.id, "worktree": self.path}],
                         [{"id": "ses_1", "project_id": self.id, "directory": self.path}])
        self.assertEqual(self.orphans()["count"], 0)

    def test_a_copy_still_counts_as_an_earlier_location(self):
        # The source folder still exists (this is a copy): the database still
        # belongs to one project, so the copied rows are this project's own.
        (self.base / "work" / "gone").mkdir()
        self.write_db()
        self.assertEqual(self.orphans(), {"count": 1, "paths": [self.gone]})

    def test_a_git_identity_is_never_an_orphan(self):
        write_project_db(self.directory,
                         [{"id": self.id, "worktree": self.path},
                          {"id": "a" * 40, "worktree": self.gone, "vcs": "git"}],
                         [{"id": "ses_1", "project_id": "a" * 40,
                           "directory": self.gone}])
        self.assertEqual(self.orphans()["count"], 0)

    def test_git_identity_supersedes_the_directory_identity(self):
        # `git init` gives the same path a new (git) id while the sessions stay
        # under the directory id: they are reported, and Repair folds them in.
        write_project_db(self.directory,
                         [{"id": self.id, "worktree": self.path},
                          {"id": "a" * 40, "worktree": self.path, "vcs": "git"}],
                         [{"id": "ses_1", "project_id": self.id,
                           "directory": self.path, "title": "before git"}])
        self.assertEqual(self.orphans(), {"count": 1, "paths": [self.path]})
        self.assertEqual(self.app.repair_project(self.pid)["sessions"], 1)
        con = sqlite3.connect(self.directory / ".opencode-local/data/opencode/"
                              "opencode.db")
        self.assertEqual(
            con.execute("select project_id from session_v2").fetchone()[0], "a" * 40)
        self.assertIsNotNone(con.execute(
            "select time_archived from project where id=?",
            (self.id,)).fetchone()[0])
        con.close()
        self.assertEqual(self.orphans()["count"], 0)

    def test_several_git_identities_are_left_alone(self):
        # More than one git id at the path: OpenCode's precedence decides, so we
        # do not guess.
        write_project_db(self.directory,
                         [{"id": self.id, "worktree": self.path},
                          {"id": "a" * 40, "worktree": self.path, "vcs": "git"},
                          {"id": "b" * 40, "worktree": self.path, "vcs": "git"}],
                         [{"id": "ses_1", "project_id": self.id,
                           "directory": self.path}])
        self.assertEqual(self.orphans()["count"], 0)

    def test_repair_folds_sessions_in_and_archives(self):
        self.write_db()
        report = self.app.repair_project(self.pid)
        self.assertEqual(report["sessions"], 1)
        con = sqlite3.connect(self.directory / ".opencode-local/data/opencode/"
                              "opencode.db")
        self.assertEqual(
            con.execute("select project_id, directory from session_v2").fetchone(),
            (self.id, self.path))
        self.assertIsNotNone(con.execute(
            "select time_archived from project where id=?",
            (self.gone_id,)).fetchone()[0])
        con.close()
        self.assertEqual(self.orphans()["count"], 0)

    def test_repair_refuses_while_the_project_is_open(self):
        self.write_db()
        lock = occommon.acquire_lock(self.directory / ".opencode-local", "tui")
        try:
            with self.assertRaises(ocdash.UserError):
                self.app.repair_project(self.pid)
        finally:
            lock.release()

    def test_repair_with_nothing_to_do_raises(self):
        write_project_db(self.directory, [{"id": self.id, "worktree": self.path}])
        with self.assertRaises(ocdash.UserError):
            self.app.repair_project(self.pid)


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

    def test_project_check_route_is_reachable(self):
        # Regression: the route must be listed in PROJECT_ACTION, or the
        # dashboard's check-then-open gets "not found" and never opens.
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        env = support.stub_path_env()
        env["XDG_CONFIG_HOME"] = str(self.config_dir)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(occommon, "resolved_policy",
                                  return_value={"filesystem": {"allowWrite": ["."]}}):
            status, body, _ = self.raw(
                "POST", f"/api/projects/{pid}/check",
                {"Authorization": "Bearer secret",
                 "Content-Type": "application/json",
                 "Content-Length": "2"}, b"{}")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_wrong_method_on_a_project_route_is_404(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        self.assertEqual(self.raw(
            "GET", f"/api/projects/{pid}/check",
            {"Authorization": "Bearer secret"})[0], 404)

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

    def test_repair_is_post_only(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        status = self.raw("GET", f"/api/projects/{pid}/repair",
                          {"Authorization": "Bearer secret"})[0]
        self.assertEqual(status, 404)

    def test_repair_without_orphans_is_a_400(self):
        directory = self.make_dir("proj")
        pid = self.app.add_project(str(directory))["id"]
        status, body, _ = self.raw(
            "POST", f"/api/projects/{pid}/repair",
            {"Authorization": "Bearer secret", "Content-Type": "application/json",
             "Content-Length": "2"}, b"{}")
        self.assertEqual(status, 400)
        self.assertIn("nothing to repair", json.loads(body)["error"])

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


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config_home = Path(self.tmp.name)
        self.env = {"XDG_CONFIG_HOME": str(self.config_home),
                    "PATH": os.environ.get("PATH", "")}
        self._patch = mock.patch.object(ocdash, "CONFIG_DIR",
                                        self.config_home / "ocweb")
        self._patch.start()
        # The --check probe runs `opencode --version`; keep these tests off the
        # opencode this machine happens to have (tests that want a banner patch
        # opencode_version themselves, which wins while it is active).
        self._probe = mock.patch("ocdash.opencode_version", return_value=None)
        self._probe.start()

    def tearDown(self):
        self._probe.stop()
        self._patch.stop()
        self.tmp.cleanup()

    def test_finds_fence_and_opencode_configs_preferring_jsonc(self):
        fence_jsonc = self.config_home / "fence" / "fence.jsonc"
        fence_jsonc.parent.mkdir(parents=True)
        fence_jsonc.write_text("{}")
        (fence_jsonc.parent / "fence.json").write_text("{}")
        opencode = self.config_home / "opencode" / "opencode.json"
        opencode.parent.mkdir(parents=True)
        opencode.write_text("{}")
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(ocdash.fence_config_path(), fence_jsonc)
            self.assertEqual(ocdash.opencode_config_path(), opencode)

    def test_start_up_does_not_nag_about_missing_configs(self):
        # A missing config does not block the dashboard, so it is not repeated
        # on every start; it belongs in --check. A CI runner has none of the
        # sandbox tools, so stub the lookup to keep this about the config.
        with mock.patch("ocdash.shutil.which", return_value="/usr/bin/tool"), \
                mock.patch.dict(os.environ, self.env, clear=True):
            errors, warnings = ocdash.preflight()
        self.assertEqual(warnings, [])
        self.assertEqual(errors, [])

    def test_check_hints_name_the_missing_configs(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            _, warnings = ocdash.preflight(include_hints=True)
        text = "\n".join(warnings)
        self.assertIn("no Fence config", text)
        self.assertIn("no OpenCode config", text)
        # A missing provider is not fatal: OpenCode's free models still work, and
        # the hint has to say so rather than imply nothing can run.
        self.assertIn("free models", text)

    def test_check_hints_report_a_missing_root(self):
        (self.config_home / "ocweb").mkdir()
        (self.config_home / "ocweb" / "config.json").write_text(
            json.dumps({"port": 8750, "roots": [str(self.config_home / "gone")]}))
        with mock.patch.dict(os.environ, self.env, clear=True):
            _, warnings = ocdash.preflight(include_hints=True)
        self.assertTrue(any("does not exist" in line for line in warnings),
                        warnings)

    def test_missing_binaries_each_get_an_install_hint(self):
        def which(name):
            return None if name in ("bwrap", "fence", "opencode") else "/usr/bin/" + name
        with mock.patch("ocdash.shutil.which", side_effect=which), \
                mock.patch.dict(os.environ, self.env, clear=True):
            errors, _ = ocdash.preflight()
        self.assertEqual(len(errors), 1)
        text = errors[0]
        self.assertIn("not found in PATH: bwrap, fence, opencode", text)
        self.assertIn("fence: https://github.com/fencesandbox/fence", text)
        self.assertIn("opencode: install the OpenCode CLI (not the desktop app):",
                      text)
        self.assertIn("https://opencode.ai/v2/install", text)
        self.assertIn("npm install -g @opencode/cli", text)
        self.assertIn("bubblewrap", text)

    def test_install_hint_names_a_url_or_a_package(self):
        self.assertEqual(ocdash._install_hint("fence"),
                         "https://github.com/fencesandbox/fence")
        self.assertIn("bubblewrap", ocdash._install_hint("bwrap"))
        self.assertIn("socat", ocdash._install_hint("socat"))
        # https://opencode.ai/ leads with the desktop app, which cannot serve in
        # the sandbox, so the hint has to name the CLI installers.
        self.assertIn("not the desktop app", ocdash._install_hint("opencode"))

    def test_check_warns_when_opencode_is_the_desktop_app(self):
        with mock.patch("ocdash.shutil.which",
                        side_effect=lambda name: "/usr/bin/" + name), \
                mock.patch("ocdash.opencode_version",
                           return_value="opencode-rune 2.7.0 (stable)"), \
                mock.patch.dict(os.environ, self.env, clear=True):
            _, warnings = ocdash.preflight(include_hints=True)
        self.assertTrue(any("desktop app" in line for line in warnings), warnings)

    def test_a_normal_start_does_not_probe_opencode(self):
        # The probe spawns a process, so it belongs in --check only.
        with mock.patch("ocdash.shutil.which", return_value="/usr/bin/tool"), \
                mock.patch("ocdash.opencode_version") as probe, \
                mock.patch.dict(os.environ, self.env, clear=True):
            ocdash.preflight()
        probe.assert_not_called()


class _ExitedProcess:
    """A subprocess double for a server that has already exited with `code`."""

    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        return self.code


class DesktopOpencodeTests(unittest.TestCase):
    """A start that failed because PATH's `opencode` is the desktop app.

    OUTPUT is the failure the desktop app produces in the sandboxed server,
    captured from a real run: it wants a display, and the sandbox gives it none.
    """

    OUTPUT = (
        "event loop: OS windowing error: failed to connect to Wayland (OS "
        "windowing error: Wayland connect failed: no Wayland compositor socket "
        "available) and X11 (OS windowing error: X11 XcbConn::connect failed: "
        "xcb_connect failed (error 1))\n")

    def test_recognises_the_desktop_app(self):
        self.assertTrue(ocdash._looks_like_desktop_opencode(self.OUTPUT))

    def test_an_unrelated_log_is_not_the_desktop_app(self):
        for output in ("", None, "Error: could not resolve the policy\n",
                       # One marker alone is not enough: the message names both
                       # backends, and a stray mention should not match.
                       "xcb_connect failed (error 1)\n",
                       "the Wayland connect failed hint is in our docs\n"):
            self.assertFalse(ocdash._looks_like_desktop_opencode(output),
                             repr(output))

    def test_the_error_names_the_cause_and_the_cli(self):
        error = ocdash.start_failure_error(1, self.OUTPUT)
        self.assertEqual(error, ocdash.desktop_opencode_error())
        self.assertIn("desktop app", error)
        # The same two installers the missing-`opencode` hint offers.
        self.assertIn("https://opencode.ai/v2/install", error)
        self.assertIn("npm install -g @opencode/cli", error)

    def test_an_unrelated_exit_keeps_the_exit_code(self):
        self.assertEqual(ocdash.start_failure_error(1, "Fence: policy error\n"),
                         "server exited with code 1")

    def _failed_run(self, log_text):
        """A run whose server exited at once, with `log_text` in its log."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        logs = Path(tmp.name)
        pid = "deadbeef0000"
        (logs / f"{pid}.log").write_text(log_text)
        run = ocdash.Run(_ExitedProcess(1), "pw")
        with mock.patch.object(ocdash, "LOG_DIR", logs):
            ocdash.Manager()._watch({"id": pid, "port": support.free_port()}, run)
        return run

    def test_the_failed_run_is_reported_as_the_desktop_app(self):
        # The wiring, not just the decision: a run that dies immediately reads
        # the project's own log before it names the failure.
        run = self._failed_run(self.OUTPUT)
        self.assertEqual(run.state, "failed")
        self.assertEqual(run.error, ocdash.desktop_opencode_error())

    def test_a_failed_run_with_an_unrelated_log_keeps_the_code(self):
        self.assertEqual(self._failed_run("Fence: bad policy\n").error,
                         "server exited with code 1")


class DesktopOpencodeProbeTests(unittest.TestCase):
    """The `--check` probe: `opencode --version` can name the desktop build before
    a project is even opened, which the log signature above cannot."""

    DESKTOP = "/usr/bin/opencode"
    BANNER = "opencode-rune 2.7.0 (stable)"

    def test_a_desktop_banner_warns_and_names_the_cli(self):
        warning = ocdash.desktop_banner_warning(self.DESKTOP, self.BANNER)
        self.assertIn(self.DESKTOP, warning)
        self.assertIn(self.BANNER, warning)
        self.assertIn("https://opencode.ai/v2/install", warning)

    def test_a_banner_that_is_not_the_desktop_app_is_not_recognised(self):
        # The CLI's own banner, and anything unreadable: fail open, since a false
        # report would block nothing but would erode trust.
        for banner in ("opencode v2.7.0", "", None, "2.7.0", "(stable)"):
            self.assertFalse(ocdash._is_desktop_opencode_banner(banner),
                             repr(banner))
        self.assertTrue(ocdash._is_desktop_opencode_banner(self.BANNER))

    def test_the_path_probe_reports_only_the_desktop_build(self):
        with mock.patch("ocdash.shutil.which", return_value=self.DESKTOP), \
                mock.patch("ocdash.opencode_version", return_value=self.BANNER):
            self.assertEqual(ocdash.desktop_opencode_on_path(),
                             (self.DESKTOP, self.BANNER))
        with mock.patch("ocdash.shutil.which", return_value=self.DESKTOP), \
                mock.patch("ocdash.opencode_version",
                           return_value="opencode v2.7.0"):
            self.assertIsNone(ocdash.desktop_opencode_on_path())

    def test_no_probe_when_opencode_is_not_installed(self):
        with mock.patch("ocdash.shutil.which", return_value=None), \
                mock.patch("ocdash.opencode_version") as probe:
            self.assertIsNone(ocdash.desktop_opencode_on_path())
        probe.assert_not_called()

    def test_the_probe_reads_a_real_banner(self):
        # `--version` really is run as a subprocess; python is a stand-in that
        # answers it.
        banner = ocdash.opencode_version(sys.executable)
        self.assertTrue(banner and banner.lower().startswith("python"),
                        repr(banner))

    def test_a_probe_that_cannot_run_returns_none(self):
        self.assertIsNone(ocdash.opencode_version("/nonexistent/opencode"))
        with mock.patch("ocdash.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("opencode", 5)):
            self.assertIsNone(ocdash.opencode_version(self.DESKTOP))


if __name__ == "__main__":
    unittest.main()
