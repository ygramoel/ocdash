# Dashboard UX notes

Living notes for the dashboard's usability work. Written at the **0.7.0**
release (2026-12-20) to hand the dashboard's front end to a fresh session: it
records what exists now, the decisions behind it, and the open ideas. Read this
first when continuing UX work.

The security redesign that this release is built on is described separately in
[`design-host-side-policy.md`](design-host-side-policy.md); this file is only
about the dashboard's usability.

## Where the front end lives

The whole dashboard UI is one string, `INDEX_HTML`, at the bottom of
`ocdash.py`: HTML, CSS and JavaScript inline, standard library only, no build
step. Useful anchors:

- `INDEX_HTML` — the page. The Config dialog markup is under `<dialog id="policy">`.
- The dialog's JavaScript starts at `let polId = null;` and ends before the
  `refresh()` / `setInterval(...)` calls at the bottom.
- `editor_command()` (module level) chooses the host editor.
- `App.policy` / `App.set_policy` / `App.edit_policy` / `App.resolved_policy`
  (in `ocdash.py`) and the matching helpers in `occommon.py`.

There are no JS unit tests; the dialog is verified by hand. `tests/run_tests.sh`
covers the Python side (`test_ocdash.py` etc.), and `tests/run_smoke.sh` covers
the real sandbox launch on the host.

## The project row (main page)

Each project shows its name, path and a status line, with these actions:

`Open` · `Stop` · `Access` · `Config` · `Log` · `Transcript` · `Move` · `Remove`

The status line (`render()` in the JS) appends, when relevant:

- `· custom config` (the project has personal entries) and `· shared domains`
  (sharing is on);
- `· config changed — Stop, then Open to apply` while a server runs with an
  older policy (see "Applied vs stale" below);
- `· <warning>` when a running server reports a non-blocking note (`p.warning`);
- an `open-note` line when **Open** was refused (see "Opening a project" below);
- `· in use by <who>` when the project is open elsewhere.

**Open idea.** `Access` and `Log` are debug-oriented but carry the same visual
weight as the rest. A muted "ghost" style was tried and **reverted** before
0.7.0 (the maintainer preferred the plain buttons). A per-row overflow **⋯**
menu is the suggested alternative.

### Opening a project

**Open** is not a plain link. Clicking it first asks the dashboard whether the
project can start (`POST /api/projects/<id>/check` → `App.open_check`), and only
then opens the project's tab (`window.open(href, "ocdash-<id>")`, so an existing
tab is reused). If the check fails — a sandbox binary is missing, the Fence
policy does not resolve, or it does not let the agent write the project — the
reason is shown in the project's row (`openNotes` in the JS) instead of opening a
tab that would show an opaque OpenCode error after up to 30 s. A project that is
already running opens directly, with no check.

The `OPEN_HTML` page, shown while a server starts, reveals the server's log tail
after ~2.5 s and again on failure (via `/api/projects/<id>/log`), so a slow or
failed start is not silent.

## The Config dialog

`<dialog id="policy">`. Layout, top to bottom:

1. Title `<project name> – project policy`, then the project's full path.
2. A one-line summary and a collapsible **What is this?** (`<details>`) that
   explains extra access vs. the common config, the three kinds of access,
   host-side storage, git-shared domains, the derived `opencode.json`, and how
   entries merge.
3. **Policy file:** path, then an editable `<textarea>` (`#pol-text`) with the
   personal policy, with its own **Open in editor** (`#pol-edit`) and **Save**
   (`#pol-save`).
4. A **Use shared domains from `.ocdash/shared-domains.jsonc`** checkbox
   (`#pol-share`), then a note (`#pol-share-note`), then — when sharing is on,
   the file exists, or the checkbox has an unsaved change — a second editable
   `<textarea>` (`#pol-shared-text`) for the committed shared file, with its own
   **Open in editor** (`#pol-shared-edit`) and **Save** (`#pol-shared-save`).
5. Warnings (`#pol-warn`), an error/message line (`#pol-err`), and the resolved
   rules (`#pol-resolved`).
6. Footer: **Close** and **Show resolved rules** (`#pol-verify`).

Behaviour and decisions:

- **Two fields, two Saves.** The personal policy and the committed shared file
  each have their own Save. They are different artifacts (host-only personal vs.
  git-committed), so a single combined Save was rejected.
- **Save is disabled while clean** (`polSync()`): the personal Save enables when
  the policy textarea changed; the shared-domains Save enables when its textarea
  **or** the checkbox changed.
- **The checkbox is saved by the shared-domains Save**, not the personal one —
  it governs that file. The block stays visible while the checkbox differs from
  its saved value, so an uncheck can still be saved when the file is absent.
- **Close** warns (`confirm`) if either field or the checkbox is dirty.
- **Inserted-file mutation:** `Save` replaces the whole file. Saving is
  host-side for the personal file and into the project working tree for the
  shared file. There is **no Git integration** (deliberate): the shared Save
  says to commit it yourself.
- **Open in editor** runs `$VISUAL`/`$EDITOR` (else `xdg-open`), waits for the
  process (600 s cap) and refreshes that field. It inherits the dashboard's
  stdio, so a terminal editor takes over the terminal the dashboard runs in; a
  detached dashboard (or a GUI editor via `xdg-open`, which returns at once)
  will not refresh reliably — a known rough edge.
- **"To apply" message** appears only while the project is running/starting.
- **Notes**: the migration note (`migrated_from`) appears while an imported
  `fence.json(c)` still exists and tells you to remove it to clear the note; a
  warning appears if the project has a hand-written `opencode.jsonc`
  (shadowed) or an `opencode.json` the dashboard did not write (foreign).

The scaffolding templates are `occommon.POLICY_TEMPLATE` and
`occommon.SHARED_TEMPLATE` (commented, empty arrays, whole-line `//` only, a
quoted example per list, and an optional trailing comma).

## Applied vs stale

A running server keeps the policy its sandbox started with. The dashboard
records `occommon.policy_digest(project)` (a hash of the policy **composed from
the source files**) in the `Run`, and `Manager.info` recomputes it; a difference
sets `info["changed"]`, shown as `· config changed — …`. Because it hashes the
sources, a hand edit to `policy.jsonc` counts, not only a dashboard Save. It is
recomputed on every `/api/state` poll (every 2 s); it only reads two small files.

## Endpoints and helpers (for a new session)

- `GET  /api/state` — the project list; each item includes `policy`, `opencode`,
  `share_domains`, `warning`, `changed`, `in_use`.
- `GET  /api/projects/<id>/policy` — `status`, `opencode`, the parsed entries,
  `share_domains`, `shared_present`, `migrated_from`, `policy_path`,
  `policy_text`, `shared_path`, `shared_text`.
- `POST /api/projects/<id>/policy` — any of `policy_text`, `shared_text`,
  `share_domains` (and the legacy `allow_read`/`allow_write`/`allow_domains`),
  then re-derives the files; returns the same shape as GET.
- `POST /api/projects/<id>/policy/edit` — `{"target": "policy"|"shared"}` opens
  that file in the host editor and returns `{path, command, policy_text,
  still_open}`.
- `GET  /api/projects/<id>/policy/resolved` — `fence config show --settings`
  output plus the derived `opencode.json`.

`occommon` helpers used by the dialog: `read_personal_policy`, `policy_status`,
`policy_path`, `shared_domains_path`, `shared_domains_present`,
`ensure_shared_domains`, `set_policy_text`, `set_shared_text`,
`set_share_domains`, `read_project_metadata`, `write_project_files`,
`prepare_project`, `resolved_policy`, `policy_digest`, `POLICY_TEMPLATE`,
`SHARED_TEMPLATE`.

## Open UX ideas

Roughly in the order they came up; none is committed work.

1. **Access/Log prominence** — remove them from the row into an overflow **⋯**
   menu (the ghost-button attempt was reverted).
2. **Editor refresh for GUI editors** — `xdg-open` returns before the edit is
   saved, so the field can be stale. Options: a **Reload** button, a
   short poll-until-stable after launching, or only offering the wait path for
   terminal editors.
3. **Split `INDEX_HTML`** — it is a large inline string; further UX work may
   want the JS moved to a served static file (still no build step).
4. **Review before widening access** — the dialog saves access grants with no
   confirmation; consider previewing "this adds read access to X" or requiring a
   deliberate confirm for `allowWrite`/domains.
5. **Empty/edge states** — e.g. what the dialog shows when the project directory
   is missing, or when `fence` is not found on `PATH` for Show resolved rules.

## Conventions to keep

- Standard library only; no build step; one inline `INDEX_HTML`.
- Local-only, loopback-only, bearer-token + `Host` checks stay intact
  (see `CONTRIBUTING.md`).
- Plain, uncoloured UI text where a tooltip or note will do; keep the row's
  status line short.
