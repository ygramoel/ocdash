# Host-side, self-protecting project policy — design

**Status:** implemented (2026-12-16). Supersedes the project-local
`fence.json` / `opencode.json` scheme.

This document is the plan. It records the problem, the measurements that shaped
the design, the decisions, and an implementation checklist. Minor issues and
ideas found while using the code can be folded in later.

## Why

A sandbox policy file must never be writable by the thing it constrains. Today
ocdash writes `<project>/fence.json` (plus a derived `<project>/opencode.json`),
and the project directory is exactly what the policy opens for writing
(`allowWrite: ["."]`). Fence discovers its policy from the working directory and
reads it once, at sandbox start, so an agent that rewrites `fence.json` — or
simply drops a `fence.jsonc`, which Fence prefers — chooses its own confinement
for the next run. That is a persistent sandbox escape, and the "next run"
deferral is the persistence, not a mitigation. File modes do not help: the agent
runs as the same user.

`<project>/opencode.json(c)` is the same shape at lower severity. OpenCode's own
permission layer sits *above* Fence, so rewriting it cannot widen the sandbox,
but it can remove the user's `ask`/`deny` checkpoints, and OpenCode reloads it
live.

## Requirements

1. **Active Fence/OpenCode configuration must never be writable by the agent or
   by AI-generated commands.** The set is "every file that can feed the effective
   policy", not a fixed pair.
2. **By default, no permissions live in the project's git.** Committing them
   enlarges the trust boundary to every clone and remote: a rogue clone can add a
   domain (an egress path) or a host path, so the boundary becomes the whole set
   of clones plus the remotes that feed them.
3. **A controlled, opt-in way to share domain access through git**, editable only
   outside the sandbox (dashboard or host). Sharing host *folder* paths is
   doubtful — paths are machine-specific and a shared `allowRead`/`allowWrite`
   can point at host secrets — and is not planned.
4. **The agent can discover what it may access** (paths and domains).

## Measurements that shaped the design

All four were measured on the host (Fence 0.1.67, OpenCode 2.3.0, bubblewrap
0.6.1, Linux). A session is itself a sandbox, so nested `bwrap` fails there
(`setting up uid map: Permission denied`); these need a normal host shell.

| # | Question | Result |
|---|---|---|
| 1 | Does `fence --settings <file>` replace discovery? | **Yes, entirely.** With `--settings`, the project `fence.json(c)` *and* the user's global config are ignored; the global is merged only if the settings file itself has `extends: "@base"`. A discovered project file *without* `extends: "@base"` also ignores the global — the base is merged only via an explicit `extends`. |
| 2 | Does `OPENCODE_DISABLE_PROJECT_CONFIG=1` drop project `opencode.json`? | **Yes, comprehensively** — every project document (ancestors, nested, and `.opencode/`) is dropped, leaving only the global. It also disables project `AGENTS.md`. `OPENCODE_CONFIG` / `OPENCODE_CONFIG_CONTENT` exist but only *add* a document at global precedence; they do not replace discovery. |
| 3 | How do `denyWrite` paths resolve? | **Relative paths resolve to the launch cwd**, so `"fence.json"` protects the project file even when the policy is passed with `--settings` from another directory; absolute paths also work. Fence materializes the rule to an absolute path when it sets up the sandbox, so an agent `cd`-ing at runtime does not dodge it. |
| 4 | What survives a copy? | `.opencode-local/` is gitignored (`*`), so a **git clone carries no project id**; only a **filesystem copy** inherits one. |

`fence config show` prints `denyWrite` verbatim (unresolved), so fact 3 needed a
real sandbox run, not the resolver.

## Decisions

- Requirement 1 is met with **`denyWrite`** on every policy-feeding project file
  **and** by keeping the effective Fence policy **out of the project**
  (host-side, passed with `--settings`). Relocation is hygiene; `denyWrite` is
  the mechanism, and both are required: `--settings` bypasses the project file,
  but a plain `fence` run in the project would still discover whatever the agent
  leaves behind.
- The dashboard's edit **form is dropped**; it keeps **derive**, **verify** and
  **scaffold**. Editing is by file, host-side.
- Globals are **inherited, not forked**: Fence via `extends: "@base"`, OpenCode
  via normal discovery. ocdash's own generated state is namespaced separately.
- Sharing is a **distinct committed data file**, not `fence.jsonc` — so it is
  never auto-discovered and applied by a plain Fence run, and its role as
  untrusted input is explicit.

## File layout

| Artifact | Path | Owner | In git | Agent-writable |
|---|---|---|---|---|
| Project identity | `<project>/.opencode-local/project-id` | ocdash | no | yes (harmless) |
| Project metadata | `~/.config/ocdash/projects/<uuid>/project.json` | ocdash | no | no |
| Personal per-project policy | `~/.config/ocdash/projects/<uuid>/policy.jsonc` | you (hand/scaffold) | no | no |
| Generated effective policy | `~/.config/ocdash/projects/<uuid>/fence.jsonc` | ocdash | no | no |
| Shared domains (opt-in) | `<project>/.ocdash/shared-domains.jsonc` | you | **yes** | no (`denyWrite`) |
| Derived OpenCode permissions | `<project>/opencode.json` | ocdash | no (gitignored) | no (`denyWrite`) |
| Resolved snapshot (advisory) | `~/.config/ocdash/projects/<uuid>/enforced-policy.md` | ocdash | no | no (exposed read-only) |

The OpenCode file stays project-side because the derivation depends on the
*measured* "a project rule wins over the global `* deny`" behaviour (OpenCode
2.3.0, recorded in `design-notes.md`). `OPENCODE_CONFIG` adds a document at
global precedence, so moving it host-side would risk losing that win. Fence has
`--settings`; OpenCode has no equivalent, so the two halves are symmetric only in
intent. The project file is `denyWrite`-protected and gitignored, so nothing
lands in git by default.

`opencode.json` is strict JSON (rewritten in place, as today). The two
ocdash-owned JSONC files (`policy.jsonc`, the generated `fence.jsonc`) are read
with a tiny JSONC helper — strip whole-line `//` comments, then a trailing comma
— because the standard library has no JSONC parser. **Whole-line comments only**;
a trailing comma is accepted. Comment lines are blanked rather than removed, so a
parse error still points at the person's own line.

## Project identity: copy and move detection

- `.opencode-local/project-id` holds a random id (uuid4 hex), created on first
  open, stable thereafter, and it **travels with a filesystem copy**. Because
  `.opencode-local` is gitignored, a git clone starts fresh — only a filesystem
  copy inherits an id, which is the case to handle.
- `~/.config/ocdash/projects/<uuid>/project.json` records the project's resolved
  path: `{"path": "<resolved path>", "share_domains": false}`.

On open (start, config, verify), compare the recorded path with the current
resolved path:

| Recorded path | Interpretation | Action |
|---|---|---|
| equal to current | same project | use the id as is |
| differs, recorded path **still exists** | **copy** | mint a new id, copy the host settings directory to the new id, write the new id to `<project>/.opencode-local/project-id`, and set the new `project.json` path to the current path |
| differs, recorded path **missing** | **move** | keep the id; just update `project.json`'s path (no duplication, no orphan) |
| id or metadata missing/unreadable | new project | mint an id with default settings |

Moving a project from within ocdash never duplicates: `move_project` already
knows the old and new paths, so it updates `project.json` in place and keeps the
id.

Notes and caveats:

- Paths are compared after `resolve()`, so symlinks and `..` do not look like a
  relocation.
- The heuristic ("recorded path exists ⇒ copy; missing ⇒ move") can briefly
  misfire if the original is on a volume that is currently unmounted (a live copy
  then looks like a move). It is **self-correcting, not sticky**: identity is
  re-evaluated on every open, so when the original comes back and is opened, its
  recorded path no longer matches and it mints a new id (and duplicates the
  settings). The two directories do not share settings once both have been
  opened.
- A duplicated copy starts with the same personal paths and share flag. That is
  intended (same machine, same user). If the original is later deleted, the
  copy is self-contained; an orphaned host directory can be garbage-collected by
  a later cleanup.
- The dashboard's own `id` (`sha256(path)` prefix; registry, URLs, lock display,
  log filename) is **separate** from the project id (uuid; the settings
  identity). The dashboard id changes on move; the uuid does not. Both are worth
  documenting so the difference is not surprising.

## Composition

One function, `occommon.compose_fence_policy`, reads the personal `policy.jsonc`
and — **only when the opt-in flag is set** — the committed
`.ocdash/shared-domains.jsonc`, and writes the generated effective policy:

```jsonc
// Generated by ocdash. Do not edit.
// Personal settings: ~/.config/ocdash/projects/<uuid>/policy.jsonc
// Shared domains (if enabled): <project>/.ocdash/shared-domains.jsonc
{
  "extends": "@base",
  "filesystem": {
    "allowRead":  [ /* from policy.jsonc */ ],
    "allowWrite": [ /* from policy.jsonc */ ],
    "denyWrite": [
      "fence.json",
      "fence.jsonc",
      "opencode.json",
      "opencode.jsonc",
      ".opencode/opencode.json",
      ".opencode/opencode.jsonc",
      ".ocdash/shared-domains.jsonc"
    ]
  },
  "network": {
    "allowedDomains": [ /* policy.jsonc, plus shared when opted in */ ]
  }
}
```

`denyWrite` is relative, which fact 3 shows resolves to the launch cwd (the
project; ocdash always starts Fence with `cwd = project`). Relative keeps the
generated file portable across machines. Emitting absolute project paths is the
more defensive alternative if a future launcher might use another cwd.

## Templates

`policy.jsonc` (created once, never rewritten):

```jsonc
// Personal access for this project, on this computer. Not shared with clones:
// put machine-specific paths here.
// Whole-line // comments are allowed; list items are comma-separated, and a
// trailing comma is accepted.
{
  "filesystem": {
    // "allowRead":  ["~/shared-docs"],
    // "allowWrite": ["~/shared-docs"]
  },
  "network": {
    // "allowedDomains": ["internal.example.com"]
  }
}
```

`.ocdash/shared-domains.jsonc` (created only when you enable sharing):

```jsonc
// Domains this project may reach, shared with every clone through git.
// Review before enabling: each domain is an egress path for the agent.
// Enabling is per-machine (dashboard -> Config -> "Use shared domains").
{
  "allowedDomains": [
    "publications.europa.eu",
    "op.europa.eu",
    "digital-strategy.ec.europa.eu"
  ]
}
```

## Launch path

`server_command` / `tui_command` gain a settings path:

```python
def server_command(port, settings, sync_fd=None):
    return sandbox_prefix(sync_fd) + [
        "fence", "--settings", str(settings),
        "-p", str(port), "--", "opencode", "serve",
        "--hostname", "127.0.0.1", "--port", str(port)]
```

Before building the command (in `Manager.start`, `ocweb.py`, `octui.py`):

```python
uuid = occommon.project_uuid(project)          # .opencode-local/project-id
host = occommon.host_dir(uuid)                 # ~/.config/ocdash/projects/<uuid>
occommon.sync_identity(project, host)          # copy/move detection (above)
doc = occommon.compose_fence_policy(project, host, occommon.read_share_flag(host))
settings = occommon.write_fence_settings(host, doc)
resolved = occommon.resolved_policy(settings)  # `fence config show --settings`
occommon.write_enforced_summary(host, resolved)
occommon.write_opencode_policy(project, doc, instructions=[str(snapshot)])
cmd = occommon.server_command(port, settings, lock.sandbox_fd(),
                              expose=[snapshot])
```

`read_policy` / `write_policy` / `apply_policy` / `update_policy` /
`_managed_policy` / `opencode_status` and the managed-file/step-aside logic are
**deleted**: ocdash never writes the project's Fence config, so there is nothing
to "step aside" for.

If the resolved policy does not grant write access to the project (a base config
without `allowWrite: ["."]`), the launchers print a warning and the dashboard
shows it on the project row (`occommon.project_write_warning`).

## Resolved snapshot (requirement 4)

The generated `opencode.json` gains an `instructions` entry:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "permissions": [ /* external_directory / edit / webfetch, derived as today */ ],
  "instructions": ["/home/you/.config/ocdash/projects/<uuid>/enforced-policy.md"]
}
```

`instructions` entries combine from every config document. The snapshot is built
from the **resolved** policy (`fence config show --settings`), not the deltas, so
the agent sees what is actually enforced — including the base's `denyRead`,
defaults and command denies that the input files do not show.

A list of rules is not the same as the rules' *meaning*, which the first version
of the snapshot learned the hard way: asked what it knew, an agent could list
every entry and still not say whether reads were denied by default, what a
blocked action looked like, or whether it could use `/tmp`. So the snapshot also
states, from the resolved policy:

- the polarity — `defaultDenyRead` makes the Read list the whole allowlist, and
  its absence means the filesystem is mounted read-only instead, with only
  `denyRead` hidden;
- the read-only system and tooling paths Fence adds on its own
  (`FENCE_SYSTEM_READ_PATHS`, `FENCE_TOOLING_READ_PATHS`), unless
  `strictDenyRead` is on, plus that `denyRead` wins over them;
- what a denial looks like from inside (`DENIAL_SYMPTOMS`): a blocked read is
  `Permission denied`, a write outside the project is `Read-only file system`,
  and — the case that misleads — listing a hidden directory *succeeds* with an
  empty result, so "no such file" cannot be read as "nothing is there";
- that the sandbox's `/tmp` is a private, empty tmpfs that vanishes with the
  sandbox, which is not the host `/tmp`.

Fence's built-in command deny list stays out of the snapshot because the
resolver does not expose it; the snapshot says only that it is longer, since a
list it cannot see would be a guess.

The snapshot is written **host-side** (`<host>/enforced-policy.md`) and exposed
to the sandbox read-only with `fence --expose-host-path`, referenced by an
absolute path from `instructions`. The agent can read it but cannot tamper with
it; if the exposure fails, the `instructions` entry is skipped harmlessly.

## Opt-in sharing (requirements 2 and 3)

- The flag lives host-side, in `<uuid>/project.json` (`"share_domains": false`),
  so a rogue clone cannot turn it on. The committed file is data read only when
  the flag is set.
- The dashboard's Config dialog has a "Use shared domains" toggle and shows
  whether `.ocdash/shared-domains.jsonc` is present. When the flag is off and the
  file exists, the dialog notes that it is present but unused.
- When on, ocdash merges its `allowedDomains` into the generated policy.
  `denyWrite` stops the agent editing the file; you edit and commit it on the
  host.
- Only domains are shared. Folder paths stay personal (machine-specific), with
  their own opt-in and a review step if that is ever wanted.

## Dashboard changes

- **Config dialog**: shows the project name and path; an editable field for the
  host `policy.jsonc` (a commented template when empty) with its own **Open in
  editor** and **Save**; a **Use shared domains** toggle and, when on (or the
  file exists), a second editable field for `.ocdash/shared-domains.jsonc` with
  its own controls; and **Show resolved rules** (`fence config show --settings`).
  Each Save is enabled only when its field — or, for the shared-domains one, the
  toggle — changed. The old read/write/domain form is gone.
- **Status labels**: show share state and a `policy changed — Stop, then Open`
  marker when the running server's policy is older than the file on disk.
- **Lifecycle**: `move_project` updates `project.json` in place (id unchanged);
  `remove_project(delete_data=True)` also removes the host directory.
- **CLI flags**: `ocweb.py` / `octui.py` `--allow-read` / `--allow-write` /
  `--allow-domain` append to the host-side `policy.jsonc` instead of the project
  file (or are dropped — decide during implementation).

## Migration

- A project with a managed `fence.json` (`extends: "@base"`): import its entries
  into `policy.jsonc` on first access, then leave the file (or offer to delete
  it).
- A project with a hand-written `fence.jsonc`: it would now be **ignored** under
  `--settings`, so detect it, import it into `policy.jsonc`, and tell the user
  explicitly.
- The derived `opencode.json` is re-derived and `denyWrite`-protected.

## Consequences, from the user's point of view

- You edit permissions in `~/.config/ocdash/projects/<uuid>/policy.jsonc`
  (personal) and optionally commit `.ocdash/shared-domains.jsonc` (shared).
  Nothing lands in project git by default.
- The agent can read the host-side `enforced-policy.md`, exposed into the sandbox
  read-only, to learn its real limits.
- A plain `fence`/`opencode` run in the project no longer picks up ocdash's
  policy — less cross-tool interference, at the cost of ocdash-only scoping.
- The dashboard no longer edits project config files; it scaffolds and verifies
  them.

## Open points

1. The derived-OpenCode precedence is *measured*, not contractual — keep the
   "audit after OpenCode upgrades" item in `design-notes.md`.
2. Whether `--settings` also skips other discovery side effects (templates,
   hooks) is untested; only config resolution was measured.

## Implementation checklist

- `occommon.py`: remove the managed-file policy functions; add
  `project_uuid`, `host_dir`, `sync_identity`, metadata read/write,
  `compose_fence_policy`, `write_fence_settings`, `resolved_policy`,
  `write_enforced_summary`; extend `write_opencode_policy(instructions=...)`;
  add a `settings` parameter to `server_command` / `tui_command`; add the
  templates.
- `ocdash.py`: compose in `Manager.start`; rework `policy` / `set_policy` /
  `resolved_policy`; scaffold templates; add the shared-domains toggle; update
  status labels; remove the host directory on `remove_project`; update
  `project.json` on `move_project`.
- `ocweb.py`, `octui.py`: build the settings path; route `--allow-*` to
  `policy.jsonc`.
- Tests: `test_occommon.py`, `test_ocdash.py`, `test_launchers.py`,
  `test_smoke_host.py` (a sandbox test that tries to write the policy file from
  inside and expects failure).
- Docs: rewrite `per-project-config.md` for the new flow; update the README,
  `CHANGELOG.md` and `design-notes.md`.
