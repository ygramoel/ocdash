#!/usr/bin/env python3
"""Render an OpenCode session transcript (from an ocdash project) to PDF.

    octranscript.py [PROJECT]                 # list sessions, then prompt
    octranscript.py [PROJECT] --session ses_…  # render one session
    octranscript.py --list                    # just list sessions
    octranscript.py --format md               # write Markdown instead of PDF

Sessions live in the project's private storage
(<project>/.opencode-local/data/opencode/opencode.db), so this reads them
directly and needs neither the sandbox nor the server's per-run password. The
database is opened read-only from a private copy, so it is safe to run while the
project is open in the browser or TUI.

Output formats: `md`, `html`, and `pdf`. PDF is produced by the first available
converter (weasyprint, wkhtmltopdf, or a headless Chromium-family browser); if
none is installed, the HTML is kept and opened in your browser, where you can
print to PDF yourself.

Like the browser view, the transcript renders the assistant's Markdown and omits
tool calls; pass --tools to include them.
"""

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import occommon
from occommon import OcError, PRIVATE_NAME

# Exits with a readable message (see occommon.sqlite3_hint) when this Python
# was built without sqlite3, instead of a bare ModuleNotFoundError.
sqlite3 = occommon.require_sqlite3()

DB_RELPATH = Path("data") / "opencode" / "opencode.db"

# Messages that are OpenCode bookkeeping rather than part of the conversation.
SKIP_TYPES = {"synthetic", "idle"}
SYSTEM_TYPES = {"system"}


# ------------------------------------------------------------------ database


def project_db_path(project, override):
    if override:
        db = Path(override).expanduser()
        if not db.is_file():
            raise OcError(f"database not found: {db}")
        return db
    private = project / PRIVATE_NAME
    db = private / DB_RELPATH
    if not db.is_file():
        raise OcError(
            f"no OpenCode database in {project} (looked for {db}); "
            f"has this project been opened with ocdash/ocweb/octui?")
    return db


def open_readonly(db):
    """Open the database read-only without touching the live one.

    A running server holds the database in WAL mode; copying the database and
    its sidecar files to a private directory lets us read a consistent snapshot
    and leaves the live files untouched."""
    tmp = tempfile.mkdtemp(prefix="octranscript-")
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(db) + suffix)
        if src.exists():
            shutil.copy2(src, Path(tmp) / (db.name + suffix))
    con = sqlite3.connect(Path(tmp) / db.name)
    con.row_factory = sqlite3.Row
    return con, tmp


def list_sessions(con):
    rows = con.execute(
        "select id, title, agent, model, parent_id, directory, "
        "time_created, time_updated from session_v2 "
        "where parent_id is null order by time_updated desc")
    return [dict(r) for r in rows]


def load_session(con, session_id):
    session = con.execute(
        "select * from session_v2 where id = ?", (session_id,)).fetchone()
    if session is None:
        raise OcError(f"no such session: {session_id}")
    messages = con.execute(
        "select id, type, seq, data from session_message "
        "where session_id = ? order by seq", (session_id,))
    messages = [dict(m) for m in messages]
    attach_part_rows(con, session_id, messages)
    return dict(session), messages


def _table_exists(con, name):
    return con.execute(
        "select 1 from sqlite_master where type = 'table' and name = ?",
        (name,)).fetchone() is not None


def attach_part_rows(con, session_id, messages):
    """Give each assistant message its parts from `session_part` when it has
    none inline.

    OpenCode's experimental `part_rows` (the `20261029002625_session_part`
    migration) writes every assistant part as its own row and leaves the
    message's `content` empty. The row's `type` and `call_id` mirror the part's
    own `type` (and a tool's `id`); `data` is the part object as it used to sit
    inline, so it is handed to `build_turns` unchanged. Older databases have no
    `session_part` table at all, which just means every part is inline."""
    if not _table_exists(con, "session_part"):
        return
    rows = con.execute(
        "select message_id, type, call_id, data from session_part "
        "where session_id = ? order by message_id, ordinal", (session_id,))
    by_message = {}
    for row in rows:
        try:
            part = json.loads(row["data"])
        except (TypeError, ValueError):
            continue
        if not isinstance(part, dict):
            continue
        part.setdefault("type", row["type"])
        if part.get("type") == "tool":
            part.setdefault("id", row["call_id"])
        by_message.setdefault(row["message_id"], []).append(part)
    for message in messages:
        if message["type"] != "assistant" or not by_message.get(message["id"]):
            continue
        try:
            data = json.loads(message["data"])
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("content"):
            continue
        message["parts"] = by_message[message["id"]]


def list_sessions_for(project):
    """List a project's top-level sessions, newest first (reads its database).

    Shared by the command line and the dashboard; raises OcError when the
    project has no OpenCode database."""
    con, tmp = open_readonly(project_db_path(project, None))
    try:
        return list_sessions(con)
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)


def read_session(project, session_id):
    """Return (session, messages) for one session of a project, or raise
    OcError if there is no database or no such session."""
    con, tmp = open_readonly(project_db_path(project, None))
    try:
        return load_session(con, session_id)
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ rendering


def _text_blocks(content):
    """Flatten a tool part's content list into text, noting files."""
    out = []
    for part in content or []:
        if part.get("type") == "text":
            out.append(part.get("text", ""))
        elif part.get("type") == "file":
            out.append(f"[file: {part.get('mime') or part.get('uri', '')}]")
    return "\n".join(out).strip()


def truncate(text, limit):
    if limit and len(text) > limit:
        return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"
    return text


def build_turns(messages, include_reasoning, include_tools, tool_output):
    turns = []
    current = None

    def new_turn(user=None):
        nonlocal current
        current = {"user": user, "items": []}
        turns.append(current)

    for msg in messages:
        mtype = msg["type"]
        if mtype in SKIP_TYPES:
            continue
        try:
            data = json.loads(msg["data"])
        except (TypeError, ValueError):
            continue

        if mtype == "user":
            new_turn(user={"text": data.get("text", ""),
                           "files": data.get("files") or []})
            continue

        if mtype in SYSTEM_TYPES:
            current = current or None
            if current is None:
                new_turn()
            current["items"].append({"kind": "system", "text": data.get("text", "")})
            continue

        if mtype == "shell":
            if current is None:
                new_turn()
            current["items"].append({
                "kind": "shell",
                "command": data.get("command", ""),
                "exit": data.get("exit"),
                "output": (data.get("output") or {}).get("output", ""),
            })
            continue

        if mtype == "assistant":
            if current is None:
                new_turn()
            # `content` is the inline parts; only when it is empty does the
            # part-rows fallback apply (see attach_part_rows).
            for part in data.get("content") or msg.get("parts") or []:
                ptype = part.get("type")
                if ptype == "text":
                    text = part.get("text", "")
                    if text.strip():
                        current["items"].append({"kind": "text", "text": text})
                elif ptype == "reasoning":
                    if include_reasoning:
                        current["items"].append(
                            {"kind": "reasoning", "text": part.get("text", "")})
                elif ptype == "tool":
                    if not include_tools:
                        continue
                    state = part.get("state", {})
                    error = state.get("error") or {}
                    current["items"].append({
                        "kind": "tool",
                        "name": part.get("name", "tool"),
                        "status": state.get("status", ""),
                        "input": state.get("input"),
                        "output": truncate(_text_blocks(state.get("content")),
                                           tool_output),
                        "error": error.get("message") if error else None,
                    })
    return turns


def _fence(text):
    longest = max((len(r) for r in _runs(text, "`")), default=0)
    backticks = "`" * max(3, longest + 1)
    return f"{backticks}\n{text}\n{backticks}"


def _runs(text, char):
    runs, count = [], 0
    for ch in text:
        if ch == char:
            count += 1
        else:
            if count:
                runs.append(char * count)
            count = 0
    if count:
        runs.append(char * count)
    return runs


def _blockquote(text):
    return "\n".join("> " + line if line else ">" for line in text.splitlines())


# --- Markdown subset for HTML/PDF output -----------------------------------
#
# Assistant text is Markdown. This renders the constructs that show up in
# practice (headings, bold/italic, inline and fenced code, links, lists,
# blockquotes, rules and GFM pipe tables). It is deliberately small: no
# footnotes or nested lists. Headings are shifted down two levels so a model's
# `##` stays below the transcript's own turn/section headings.

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_HR_RE = re.compile(r"^ {0,3}([-*_])(?:\s*\1){2,}\s*$")
_UL_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def _emphasis(text):
    s = html.escape(text)
    s = _LINK_RE.sub(r'<a href="\2">\1</a>', s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"__(.+?)__", r"<strong>\1</strong>", s)
    s = re.sub(r"\*(.+?)\*", r"<em>\1</em>", s)
    s = re.sub(r"(?<!\w)_([^_]+?)_(?!\w)", r"<em>\1</em>", s)
    return s


def _inline(text):
    parts, pos = [], 0
    for match in _INLINE_CODE_RE.finditer(text):
        parts.append(_emphasis(text[pos:match.start()]))
        parts.append("<code>" + html.escape(match.group(1)) + "</code>")
        pos = match.end()
    parts.append(_emphasis(text[pos:]))
    return "".join(parts)


def _is_block_start(line):
    return bool(_FENCE_RE.match(line) or _HEADING_RE.match(line)
                or _HR_RE.match(line) or _UL_RE.match(line)
                or _OL_RE.match(line) or line.lstrip().startswith(">"))


def _collect_list(lines, index, regex):
    items = []
    while index < len(lines):
        match = regex.match(lines[index])
        if match:
            items.append(match.group(1).strip())
            index += 1
        elif items and lines[index][:1] in (" ", "\t") and lines[index].strip():
            items[-1] += " " + lines[index].strip()
            index += 1
        else:
            break
    return items, index


def _split_row(line):
    """Split a table row into cells on unescaped pipes, dropping the outer
    pipes and unescaping \\| inside a cell."""
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    return [cell.replace("\\|", "|").strip()
            for cell in re.split(r"(?<!\\)\|", text)]


def _is_delimiter_row(line):
    """True for a GFM table separator such as `|---|:--:|---:|`."""
    if "|" not in line:
        return False
    cells = _split_row(line)
    return bool(cells) and all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def _is_table_start(lines, index):
    return (index + 1 < len(lines) and "|" in lines[index]
            and _is_delimiter_row(lines[index + 1]))


def _cell_class(delimiter_cell):
    left = delimiter_cell.startswith(":")
    right = delimiter_cell.endswith(":")
    if left and right:
        return ' class="ta-c"'
    if right:
        return ' class="ta-r"'
    return ""


def _render_table(lines, index):
    """Render a header row, delimiter row and body rows as an HTML table."""
    header = _split_row(lines[index])
    classes = [_cell_class(cell) for cell in _split_row(lines[index + 1])]
    index += 2
    body = []
    while (index < len(lines) and lines[index].strip()
           and "|" in lines[index] and not _is_block_start(lines[index])):
        body.append(_split_row(lines[index]))
        index += 1

    def cell(tag, text, column):
        style = classes[column] if column < len(classes) else ""
        return f"<{tag}{style}>{_inline(text)}</{tag}>"

    out = ['<table class="md"><thead><tr>']
    out += [cell("th", value, col) for col, value in enumerate(header)]
    out.append("</tr></thead><tbody>")
    for row in body:
        out.append("<tr>")
        out += [cell("td", row[col] if col < len(row) else "", col)
                for col in range(len(header))]
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out), index


def markdown_to_html(text):
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out, i, count = [], 0, len(lines)
    while i < count:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            close = re.compile(r"^\s*" + re.escape(marker[0]) +
                               "{%d,}\s*$" % len(marker))
            i += 1
            body = []
            while i < count and not close.match(lines[i]):
                body.append(lines[i])
                i += 1
            i += 1  # skip the closing fence
            out.append("<pre><code>" + html.escape("\n".join(body)) +
                       "</code></pre>")
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            level = min(6, len(heading.group(1)) + 2)
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            i += 1
            continue
        if _HR_RE.match(line):
            out.append("<hr>")
            i += 1
            continue
        if line.lstrip().startswith(">"):
            quoted = []
            while i < count and lines[i].lstrip().startswith(">"):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append("<blockquote>" + markdown_to_html("\n".join(quoted)) +
                       "</blockquote>")
            continue
        if _is_table_start(lines, i):
            table_html, i = _render_table(lines, i)
            out.append(table_html)
            continue
        for tag, regex in (("ul", _UL_RE), ("ol", _OL_RE)):
            if regex.match(line):
                items, i = _collect_list(lines, i, regex)
                out.append(f"<{tag}>" +
                           "".join(f"<li>{_inline(item)}</li>" for item in items) +
                           f"</{tag}>")
                break
        else:
            para = []
            while (i < count and lines[i].strip()
                   and not _is_block_start(lines[i])
                   and not _is_table_start(lines, i)):
                para.append(lines[i].strip())
                i += 1
            out.append("<p>" + "<br>\n".join(_inline(p) for p in para) + "</p>")
    return "\n".join(out)


def to_markdown(session, turns):
    model = session.get("model")
    try:
        model = json.loads(model).get("id", model)
    except (TypeError, ValueError):
        pass
    lines = [f"# {session.get('title') or session.get('id')}", ""]
    lines += [
        f"- **Session:** `{session.get('id')}`",
        f"- **Directory:** `{session.get('directory')}`",
        f"- **Agent:** {session.get('agent') or '—'}",
        f"- **Model:** {model or '—'}",
        f"- **Created:** {stamp(session.get('time_created'))}",
        f"- **Updated:** {stamp(session.get('time_updated'))}",
        "",
    ]
    for index, turn in enumerate(turns, 1):
        lines.append(f"## Turn {index}")
        lines.append("")
        if turn["user"] is not None:
            user = turn["user"]
            lines.append("### User")
            lines.append("")
            lines.append(_blockquote(user["text"].strip()) or ">")
            for att in user["files"]:
                name = att.get("filename") or att.get("path") or att.get("uri", "file")
                lines.append(f"> _attachment: {name}_")
            lines.append("")
        for item in turn["items"]:
            kind = item["kind"]
            if kind in ("text", "reasoning", "system"):
                if kind == "reasoning":
                    lines.append("### Reasoning")
                elif kind == "system":
                    lines.append("### System")
                else:
                    lines.append("### Assistant")
                lines.append("")
                lines.append(item["text"].strip())
                lines.append("")
            elif kind == "shell":
                lines.append("### Shell")
                lines.append("")
                lines.append(_fence("$ " + item["command"]))
                if item["output"].strip():
                    lines.append("")
                    lines.append(_fence(item["output"].rstrip()))
                if item["exit"] is not None:
                    lines.append("")
                    lines.append(f"_exit code: {item['exit']}_")
                lines.append("")
            elif kind == "tool":
                status = f" ({item['status']})" if item["status"] else ""
                lines.append(f"### Tool: `{item['name']}`{status}")
                lines.append("")
                if item["input"] is not None:
                    lines.append("Input:")
                    lines.append("")
                    lines.append(_fence(json.dumps(item["input"], indent=2,
                                                   ensure_ascii=False)))
                    lines.append("")
                if item["error"]:
                    lines.append(f"**Error:** {item['error']}")
                    lines.append("")
                if item["output"]:
                    lines.append("Output:")
                    lines.append("")
                    lines.append(_fence(item["output"]))
                    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def stamp(ms):
    if not ms:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))


CSS = """
:root { color-scheme: light; }
body { font: 15px/1.55 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
       color: #1b1f24; margin: 0; }
main { max-width: 46rem; margin: 0 auto; padding: 2.5rem 1.5rem; }
h1 { font-size: 1.6rem; margin: 0 0 .6rem; }
h2 { font-size: 1.15rem; margin: 2.2rem 0 .8rem; padding-bottom: .3rem;
     border-bottom: 1px solid #d8dee4; }
h3 { font-size: .95rem; margin: 1.4rem 0 .4rem; color: #57606a;
     text-transform: uppercase; letter-spacing: .04em; }
.meta { color: #57606a; font-size: .85rem; margin: 0 0 1.5rem; }
.meta code { background: #f0f2f5; padding: .05em .3em; border-radius: 4px; }
.user { background: #f3f6ff; border-left: 3px solid #6b8afd;
        padding: .6rem 1rem; border-radius: 0 6px 6px 0; white-space: pre-wrap; }
.user .att { display: block; color: #57606a; font-size: .85rem; margin-top: .3rem; }
p { margin: .5rem 0; }
h4, h5, h6 { margin: 1.1rem 0 .35rem; line-height: 1.3; }
h4 { font-size: 1.02rem; }
h5 { font-size: .95rem; }
h6 { font-size: .9rem; }
ul, ol { margin: .5rem 0; padding-left: 1.5rem; }
li { margin: .15rem 0; }
blockquote { margin: .6rem 0; padding: .1rem 0 .1rem 1rem;
             border-left: 3px solid #d8dee4; color: #57606a; }
hr { border: none; border-top: 1px solid #d8dee4; margin: 1.2rem 0; }
a { color: #0969da; }
table.md { border-collapse: collapse; margin: .7rem 0; font-size: .9rem; }
table.md th, table.md td { border: 1px solid #d8dee4; padding: .3rem .55rem;
                           text-align: left; vertical-align: top; }
table.md th { background: #f0f2f5; font-weight: 600; }
table.md .ta-c { text-align: center; }
table.md .ta-r { text-align: right; }
code { background: #f0f2f5; padding: .05em .3em; border-radius: 4px; font-size: .85em; }
pre code { background: none; padding: 0; font-size: inherit; }
pre { background: #f6f8fa; border: 1px solid #e4e8ed; border-radius: 6px;
      padding: .7rem .9rem; overflow-x: auto; font-size: .82rem;
      white-space: pre-wrap; word-break: break-word; }
pre.command { background: #1b1f24; color: #e6edf3; border-color: #1b1f24; }
.reasoning p, .system p { color: #57606a; }
.tool .status { color: #57606a; font-weight: normal; text-transform: none;
                letter-spacing: 0; }
.error { color: #c0392b; }
@media print {
  main { max-width: none; padding: 0; }
  h2 { break-after: avoid; }
  pre, .user, .tool { break-inside: avoid; }
  table.md tr { break-inside: avoid; }
}
@page { margin: 1.6cm; }
"""


def to_html(session, turns, title=None):
    e = html.escape
    model = session.get("model")
    try:
        model = json.loads(model).get("id", model)
    except (TypeError, ValueError):
        pass
    out = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>{e(title or session.get('title') or session.get('id'))}</title>",
        f"<style>{CSS}</style></head><body><main>",
        f"<h1>{e(session.get('title') or session.get('id'))}</h1>",
        f'<p class="meta">Session <code>{e(session.get("id"))}</code> · '
        f"{e(session.get('directory') or '')}<br>"
        f"Agent {e(session.get('agent') or '—')} · Model {e(model or '—')} · "
        f"Created {e(stamp(session.get('time_created')))} · "
        f"Updated {e(stamp(session.get('time_updated')))}</p>",
    ]
    for index, turn in enumerate(turns, 1):
        out.append(f"<h2>Turn {index}</h2>")
        if turn["user"] is not None:
            user = turn["user"]
            out.append("<h3>User</h3>")
            out.append(f'<div class="user">{e(user["text"].strip())}')
            for att in user["files"]:
                name = att.get("filename") or att.get("path") or att.get("uri", "file")
                out.append(f'<span class="att">attachment: {e(name)}</span>')
            out.append("</div>")
        for item in turn["items"]:
            kind = item["kind"]
            if kind in ("text", "reasoning", "system"):
                label = {"text": "Assistant", "reasoning": "Reasoning",
                         "system": "System"}[kind]
                out.append(f"<h3>{label}</h3>")
                out.append(f'<div class="{kind}">'
                           f'{markdown_to_html(item["text"].strip())}</div>')
            elif kind == "shell":
                out.append("<h3>Shell</h3>")
                out.append(f'<pre class="command">{e("$ " + item["command"])}</pre>')
                if item["output"].strip():
                    out.append(f'<pre>{e(item["output"].rstrip())}</pre>')
                if item["exit"] is not None:
                    out.append(f'<p class="meta">exit code: {item["exit"]}</p>')
            elif kind == "tool":
                status = f'<span class="status"> ({e(item["status"])})</span>' if item["status"] else ""
                out.append(f'<div class="tool"><h3>Tool: {e(item["name"])}{status}</h3>')
                if item["input"] is not None:
                    out.append(f'<pre>{e(json.dumps(item["input"], indent=2, ensure_ascii=False))}</pre>')
                if item["error"]:
                    out.append(f'<p class="error">Error: {e(item["error"])}</p>')
                if item["output"]:
                    out.append(f'<pre>{e(item["output"])}</pre>')
                out.append("</div>")
    out.append("</main></body></html>")
    return "\n".join(out)


# ----------------------------------------------------------------- converters

# Order of preference when no engine is forced.
PDF_ENGINES = ("weasyprint", "wkhtmltopdf", "chromium")
CHROMIUM_BROWSERS = ("chromium", "chromium-browser", "google-chrome",
                     "google-chrome-stable", "brave-browser", "microsoft-edge")
# Chromium's --print-to-pdf is the most fragile of the three engines: builds
# disagree on whether the new headless mode honours it, and a wrapper (snap,
# flatpak) can exit 0 without writing anything. So each browser is tried once
# per mode, and its stderr is kept -- with --print-to-pdf it is the only
# explanation for a run that produced no file.
CHROMIUM_HEADLESS = ("--headless=new", "--headless")


def _chromium_argv(browser, headless, profile, uri, pdf_path):
    return [browser, headless, "--disable-gpu", "--no-sandbox",
            "--disable-dev-shm-usage", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions",
            f"--user-data-dir={profile}", "--no-pdf-header-footer",
            f"--print-to-pdf={pdf_path}", uri]


def _pdf_candidates(html_path, pdf_path, engine=None):
    """List (name, argv, profile) converters to try, in preference order.

    A non-None `engine` (one of PDF_ENGINES) restricts the list to that engine.
    Each Chromium-family entry gets a throwaway profile directory that the
    caller must remove; other entries carry profile=None. A Chromium browser is
    listed once per headless mode, because builds disagree on which one honours
    --print-to-pdf."""
    wpath, ppath = str(html_path), str(pdf_path)
    uri = Path(wpath).resolve().as_uri()
    candidates = []
    if engine in (None, "weasyprint") and shutil.which("weasyprint"):
        candidates.append(("weasyprint", ["weasyprint", wpath, ppath], None))
    if engine in (None, "wkhtmltopdf") and shutil.which("wkhtmltopdf"):
        candidates.append(("wkhtmltopdf", ["wkhtmltopdf", "--quiet",
                                           "--enable-local-file-access",
                                           wpath, ppath], None))
    if engine in (None, "chromium"):
        for browser in CHROMIUM_BROWSERS:
            if not shutil.which(browser):
                continue
            for headless in CHROMIUM_HEADLESS:
                profile = tempfile.mkdtemp(prefix="octranscript-chrome-")
                candidates.append((f"{browser} {headless}",
                                   _chromium_argv(browser, headless, profile,
                                                  uri, ppath), profile))
    return candidates


def _converter_error(name, proc):
    """The reason a converter failed, with its own output appended.

    A Chromium that exits 0 without writing says why on stderr (a missing
    --print-to-pdf support, a confined output path, ...); discarding it leaves
    only "produced no output file", which cannot be acted on."""
    detail = " ".join((proc.stderr or proc.stdout or "").split())
    if proc.returncode != 0:
        message = f"{name}: exited with code {proc.returncode}"
    else:
        message = f"{name}: produced no output file"
    return f"{message}: {detail[:400]}" if detail else message


def html_to_pdf(html_path, pdf_path, engine=None):
    """Convert HTML to PDF, trying each candidate in turn.

    A candidate counts as successful only if it exits cleanly *and* leaves a
    non-empty file at `pdf_path`, so a converter that exits 0 without writing
    (or writes nothing) falls through to the next one. Returns
    (converter_name, None) on success, or (None, [errors]) if none worked; each
    error carries the converter's own output."""
    errors = []
    candidates = _pdf_candidates(html_path, pdf_path, engine)
    if not candidates:
        if engine:
            errors.append(f"{engine}: not installed")
        return None, errors
    pdf = Path(pdf_path)
    try:
        for name, argv, profile in candidates:
            try:
                proc = subprocess.run(argv, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True)
                if (proc.returncode == 0 and pdf.is_file()
                        and pdf.stat().st_size > 0):
                    return name, None
                errors.append(_converter_error(name, proc))
            except OSError as exc:
                errors.append(f"{name}: {exc}")
    finally:
        # Remove every profile, including those of candidates never reached.
        for _, _, profile in candidates:
            if profile:
                shutil.rmtree(profile, ignore_errors=True)
    return None, errors


def open_in_browser(path):
    for opener in ("xdg-open", "open"):
        if shutil.which(opener):
            subprocess.Popen([opener, str(path)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    return False


# ----------------------------------------------------------------------- main


def choose_session(sessions, requested):
    if requested:
        for session in sessions:
            if session["id"] == requested or session["id"].startswith(requested):
                return session["id"]
        raise OcError(f"no session matching: {requested}")
    if not sessions:
        raise OcError("this project has no sessions")
    if len(sessions) == 1 or not sys.stdin.isatty():
        if len(sessions) > 1:
            raise OcError(
                "several sessions; pass --session ID or run interactively:\n"
                + "\n".join(f"  {s['id']}  {s['title'] or ''}" for s in sessions))
        return sessions[0]["id"]
    print("Sessions (newest first):")
    for index, session in enumerate(sessions, 1):
        print(f"  {index:>2}. {stamp(session['time_updated'])}  "
              f"{session['title'] or '(untitled)'}  [{session['id']}]")
    while True:
        answer = input("Choose a session [1]: ").strip() or "1"
        try:
            choice = int(answer)
            if 1 <= choice <= len(sessions):
                return sessions[choice - 1]["id"]
        except ValueError:
            for session in sessions:
                if session["id"] == answer or session["id"].startswith(answer):
                    return session["id"]
        print("Enter a number from the list, or a session id.")


def safe_name(text, fallback):
    keep = "".join(c if c.isalnum() or c in " -_." else "-" for c in text).strip()
    keep = "-".join(keep.split())
    return (keep[:60] or fallback)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", nargs="?", type=Path, default=Path.cwd(),
                        help="project directory (default: current directory)")
    parser.add_argument("-s", "--session", metavar="ID",
                        help="session id (or unique prefix); omit to choose")
    parser.add_argument("-l", "--list", action="store_true",
                        help="list sessions and exit")
    parser.add_argument("-f", "--format", choices=("md", "html", "pdf"),
                        default="pdf", help="output format (default: pdf)")
    parser.add_argument("-o", "--out", type=Path,
                        help="output file (default: alongside the project)")
    parser.add_argument("--pdf-engine", choices=PDF_ENGINES,
                        help="force a PDF converter (default: first available "
                             "of weasyprint, wkhtmltopdf, chromium)")
    parser.add_argument("--db", metavar="PATH",
                        help="read this OpenCode database instead of the project's")
    parser.add_argument("--reasoning", action="store_true",
                        help="include the model's reasoning text")
    parser.add_argument("--tools", action="store_true",
                        help="include tool calls and their output "
                             "(off by default, like the browser)")
    parser.add_argument("--tool-output", type=int, default=2000, metavar="N",
                        help="max characters of each tool's output (0 = all)")
    parser.add_argument("--system", action="store_true",
                        help="include system/instruction messages")
    parser.add_argument("--no-open", action="store_true",
                        help="do not open the result in a browser")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])

    try:
        if args.db:
            db = project_db_path(None, args.db)
            default_dir = Path(args.db).expanduser().resolve().parent
        else:
            project = occommon.resolve_project(args.project)
            db = project_db_path(project, None)
            default_dir = project
    except OcError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    con, tmp = open_readonly(db)
    try:
        sessions = list_sessions(con)
        if args.list:
            for session in sessions:
                print(f"{session['id']}  {stamp(session['time_updated'])}  "
                      f"{session['title'] or '(untitled)'}")
            return 0
        try:
            session_id = choose_session(sessions, args.session)
        except OcError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        session, messages = load_session(con, session_id)
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)

    turns = build_turns(messages,
                        include_reasoning=args.reasoning,
                        include_tools=args.tools,
                        tool_output=args.tool_output)

    stem = safe_name(session.get("title") or "", session["id"])
    if args.out:
        out = args.out.expanduser()
    else:
        out = Path.cwd() / f"{stem}.{args.format}"
    out.parent.mkdir(parents=True, exist_ok=True)

    if args.format == "md":
        out.write_text(to_markdown(session, turns), encoding="utf-8")
        print(f"Wrote {out}")
        return 0

    html_text = to_html(session, turns)
    if args.format == "html":
        out.write_text(html_text, encoding="utf-8")
        print(f"Wrote {out}")
        if not args.no_open and open_in_browser(out):
            print("Opened in your browser; use Print → Save as PDF.")
        return 0

    # PDF: render HTML, then convert.
    html_path = out.with_suffix(".html")
    html_path.write_text(html_text, encoding="utf-8")
    converter, errors = html_to_pdf(html_path, out, engine=args.pdf_engine)
    if converter:
        print(f"Wrote {out} (via {converter})")
        html_path.unlink(missing_ok=True)
        return 0
    print("Could not produce a PDF:", file=sys.stderr)
    for line in errors:
        print(f"  - {line}", file=sys.stderr)
    print(f"Wrote {html_path}; open it and use Print → Save as PDF.")
    if not args.no_open:
        open_in_browser(html_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
