"""Unit tests for octranscript: reading a project's session database and
rendering a transcript to Markdown/HTML.

These run anywhere. A tiny OpenCode-shaped database (only the tables and
columns octranscript reads) is written into a temporary project, so no real
OpenCode or sandbox is involved.
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
