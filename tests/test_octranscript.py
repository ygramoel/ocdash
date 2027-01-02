"""Unit tests for octranscript: reading a project's session database and
rendering a transcript to Markdown/HTML.

These run anywhere. A tiny OpenCode-shaped database (only the tables and
columns octranscript reads) is written into a temporary project, so no real
OpenCode or sandbox is involved.
"""

import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401  (puts the repository root on sys.path)
import octranscript


def write_session_db(project, session_id="ses_test000000000000000000",
                     title="Test session"):
    """Write a minimal OpenCode database under `project` and return the id of
    the one session it holds. Shape mirrors the real schema (V2) for the
    columns octranscript reads."""
    data_dir = Path(project) / ".opencode-local" / "data" / "opencode"
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data_dir / "opencode.db")
    con.executescript(
        """
        create table session_v2 (
            id text primary key, project_id text, parent_id text, title text,
            agent text, model text, directory text,
            time_created integer, time_updated integer);
        create table session_message (
            id text primary key, session_id text, type text, seq integer,
            data text, time_created integer, time_updated integer);
        """)
    con.execute("insert into session_v2 values (?,?,?,?,?,?,?,?,?)",
                (session_id, "proj", None, title, "build",
                 json.dumps({"id": "test-model", "providerID": "test"}),
                 str(project), 1_700_000_000_000, 1_700_000_060_000))
    messages = [
        ("m1", "user", 1, {"text": "Hello there", "files": []}),
        ("m2", "assistant", 2, {"content": [
            {"type": "reasoning", "text": "thinking out loud"},
            {"type": "text", "text": "## Answer\n\nSome **bold** text."},
            {"type": "tool", "name": "read", "state": {
                "status": "completed", "input": {"path": "/x"},
                "content": [{"type": "text", "text": "file body"}]}},
        ]}),
    ]
    for mid, mtype, seq, data in messages:
        con.execute("insert into session_message values (?,?,?,?,?,?,?)",
                    (mid, session_id, mtype, seq, json.dumps(data), 0, 0))
    con.commit()
    con.close()
    return session_id


def write_part_rows_session_db(project, session_id="ses_parts00000000000000000"):
    """Like `write_session_db`, but with OpenCode's experimental `part_rows`:
    the assistant's parts are their own `session_part` rows and the message's
    own `content` is empty (the shape a real 2026-10 database has)."""
    write_session_db(project, session_id=session_id)
    db = Path(project) / ".opencode-local" / "data" / "opencode" / "opencode.db"
    con = sqlite3.connect(db)
    con.execute(
        """
        create table session_part (
            message_id text not null, session_id text not null,
            ordinal integer not null, type text not null, call_id text,
            time_created integer not null, time_updated integer not null,
            data text not null, primary key (message_id, ordinal));
        """)
    con.execute("update session_message set data = ? where id = 'm2'",
                (json.dumps({"content": []}),))
    parts = [
        (0, "reasoning", None,
         {"type": "reasoning", "text": "thinking out loud"}),
        (1, "text", None,
         {"type": "text", "text": "## Answer\n\nSome **bold** text."}),
        (2, "tool", "call_1",
         {"type": "tool", "id": "call_1", "name": "read",
          "state": {"status": "completed", "input": {"path": "/x"},
                    "content": [{"type": "text", "text": "file body"}]}}),
    ]
    for ordinal, ptype, call_id, data in parts:
        con.execute("insert into session_part values (?,?,?,?,?,?,?,?)",
                    ("m2", session_id, ordinal, ptype, call_id, 0, 0,
                     json.dumps(data)))
    con.commit()
    con.close()
    return session_id


class RenderTests(unittest.TestCase):
    def test_markdown_subset(self):
        html = octranscript.markdown_to_html(
            "## Title\n\n**bold** and *italic* and `code`\n\n- a\n- b\n\n> quote")
        self.assertIn("<h4>Title</h4>", html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn("<em>italic</em>", html)
        self.assertIn("<code>code</code>", html)
        self.assertIn("<ul>", html)
        self.assertIn("<blockquote>", html)

    def test_markdown_escapes_html(self):
        self.assertIn("&lt;script&gt;", octranscript.markdown_to_html("<script>"))

    def test_markdown_fenced_code_is_verbatim(self):
        html = octranscript.markdown_to_html("```\n**not bold**\n```")
        self.assertIn("**not bold**", html)
        self.assertNotIn("<strong>", html)

    def test_markdown_table_with_alignment(self):
        html = octranscript.markdown_to_html(
            "| L | C | R |\n|:--|:-:|--:|\n| a | **b** | c |")
        self.assertIn('<table class="md">', html)
        self.assertIn("<th>L</th>", html)
        self.assertIn('<th class="ta-c">C</th>', html)
        self.assertIn('<th class="ta-r">R</th>', html)
        self.assertIn('<td class="ta-c"><strong>b</strong></td>', html)
        self.assertIn('<td class="ta-r">c</td>', html)

    def test_pipe_line_without_a_delimiter_is_not_a_table(self):
        html = octranscript.markdown_to_html("| a | b |\nnot a table")
        self.assertNotIn("<table", html)
        self.assertIn("<p>", html)

    def test_table_cell_escapes_html(self):
        html = octranscript.markdown_to_html("| h |\n| - |\n| <x> |")
        self.assertIn("&lt;x&gt;", html)
        self.assertNotIn("<x>", html)

    def test_safe_name_strips_path_characters(self):
        name = octranscript.safe_name("Report: a/b", "fallback")
        self.assertNotIn("/", name)
        self.assertNotIn(":", name)
        self.assertEqual(octranscript.safe_name("", "fallback"), "fallback")


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        self.sid = write_session_db(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def test_list_sessions_for(self):
        sessions = octranscript.list_sessions_for(self.project)
        self.assertEqual([s["id"] for s in sessions], [self.sid])
        self.assertEqual(sessions[0]["title"], "Test session")

    def test_read_session(self):
        session, messages = octranscript.read_session(self.project, self.sid)
        self.assertEqual(session["title"], "Test session")
        self.assertEqual([m["type"] for m in messages], ["user", "assistant"])

    def test_missing_database_raises(self):
        with self.assertRaises(octranscript.OcError):
            octranscript.list_sessions_for(self.project / "nope")

    def test_unknown_session_raises(self):
        with self.assertRaises(octranscript.OcError):
            octranscript.read_session(self.project, "ses_missing")


class TurnTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        self.sid = write_session_db(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def _kinds(self, **options):
        _, messages = octranscript.read_session(self.project, self.sid)
        turns = octranscript.build_turns(messages, **options)
        return [item["kind"] for turn in turns for item in turn["items"]]

    def test_tools_and_reasoning_are_off_by_default(self):
        kinds = self._kinds(include_reasoning=False, include_tools=False,
                            tool_output=1000)
        self.assertIn("text", kinds)
        self.assertNotIn("tool", kinds)
        self.assertNotIn("reasoning", kinds)

    def test_tools_and_reasoning_can_be_included(self):
        kinds = self._kinds(include_reasoning=True, include_tools=True,
                            tool_output=1000)
        self.assertIn("tool", kinds)
        self.assertIn("reasoning", kinds)

    def test_html_renders_markdown_and_omits_tools(self):
        session, messages = octranscript.read_session(self.project, self.sid)
        turns = octranscript.build_turns(messages, include_reasoning=False,
                                         include_tools=False, tool_output=1000)
        html = octranscript.to_html(session, turns)
        self.assertIn("<h4>Answer</h4>", html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertNotIn('class="tool"', html)
        self.assertIn("Test session", html)


class PartRowsTests(unittest.TestCase):
    """OpenCode's `part_rows` stores assistant parts as their own
    `session_part` rows and leaves `content` inline-empty; the transcript must
    still show the reply, not only the question."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name)
        self.sid = write_part_rows_session_db(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def _kinds(self, **options):
        _, messages = octranscript.read_session(self.project, self.sid)
        turns = octranscript.build_turns(messages, **options)
        return [item for turn in turns for item in turn["items"]]

    def test_the_reply_is_read_from_session_part(self):
        items = self._kinds(include_reasoning=False, include_tools=False,
                            tool_output=1000)
        texts = [item["text"] for item in items if item["kind"] == "text"]
        self.assertTrue(any("## Answer" in text for text in texts), texts)
        self.assertFalse(any(item["kind"] == "reasoning" for item in items))

    def test_tool_parts_come_from_the_rows_too(self):
        items = self._kinds(include_reasoning=False, include_tools=True,
                            tool_output=1000)
        tools = [item for item in items if item["kind"] == "tool"]
        self.assertEqual([t["name"] for t in tools], ["read"])
        self.assertEqual(tools[0]["output"], "file body")

    def test_a_database_without_session_part_still_reads(self):
        project = Path(self.tmp.name) / "older"
        project.mkdir()
        sid = write_session_db(project)
        _, messages = octranscript.read_session(project, sid)
        turns = octranscript.build_turns(messages, include_reasoning=False,
                                         include_tools=False, tool_output=1000)
        texts = [i["text"] for t in turns for i in t["items"] if i["kind"] == "text"]
        self.assertTrue(any("Answer" in t for t in texts), texts)


class PdfConverterTests(unittest.TestCase):
    """The converter list and the fall-through, without a real browser: only
    chromium is faked onto the PATH, so the Chromium candidates are the only
    ones built."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.html = self.dir / "t.html"
        self.html.write_text("<p>hi</p>")
        self.pdf = self.dir / "t.pdf"

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _which(names):
        return lambda name: f"/usr/bin/{name}" if name in names else None

    def test_each_browser_is_tried_in_both_headless_modes(self):
        with mock.patch.object(octranscript.shutil, "which",
                               self._which({"chromium", "google-chrome"})):
            candidates = octranscript._pdf_candidates(self.html, self.pdf)
        try:
            self.assertEqual([c[0] for c in candidates], [
                "chromium --headless=new", "chromium --headless",
                "google-chrome --headless=new", "google-chrome --headless"])
            for _, argv, profile in candidates:
                self.assertTrue(profile)
                self.assertIn(f"--print-to-pdf={self.pdf}", argv)
        finally:
            for _, _, profile in candidates:
                shutil.rmtree(profile, ignore_errors=True)

    def test_forced_engine_list_is_restricted(self):
        with mock.patch.object(octranscript.shutil, "which",
                               self._which({"chromium", "weasyprint"})):
            candidates = octranscript._pdf_candidates(self.html, self.pdf,
                                                      engine="chromium")
        for _, _, profile in candidates:
            shutil.rmtree(profile, ignore_errors=True)
        self.assertTrue(candidates)
        self.assertTrue(all("chromium" in c[0] for c in candidates))

    def test_falls_back_to_the_legacy_headless_flag(self):
        def fake_run(argv, **kwargs):
            if argv[1] == "--headless=new":
                return subprocess.CompletedProcess(argv, 0, "", "no printing")
            Path(self.pdf).write_text("%PDF")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(octranscript.shutil, "which",
                               self._which({"chromium"})), \
                mock.patch.object(octranscript.subprocess, "run", fake_run):
            name, errors = octranscript.html_to_pdf(self.html, self.pdf)
        self.assertEqual(name, "chromium --headless")
        self.assertIsNone(errors)

    def test_a_run_that_writes_nothing_keeps_the_browsers_own_words(self):
        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "", "confined: cannot write")

        with mock.patch.object(octranscript.shutil, "which",
                               self._which({"chromium"})), \
                mock.patch.object(octranscript.subprocess, "run", fake_run):
            name, errors = octranscript.html_to_pdf(self.html, self.pdf)
        self.assertIsNone(name)
        self.assertEqual(len(errors), 2)
        self.assertIn("produced no output file", errors[0])
        self.assertIn("confined: cannot write", errors[0])

    def test_a_crashing_converter_reports_its_exit_code(self):
        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 5, "", "Trace/breakpoint trap")

        with mock.patch.object(octranscript.shutil, "which",
                               self._which({"chromium"})), \
                mock.patch.object(octranscript.subprocess, "run", fake_run):
            _, errors = octranscript.html_to_pdf(self.html, self.pdf)
        self.assertIn("exited with code 5", errors[0])
        self.assertIn("Trace/breakpoint trap", errors[0])


if __name__ == "__main__":
    unittest.main()
