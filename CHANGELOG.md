# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- ocdash no longer wraps Fence in an outer `bwrap --tmpfs /tmp`. The wrapper
  kept Fence's `-p` port bridge from sharing the host's `/tmp`, but a nested
  unprivileged user namespace is refused on systems that restrict them (Ubuntu
  24.04+/Mint 22+), where the wrapper stopped the sandbox from starting at all.
  `TMPDIR` now points at a short per-project directory under the system temp
  directory, so Fence shares only that directory and the host `/tmp` (and the
  sockets in it, for example X11) stays hidden. The project lock's file
  descriptor is passed to Fence itself instead of to `bwrap --sync-fd`.
- The missing-`opencode` hint now names the CLI's installers instead of
  <https://opencode.ai>, which offers the desktop app just as prominently. The
  desktop app's Linux packages install a command called `opencode` too, but it is
  a GUI: it needs a display, which the sandbox deliberately does not provide, so
  it cannot serve there.
- A wrong `opencode` is now named instead of showing only an exit code, and as
  early as it can be acted on: `ocdash.py --check` warns at start-up, and **Open**
  refuses in the dashboard row rather than opening a tab that fails. Both read
  `opencode --version`, which separates the two builds (`opencode-rune …` versus
  `opencode v…`); neither runs on a plain start, because the probe spawns a
  process. Should a start get that far and die, its log is read for the Wayland/X11
  windowing failure and reported as the desktop app.
- The README no longer tells you to put your provider key inline in
  `~/.profile`, which is world-readable by default: it shows a mode-600 file that
  your shell sources, the `stat` check that catches a `755` home directory, and
  the narrower alternative of a wrapper that fetches the key from a keyring or
  `pass` for the dashboard only.
- The "no OpenCode config" hint no longer reads as though nothing can run: it
  presents OpenCode's free models as a fine way to start, and copies the example
  config into place the way the missing-Fence hint already did. Adding a provider
  is an edit on the host, and the hint now says so — the sandbox lets the agent
  read that config, never write it — instead of suggesting `opencode auth login`,
  which on the host writes to `~/.local/share/opencode/auth.json`: ocdash points
  OpenCode's data directory into the project, and the sandbox does not mount
  `~/.local/share` at all, so a host-side login never reaches a project's agent.
  The design notes record the free-model run as measured, and the example policy
  and the README say which domains it needs.
- The advisory snapshot the agent reads at session start now says what its lists
  *mean*, not just what is in them: whether reads are denied by default (and so
  whether the Read list is the whole allowlist), the read-only system and
  tooling paths Fence adds on its own, that a write outside the project is
  read-only, what a blocked action actually looks like from inside (a hidden
  directory lists as empty, without an error), and that the sandbox has its own
  private `/tmp`. The old text listed the rules without the semantics, which
  left the agent unable to tell a policy denial from a missing file.

### Fixed

- A project whose OpenCode config ocdash does not own (a hand-written
  `opencode.jsonc`, or an `opencode.json` it did not write) no longer silently
  loses the agent's pointer to the enforced-policy snapshot. The launchers print
  a warning and the dashboard shows it in the project row; the sandbox itself is
  unaffected, so the start is not refused.
- PDF export keeps the converter's own error output and retries a
  Chromium-family browser with the legacy `--headless` when `--headless=new`
  writes no file. Discarding stderr left a bare "produced no output file", which
  said nothing about *why* — the one thing a browser that exits 0 without
  printing can still tell you.
- Session transcripts show the assistant's replies again on a project whose
  database uses OpenCode's experimental `part_rows` layout
  (`20261029002625_session_part`): the parts are their own `session_part` rows
  and the message's `content` is empty, so both the dashboard's **View**/PDF and
  `octranscript.py` rendered only the questions. The reader now falls back to
  the rows, and still reads a database without that table.

## [0.9.0] - 2026-12-30

### Added

- `ocdash.py` checks its sandbox tools at start-up and stops with a clear
  message if one (`bwrap`, `fence`, `opencode`, `socat`) is missing, naming where
  to get it (the package manager for `bubblewrap` and `socat`; the project URL
  for `fence` and `opencode`). The fuller checklist — missing config files, no
  provider, a `roots` entry that does not exist — is `ocdash.py --check`, which
  exits with no side effects, so it is not repeated on every start.
- **Opening a project is checked first.** A project that cannot start is
  reported in its dashboard row instead of opening a tab that shows an opaque
  error after up to 30 s. What is refused: a missing binary, a Fence policy that
  does not resolve, or one that does not let the agent write the project
  (OpenCode keeps its database under the project). The start page now shows the
  server's log tail while a slow start is in progress and on failure; `ocweb.py`
  and `octui.py` run the same check before starting.
- A project can now add **command rules** to its host-side policy
  (`~/.config/ocdash/projects/<id>/policy.jsonc`): `command.deny` blocks a
  command in the project, and `command.allow` permits one the shared config
  denies. Fence checks `allow` before `deny`, so a project can carve a narrow
  exception out of a strict global rule (allow `git push origin docs` while the
  shared config denies `git push`). Also on the command line, as
  `--allow-command` / `--deny-command` for `ocweb.py` and `octui.py`.
- The advisory snapshot the agent reads at session start (the host-side
  `enforced-policy.md`, exposed read-only into the sandbox) and the dashboard's
  **Show resolved rules** view now include Fence's command policy, so a denied
  command such as `git push` is visible rather than only implied by the network
  allowlist.

### Fixed

- `ocdash.py` and `octranscript.py` now print an actionable message when the
  Python running them has no `sqlite3` module (a bare `ModuleNotFoundError: No
  module named '_sqlite3'`, common for a Python built from source without the
  SQLite development files) instead of a traceback.
- The launchers now check for `socat` alongside `bwrap`, `fence` and `opencode`.
  Fence needs it to build its network bridge, so a missing `socat` used to make
  a project fail with a confusing sandbox error instead of naming the missing
  tool.

## [0.8.0] - 2026-12-29

### Added

- The dashboard notices when a project's OpenCode sessions are still filed under
  a different path — an earlier name (after a move made by hand or with an older
  ocdash) or the original of a copy. The project's status shows how many sessions
  are affected, with a tooltip, and **Repair** (in the new **⋯** overflow menu)
  moves them to the current path. A **Move** now folds such locations in
  automatically. The old entries are archived, not deleted, so nothing is lost.
- Access, Log and Repair now live in a per-project **⋯** overflow menu, so the
  button row stays short.

### Fixed

- A copy of a project is now added on its own port instead of the copied one, so
  it no longer shares the original's browser origin (which could make the copy's
  tab show the original project).
- A project move no longer leaves the `snapshot/<old id>/` directory behind when
  moving the project's snapshot store emptied it.

## [0.7.1] - 2026-12-29

### Fixed

- The Config dialog's policy editor no longer rejects a trailing comma before `]`
  or `}`, and a parse error now points at the line **as written** (comment lines
  used to shift the reported number). The scaffolding templates show a quoted
  example for each list, so a bare hostname is not mistaken for a valid entry.
- Moving a plain (non-git) project left its OpenCode project — and its sessions —
  named after the old path, so the renamed folder still showed the old name in
  OpenCode. The move now follows the change into the project's own OpenCode
  database (its id, worktree, sessions, permissions and directory rows, plus the
  per-id `shell`/`snapshot` folders). Git projects are unaffected: OpenCode keys
  them independently of the path and repairs them itself.

## [0.7.0] - 2026-12-20

### Security

- The per-project Fence policy is now generated on the **host**
  (`~/.config/ocdash/projects/<id>/fence.jsonc`) and passed to Fence with
  `--settings`, and every policy-feeding project file is placed in Fence's
  `denyWrite`. Previously the policy lived in `<project>/fence.json`, inside the
  directory the agent can write, so an agent could rewrite its own confinement
  (or drop a `fence.jsonc`) for the next run — a persistent sandbox escape.

### Changed

- Per-project access is edited host-side and is no longer written into the
  project: the dashboard's **Config** dialog, `ocweb.py` and `octui.py` write the
  host-side `policy.jsonc` and mirror the derived `<project>/opencode.json`. A
  project's id lives in `<project>/.opencode-local/project-id`; the host records
  its path, so a filesystem copy is forked to a new id while a move keeps it.
- The derived `<project>/opencode.json` now also carries an `instructions` entry
  pointing at the host-side snapshot of the resolved policy (exposed to the
  sandbox read-only), so the agent can see what it may access.
- See [`docs/design-host-side-policy.md`](docs/design-host-side-policy.md).

### Added

- The dashboard's Config dialog shows the host policy file path and an **Open in
  editor** action (`$VISUAL`/`$EDITOR`, else `xdg-open`), and a project row warns
  when the Fence base policy does not let the agent write the project.
- The resolved-policy snapshot is written host-side and exposed to the sandbox
  read-only (`fence --expose-host-path`), so the agent can read it but not tamper
  with it; the derived `opencode.json` points its `instructions` at it.
- The dashboard Config dialog is more approachable: a collapsible **What is
  this?** explanation, the project name and path, an editable policy field (a
  commented template when the project has no entries yet), a renamed **Show
  resolved rules** action, and an **Open in editor** action that waits for the
  editor and refreshes the field. While a project's server runs with an older
  policy, its row shows `policy changed — Stop, then Open to apply`.
- The Config dialog also edits the committed shared-domains file: when sharing
  is on (or the file exists) a second editable field appears, with its own **Open
  in editor** and **Save**. Each Save is enabled only when its field — or, for
  the shared-domains one, the **Use shared domains** toggle — has changed.
- The **Use shared domains** toggle is saved together with the shared-domains
  field; the "To apply" hint appears only while a server is running; and the
  migration note clears once the imported file is removed. A running project's
  row says `config changed — Stop, then Open to apply`, based on the source
  policy (a hand edit counts, not only a save).

## [0.6.0] - 2026-12-14

### Added

- A dashboard **Move** action that moves or renames a project's folder: it moves
  the folder on disk and follows it in the list, so the manual stop / remove /
  re-add dance is no longer needed. The project's
  `<project>/.opencode-local/` data (sessions, settings, stable port) moves with
  it, and the stored path and the id derived from it are updated. **Move** is
  disabled while the project is open, with a tooltip saying why, and accepts only
  destinations inside `roots`.

## [0.5.0] - 2026-12-14

### Changed

- The dashboard's **Open** now reuses the project's tab instead of opening a new
  one every time. A browser allows only about six connections to a single origin,
  and an OpenCode tab keeps several open (the event stream and per-session
  streams), so a second tab of the same project could exhaust the limit and leave
  a further tab stuck on OpenCode's "Can't reach this server". Different projects
  still open in their own tabs. See the README's troubleshooting entry.

## [0.4.0] - 2026-12-12

### Added

- `octranscript.py` and a dashboard **Transcript** action: turn a project's own
  OpenCode session into a standalone HTML page or a PDF. The CLI lists a
  project's sessions and writes Markdown, HTML or PDF
  (`octranscript.py [-s SESSION] [-f md|html|pdf]`); the dashboard action lists
  the same sessions and opens the HTML in a new tab (printable) or downloads a
  PDF. Sessions are read directly from the project's
  `<project>/.opencode-local/data/opencode/opencode.db` (read-only, from a
  private copy), so neither the sandbox nor the server's per-run password is
  needed. Like the browser view, it renders the assistant's Markdown (including
  GFM pipe tables) and omits tool calls unless asked (the dashboard's "include
  tool calls" box, or `--tools` / `--reasoning` on the command line). PDF output
  uses the first working converter of weasyprint, wkhtmltopdf or a headless
  Chromium-family browser (`--pdf-engine` forces one).

## [0.3.0] - 2026-12-11

### Added

- Per-project OpenCode permissions: a project with extra access now also gets a
  derived `<project>/opencode.json` (an `external_directory` allow per folder,
  an `edit` allow per write folder, a `webfetch` allow per domain). OpenCode's
  own permission layer gates the agent's `read`/`edit` tools before Fence is
  consulted, so without it a folder Fence allowed was still refused. The file is
  strict JSON, rewritten only when it is one ocdash created, and it steps aside
  for a hand-written `opencode.jsonc` (which OpenCode prefers, as Fence prefers
  `fence.jsonc`). The dashboard's Config dialog, `ocweb.py` and `octui.py` write
  it from the same entries as `fence.json`, and the Verify view shows it.
- An automated test suite (`tests/`): unit tests for the shared helpers and the
  dashboard, stub-based launcher tests that run anywhere (including inside
  ocdash), and host-only end-to-end tests that launch the real `bwrap`/`fence`
  sandbox with a stub `opencode`. Run it with `tests/run_tests.sh` (fast) and
  `tests/run_smoke.sh` (end-to-end); the fast layer also runs in GitHub Actions
  on every push.

### Changed

- Corrected the per-project guide's account of how OpenCode combines a project's
  `permissions` with the shared config. Measured on OpenCode 2.3.0: they are
  merged (the shared rules stay in force), and a project rule wins for the path
  it names, so the exception belongs in the project file rather than the global
  one. Also documented `opencode reload`, which applies the OpenCode half of a
  change without restarting the project.
- Documented Fence's silently-added read-only paths — the system paths and the
  user-tooling directories (`~/bin`, `~/.nvm`, `~/.local/bin`, ...) that are
  readable without appearing in the policy — in `examples/fence.jsonc` and the
  design notes, with commented `denyRead` opt-outs.

## [0.2.0] - 2026-12-10

### Added

- A per-project lock, so `ocdash.py`, `ocweb.py` and `octui.py` cannot open the
  same project's data at once. It is an advisory `flock(2)` on
  `<project>/.opencode-local/lock`, kept for the sandbox's lifetime via
  `bwrap --sync-fd`; the kernel releases it when the holder exits, so a crash
  never leaves a stale lock. The dashboard reports which project is in use and
  disables its Open button.
- `octui.py`: a single-project launcher for OpenCode's terminal interface
  (TUI). Runs `fence -- opencode --standalone` with the same per-project storage
  as the browser launchers, so one terminal is one project and no shared
  background service is started. Supports the same `--allow-read` /
  `--allow-write` / `--allow-domain` flags as `ocweb.py`.
- `occommon.py`: shared helpers (private storage, sandbox environment and
  command, project-local Fence policy) used by `ocdash.py`, `ocweb.py` and
  `octui.py`.

### Changed

- `ocdash.py` and `ocweb.py` now import their shared storage, environment,
  sandbox-command and policy helpers from `occommon.py`. No behaviour change.
- Documented how to let the TUI's `/editor` action use a terminal editor's own
  config: add the editor's paths read-only to the Fence policy (see the
  commented block in `examples/fence.jsonc`). OpenCode's `permissions` are not
  involved; the editor runs inside the sandbox, so Fence is the gate.
- Documented a commented, opt-in read for `~/.gitconfig` (after auditing it for
  embedded credentials), so commits the agent makes use your identity; the
  example warns against allowing `~/.config/git` or `~/.git-credentials`.

## [0.1.0] - 2026-12-08

Initial public release.

### Added

- `ocdash.py`: a local dashboard that runs one sandboxed OpenCode server per
  project, with add / open / stop / remove, a folder picker limited to configured
  roots, per-project logs, and an on-demand credentials dialog.
- Per-project configuration: a **Config** dialog and the `ocweb.py`
  `--allow-read` / `--allow-write` / `--allow-domain` flags write a managed
  `<project>/fence.json` (inheriting the shared policy with `extends: "@base"`),
  with a **Verify** action that runs `fence config show`.
- `ocweb.py`: a single-project command-line launcher.
- Per-project OpenCode data, state, cache and npm cache under
  `<project>/.opencode-local/`, kept out of Git.
- A fresh random password per server start, with automatic login through the
  `auth_token` URL parameter, and a stable port per project.
- Sandbox launched as `bwrap --dev-bind / / --tmpfs /tmp fence -p PORT -- …` so
  the sandbox cannot see the host `/tmp`.
- Example `fence.jsonc` and `opencode.jsonc` under `examples/`.
- `docs/`: an introduction, a per-project configuration guide, and design notes.

[Unreleased]: https://github.com/ygramoel/ocdash/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.9.0
[0.8.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.8.0
[0.7.1]: https://github.com/ygramoel/ocdash/releases/tag/v0.7.1
[0.7.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.7.0
[0.6.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.6.0
[0.5.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.5.0
[0.4.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.4.0
[0.3.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.3.0
[0.2.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.2.0
[0.1.0]: https://github.com/ygramoel/ocdash/releases/tag/v0.1.0
