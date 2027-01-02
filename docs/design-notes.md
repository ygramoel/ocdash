# Design and development notes

These notes explain why ocdash works the way it does, and record the findings
from building and testing it on a personal Linux desktop (Fence 0.1.67,
OpenCode 2.3.0, bubblewrap 0.6.1). They are deliberately generic: no personal
paths, hostnames or configuration are included.

## Goals

1. Let an AI coding agent work on one project, with everything it can reach
   confined by an OS-level sandbox.
2. Keep each project's conversation history, snapshots and caches separate, so
   one project's agent cannot read another project's data.
3. Use OpenCode's browser interface, with automatic login and a stable
   per-project address, or its terminal interface for a single project.
4. Be approachable for someone who has not met Fence, bubblewrap or OpenCode
   before: cloning the repository and running `ocdash.py` should nearly be
   enough, with the remaining detail discoverable while using it.

## Getting started (an onboarding goal)

Goal 4 is a standing constraint on new work, not a one-off task. Two things
serve it, and future extensions should keep them true.

- **`ocdash.py` starts with a preflight, but keeps it quiet.** Only a missing
  sandbox binary (`bwrap`/`fence`/`opencode`/`socat`) stops the dashboard:
  nothing can start without it, and the message names where each one comes from
  (the distribution package for `bubblewrap`/`socat`, via the package manager
  this machine has; the project URL for `fence`/`opencode`). Everything else — a
  missing Fence or OpenCode config, a `roots` entry that does not exist, a
  provider that is not set up — does not block browsing, so it is **not**
  repeated on every start (a warning that repeats stops being read).
  `ocdash.py --check` prints the full list for a script, with no side effects:
  no config written, no port bound.
- **Opening a project is checked before the tab opens.** A project that would
  fail to start is refused in the dashboard row instead of opening a tab that
  shows an opaque error after up to 30 s. What is refused: a missing binary, a
  wrong `opencode` (the desktop app, below), a Fence policy that does not resolve,
  and one that does not let the agent write the project — OpenCode keeps its
  database under the project, so a read-only project cannot run. `ocweb.py` and
  `octui.py` run the readiness part of the same gate, since they start on one
  project; a wrong `opencode` reaches them as OpenCode's own windowing error in
  the terminal. A provider that is not set up is deliberately **not**
  gated: the server still starts and shows transcripts, and OpenCode's free
  models can be selected and used with no provider configured at all. That is
  also the intended first run — a newcomer gets a working agent immediately, and
  can use it to work out a provider. The provider config stays host-side by
  construction (`~/.config/opencode` is readable in the sandbox, never writable,
  and the project's `opencode.json` is write-denied), so the agent proposes and
  the person applies the edit. (An
  earlier draft checked the provider's key environment variable, but OpenCode
  reads more config locations than ocdash documents and falls back to a free
  model, so that check was unreliable and dropped.)
- **A wrong OpenCode is named, not guessed at.** OpenCode's desktop app and CLI
  are different programs, but the download page leads with the desktop app, and
  its Linux packages also install a command called `opencode`. Their name and
  typical location collide, so nothing about the file itself separates them; two
  cheap signals do. `opencode --version` answers `opencode-rune …` for the desktop
  app and `opencode v…` for the CLI, and only the CLI can serve without a display.
  The banner is read where it can still be acted on — in `--check`, and before a
  project's tab opens — and never on a plain start, since it spawns a process. A
  start that gets that far and dies opening a window is reported as the desktop
  app rather than as a bare exit code.
- **The bundled `examples/` are the recommended starting point**, not
  `fence config init`: Fence's starter is plain JSON without comments and omits
  what our example needs (for instance `"runtimeExecPolicy": "argv"`, which is
  what makes command rules reach an agent's indirect commands). A user who
  already knows Fence can still run `fence config init` and take responsibility
  for it.
- **Explain at the point of use.** The Config dialog explains its own fields,
  and the policy files carry short comments, so a user who does not know Fence's
  vocabulary can still proceed.

When adding a feature, prefer defaults that work for a first-time user and
surface the detail where it is used, rather than adding another prerequisite
step to the quick start.

## Part 1 — Sandbox and storage

### Fence `-p` exposes the host `/tmp`

Fence is a bubblewrap-based sandbox driven by a policy file. Without a port
exposure it gives the sandbox a private `/tmp`, but with `-p PORT` it mounts the
host's real `/tmp` over the private one, read-write, so its port bridge can see
a socket there.

Consequences:

- Files in the host `/tmp` become readable and writable from inside the sandbox.
- Pathname Unix sockets in `/tmp` stay reachable despite the separate network
  namespace. On a default GNOME session, `/tmp/.X11-unix/X0` was reachable and
  the X server accepted a cookie-less connection, which is a sandbox escape
  (screen capture, key logging, key injection into other windows).
- `filesystem.denyRead` entries *under* `/tmp` are ignored in this mode, because
  the host `/tmp` is mounted after the deny mask.

The bridge needs the host to see the socket the sandbox creates in `/tmp`; Fence
shares the whole directory rather than only that socket.

### Workaround: point `TMPDIR` at a short per-project directory

`fence -p` shares the directory that holds its bridge sockets with the sandbox,
and that directory is `os.TempDir()`. ocdash sets `TMPDIR` to a short
per-project directory under the system temp directory (`/tmp/ocdash-<hash>`), so
Fence binds only that directory into the sandbox, while its own `--tmpfs /tmp`
keeps the rest of the host `/tmp` out. The host `/tmp`, and the pathname sockets
in it (`/tmp/.X11-unix/X0`), are then not reachable — the same protection the old
outer `bwrap --tmpfs /tmp` gave, without a second sandbox.

Two constraints pin the location down:

- It must be writable by the sandbox. Fence's Landlock layer allows writes only
  to `/tmp` and the policy's `allowWrite` paths, and its "repair TMPDIR" step
  probes writability *before* Landlock is applied — so a directory outside
  `/tmp` *and* outside the project looks usable and then turns out unwritable
  once Landlock is on. `/tmp` is always allowed.
- It must be short. Fence's bridge and argv-exec Unix sockets live under
  `TMPDIR`, and a Unix socket path is limited to about 107 bytes
  (`fence-argv-exec-<pid>/control.sock` alone is 39), so a deep project path
  cannot be the `TMPDIR`.

ocdash no longer wraps Fence in an outer bubblewrap. A nested unprivileged user
namespace is refused on systems that restrict them (Ubuntu 24.04+/Mint 22+), so
the wrapper made the sandbox fail to start there; and it is not needed for
`/tmp`, since `TMPDIR` handles that.

### X11

A secondary mitigation is to tighten the X server, for example
`xhost -SI:localuser:$USER`, so it refuses cookie-less connections. Desktop
sessions often re-add that rule at login, so it may need an autostart entry.
With `TMPDIR` pointed at the project the X socket is not visible to the sandbox
anyway; the `xhost` rule is defense in depth.

### Fence's silent default read paths

With `filesystem.defaultDenyRead: true`, Fence still exposes a set of paths
read-only on top of the policy's `allowRead`. They are not in the config file
and are not shown by `fence config show` (Fence 0.1.67,
`GetDefaultReadablePaths()`):

- system: `/bin /sbin /usr /lib /lib64 /etc /opt /run /usr/local /nix /snap
  /proc /sys /dev /tmp`
- user tooling: `~/.nvm ~/.fnm ~/.volta ~/.n ~/.pyenv ~/.local/pipx ~/.rbenv
  ~/.rvm ~/.cargo/bin ~/.rustup ~/go/bin ~/.go ~/.local/bin ~/bin ~/.bun/bin
  ~/.deno/bin`

The mode matters. Without `defaultDenyRead`, Fence mounts the *whole*
filesystem read-only (`--ro-bind / /`), so everything under `~` is readable;
the narrow list above only applies in `defaultDenyRead` mode. `strictDenyRead:
true` suppresses the defaults entirely, leaving only `allowRead` — but then the
system paths needed to run anything must be allowed explicitly, so it is rarely
practical.

`denyRead` is applied last and wins over the defaults and over `allowRead`, so
it is the way to hide one of these paths (the example uses it for `/run` and
`/tmp/.X11-unix`). The obvious trap: denying a directory that holds the
`opencode` binary hides OpenCode itself, and `allowRead` cannot restore it.

### Fence plugin

`@fencesandbox/opencode-fence` hooks `tool.execute.before` for OpenCode's bash
tool and asks Fence (via `fence --opencode-pre-tool-use`, which needs Fence
≥ 0.1.52) for a verdict: `deny` throws so the command never runs, `wrap`
rewrites it to run inside Fence (skipped when `FENCE_SANDBOX=1`, i.e. when the
whole app is already wrapped), and `allow` leaves it unchanged. It matters when
OpenCode is *not* wrapped in Fence, and improves error messages even when it is.
Installing it needs the project-local npm cache (below).

### Per-project OpenCode storage

Set `XDG_DATA_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME` into
`<project>/.opencode-local/{data,state,cache}`. OpenCode then creates an
independent SQLite database per project (verified on 2.3.0). Together with Fence
denying other projects, one project's agent cannot read another project's
sessions. This also removes the shared session database that a browser would
otherwise use to show other projects' history.

Credentials follow the data directory: OpenCode reads provider logins from
`$XDG_DATA_HOME/opencode/auth.json`, so a sandboxed server uses the project's own
file. Two consequences, both measured: `opencode auth login` **on the host** is
invisible to a project's agent (it writes to `~/.local/share/opencode/auth.json`,
and the sandbox does not mount `~/.local/share` at all), while the documented
route — the provider block in `~/.config/opencode` plus the key in the
environment — reaches it, and `opencode auth list` inside the project shows that
key as an `environment` credential. Per-project logins belong inside the sandbox,
where the file is both writable and read by the server.

### One instance per project (the lock)

Two OpenCode servers opening the same project storage at once — the TUI via
`octui.py` and a browser server via `ocdash.py`/`ocweb.py` — is not supported
(they share one SQLite database, snapshots and caches). The launchers prevent
it: before starting they take an advisory `flock(2)` on
`<project>/.opencode-local/lock`, and refuse with the holder's mode and pid if it
is already held.

Two details make this robust:

- The lock fd is passed to Fence (a server via `pass_fds`, the TUI by clearing
  close-on-exec before `exec`), which keeps it open for the sandbox's lifetime.
  The lock therefore tracks the sandboxed process, not the launcher, so a server
  orphaned by a killed dashboard still holds its lock.
- `flock` is released by the kernel when the holder exits, so there is no
  stale-lock case and no override flag. The lock file is created once and never
  unlinked, so the lock always refers to the same inode.

It is advisory: it coordinates only these tools, and it assumes a filesystem
where `flock` works (ordinary local storage). It does not stop someone running
`opencode` by hand in the project. The dashboard reads the lock to show
"in use by …" and disables **Open** for that project.

### Moving or renaming a project

The dashboard's **Move** action does the whole move safely: it refuses while the
lock is held (this dashboard's own server, a terminal session, or another
launcher), renames or moves the folder with `os.rename`, and updates the stored
entry. The button is disabled for an open project, so the refusal is a backstop
rather than something the user runs into after filling the dialog. Two details
follow from the rest of the design:

- The project's data is inside the folder (`<project>/.opencode-local/`), so
  sessions, settings, the snapshot store and the saved port all travel with it.
  Only the list's `path` changes, and with it the `id` — a `sha256(path)` prefix
  — so the server log is renamed to the new id to stay with the project.
- Server state is keyed by that id, so the move holds the store's lock while it
  swaps the id and path, and any finished run is dropped from the run map. Nothing
  holds the folder open (that is what the lock guarantees), so a failed move
  leaves it where it was.
- OpenCode gives each project an id of its own, separate from the dashboard's. A
  git project's id comes from its origin remote (or a cached/root-commit id), so
  it survives the move and OpenCode repairs the recorded path itself. A plain
  directory's id is `sha1("directory:" + path)`, so a move would orphan the
  project, and its sessions, under the old path — the name OpenCode shows.
  `repoint_moved_project` re-keys those rows to the new path and moves their
  per-id `shell`/`snapshot` folders, so a plain folder keeps its sessions and
  name. A move also folds in any *other* location the database names (an earlier
  name from a move made by hand or with an older ocdash, or the source a copy was
  made from), adopting its sessions and archiving the emptied row; the same fold
  is offered as an explicit **Repair** action (`fold_orphaned_sessions`), and the
  dashboard's status reports the count so the user knows it is there. A `git init`
  gives the same path a new (git) id, so the directory row it supersedes becomes
  an "other location" too: the status reports it, and Repair attaches its
  sessions to the git project. The git identity itself is never re-keyed — when
  it supersedes a directory id it becomes the target, and otherwise it is left to
  OpenCode. This is the one place ocdash writes OpenCode's database; it is
  confined to directory-derived
  projects (a git identity is left to OpenCode) and runs in a single transaction.

A destination is validated like a new project (inside `roots`, not under a
hidden folder) but must *not* already exist: unlike **Add**, only the target's
parent has to be a real folder, so a plain rename works. A cross-filesystem move
(`EXDEV`) falls back to `shutil.move`, which copies and removes.

### Snapshots capture the work tree

OpenCode's undo/revert feature keeps a separate Git object database under
`data/opencode/snapshot`. It captures tracked files plus untracked files that are
not ignored. If `.opencode-local/` is not ignored, that store captures *itself*,
which grows on every step; one run reached roughly 700,000 objects and 16 GB in
a few hours. Fix: a `.gitignore` containing `*` inside `.opencode-local/`, which
ocdash writes automatically. Adding `.opencode-local/` to the project's own
`.gitignore` is still recommended.

### npm cache must live in the project

Fence denies the shared `~/.npm`, so installing OpenCode's plugins fails unless
npm's cache and logs are redirected. ocdash sets `npm_config_cache` and
`npm_config_logs_dir` (upper- and lower-case) into `.opencode-local/`.

### Per-project policy (the Config dialog)

> **Superseded.** This project-local scheme is a sandbox escape: the policy file
> sits where the agent can rewrite it. It is replaced by a host-side,
> non-writable effective policy, implemented per
> [`design-host-side-policy.md`](design-host-side-policy.md). The rest of this
> section describes the old behaviour.

A project sometimes needs access to a folder shared with a few other projects,
or to an extra web domain. The natural home for that is a project-local Fence
config, since Fence reads the nearest `fence.jsonc`/`fence.json` from the working
directory. Two things get in the way:

- A project config does not merge with the shared one; the nearest file wins, so
  it must start with `"extends": "@base"` to inherit the user's normal policy.
- Fence configs are JSONC (comments allowed), and Python's standard library has
  no JSONC parser, so rewriting a hand-written config is fragile.

ocdash therefore manages a strict-JSON `<project>/fence.json` (Fence accepts
`.json` too) that it can parse and rewrite safely. It only rewrites a file it
recognises as its own, and it steps aside if a `fence.jsonc` exists, because
Fence prefers `.jsonc`. The dashboard's **Config** dialog and `ocweb.py`'s
`--allow-read` / `--allow-write` / `--allow-domain` flags write this file;
The Config dialog's **Show resolved rules** runs `fence config show` for the
project and shows the resolved `filesystem`, `network` and `command` policy. Folder paths are resolved and must exist, the
catch-all domain `*` is refused, and the file is created mode 600. Since it holds
personal paths, it should be git-ignored in a shared project.

### The OpenCode half of a grant

Fence is the security boundary, but OpenCode checks its own `permissions` first
for the agent's `read`/`edit` tools; the Fence plugin only covers the shell tool.
A folder Fence allows is therefore still refused at OpenCode's layer unless
OpenCode agrees. ocdash mirrors the project's entries into a derived strict-JSON
`<project>/opencode.json` (read folder → `external_directory` allow; write folder
→ an `edit` allow as well; domain → `webfetch` allow), with the same
managed-file discipline as `fence.json` and `opencode.jsonc` as the
preferred-by-OpenCode escape hatch.

Two measured behaviours (OpenCode 2.3.0) were needed to design this; both are
behaviour rather than documented contract, so they are candidates to break on an
upgrade:

- A project's `permissions` are **merged with** the shared config's, not
  substituted for them: the shared rules stay in force.
- A project rule **wins** for the path or URL it names, so it overrides the
  shared `external_directory: * deny` and the shared `edit`/`webfetch` `ask`
  (both measured). The exception therefore belongs in the *project* file, not the
  global one.

`opencode reload` (or `opencode reload --server <url>`) re-reads config on a
running server, so the OpenCode half of a change can apply without a restart; the
Fence half is still read at sandbox start, so a folder or domain grant as a whole
still needs Stop/Open. `opencode debug config` (or `GET /api/config`) lists the
configuration sources — `opencode.json` and `opencode.jsonc` both count, with
`.jsonc` preferred — which is how the precedence above was checked.

## Part 2 — OpenCode integration (v2.3.0)

### Launch model

`opencode serve --hostname 127.0.0.1 --port PORT` runs the API and the web UI in
one process. ocdash starts it with the project as the working directory, inside
Fence. The documentation also supports running this foreground server under a
supervisor such as systemd.

### TUI launcher (`octui.py`)

`ocweb.py` and `ocdash.py` serve the browser interface. `octui.py` runs the
terminal interface for a single project. Plain `opencode` would discover or
start one *shared* background service per user account
(`~/.local/state/opencode/service.json`), which does not fit the per-project
model, so `octui.py` runs:

```
fence -- opencode --standalone
```

`--standalone` gives the TUI its own private server, so one terminal is one
project, with no shared daemon and no per-user session database. Other
differences from the browser launchers:

- No port and no `fence -p`, so nothing shares the host `/tmp` anyway.
- No password, no readiness poll: the TUI talks to its own private server.
- The launcher `os.execvpe`s the sandbox instead of forking a new session, so
  the TUI owns the terminal and Ctrl+C, resizing and the exit status pass
  through unchanged.
- It needs `"allowPty": true` and read access to the OpenCode install
  (`~/.opencode`, `~/.config/opencode`); the example policy sets both.

The storage, environment, sandbox-command and policy handling is shared with the
other launchers through `occommon.py`.

### Automatic login with `auth_token`

OpenCode accepts `?auth_token=<base64("opencode:" + password)>` on startup. The
frontend (`packages/app/src/entry.tsx`) reads it, builds an in-memory server
connection, and removes it from the address bar with `history.replaceState`. The
password is passed to the server as `OPENCODE_PASSWORD`. This lets the launcher
open a logged-in tab without patching OpenCode.

Caveats: the URL contains a reusable credential while the server runs; and a
plain reload of the tab shows the login screen, because the web UI does not
persist the credential. Clicking **Open** in the dashboard gives a fresh link.

### Browser project state is per origin

The browser keeps which projects it has "used" and the last one, keyed by the
server, in persistent storage scoped to the page origin (scheme + host + port).
That is why a stable per-project port matters: it keeps each project's browser
origin (and its remembered state) across restarts. A fresh browser profile
starts empty. For the same reason a **copy** is given a port of its own rather
than the copied one (`copied_from`): the original and the copy must not share an
origin.

### API endpoints observed

The V2 API lives under `/api/` (documented, but marked experimental; V1 used
paths without the prefix). Observed in v2.3.0:

- `GET /api/info` — server information.
- `GET /api/location` (optional `location[directory]`) — resolves a directory
  and returns `{directory, project:{id, directory, canonical}}`. Calling it
  registers the project on the server as a side effect; with no parameter it
  returns the server's own working directory.
- `GET /api/project` — registered projects.
- `GET /api/session` (`directory`, `limit`, `order`, `parentID`) — sessions.
- `POST /api/session` — create a session (documented).
- `GET /api/worktree?projectID=…`, `POST /api/worktree/refresh`.

Authentication is HTTP Basic with username `opencode`. Unknown paths fall
through to the frontend HTML, so a missing endpoint returns the app, not a JSON
404.

### The frontend and a possible single-project mode

The web UI is a SolidJS app (`packages/app`). The home page renders two
independent components, `HomeProjects` and `HomeSessions`; a home controller
tracks a `{server, directory}` selection and validates it against the server's
loaded projects. `projects.add(directory)` calls `GET /api/location` and then
marks the project used. Session URLs look like
`/server/<base64(server-url)>/session/<id>`.

This suggests an optional "single-project" mode: on startup, connect to the
current server, call `GET /api/location` to discover its directory, ensure that
project is selected, render `HomeSessions`, and hide `HomeProjects` (project
list, server selector, Add-project button). It should be opt-in so the normal
multi-server interface is unchanged. Hiding the selector is a UI change only;
Fence remains the access boundary. Building it needs Bun and a local frontend
build, so it was deferred.

## Part 3 — Known limitations

- The agent inherits the server's environment, so it can read its own
  `OPENCODE_PASSWORD` and the provider API key. Hiding the key would require a
  separate credential proxy.
- The agent can read and modify its own project's database and session history.
- Fence is described by its authors as defense-in-depth, not a hard boundary
  against actively malicious code.
- A session cannot create a nested sandbox, and this is settled — do not try to
  make it work. Running `bwrap`/`fence` (or `unshare`) inside a session fails
  because of two of the outer sandbox's layers: Landlock allows writes only under
  the project and `/tmp`, so a nested user namespace cannot write its
  `/proc/self/uid_map` (`bwrap: setting up uid map: Permission denied`), and
  Fence's seccomp filter denies `mount` (also `umount2`/`pivot_root`);
  `unshare`/`nsenter` are additionally on Fence's default command-deny list.
  Nested user namespaces are fine in the kernel itself — it is these layers that
  stop it. Consequently, anything that launches the real `bwrap`/`fence` must run
  on the host; the end-to-end tests are in `tests/test_smoke_host.py` and skip
  themselves inside a session (`FENCE_SANDBOX=1`). See also
  `tests/README.md`, "Why a host-only layer exists".
- Hiding OpenCode's project/server selector is a UI simplification, not access
  control.
- A browser allows only about six connections to a single origin, and an OpenCode
  tab keeps several open (the event stream and per-session streams). The dashboard
  reuses a project's tab on each **Open**, but two tabs of the same project can
  still exhaust the limit, after which a further tab's requests hang and OpenCode
  reports the server unreachable. See the README's troubleshooting entry.
- The TUI's private server and a browser server for the same project would open
  the same SQLite database; the per-project lock (Part 1) now prevents running
  both at once.

## Part 4 — Open items

- Dashboard usability work is tracked in
  [`dashboard-ux.md`](dashboard-ux.md).
- Run the OpenCode **desktop app** against a project's sandboxed
  `opencode serve` (a GUI client, so the agent stays inside Fence), rather than
  sandboxing the Electron app itself: that would need a display socket (Wayland;
  X11 is a documented escape), the session D-Bus for portals, `/dev/dri` and
  likely `--no-sandbox` for Chromium, which weakens the containment.
- Optional single-project frontend mode (see above).
- Verify `opencode auth login` **inside** a project (the TUI's `/connect`) end to
  end. The storage path says it should work — credentials live under
  `$XDG_DATA_HOME/opencode/auth.json`, which ocdash points into the project — but
  a login may want a browser or a terminal the sandbox does not give it.
- Hide the provider key from the agent (a local credential proxy).
- Optional systemd user unit to start the dashboard at login.
- Optional local reverse proxy giving each project a stable hostname, so a
  reload keeps working; needs care with streaming responses, WebSockets and
  cookies.
- Automate the `xhost` rule for each login.
- A small audit script to re-check the sandbox after Fence upgrades, including
  the OpenCode permission precedence the per-project `opencode.json` relies on
  (see "The OpenCode half of a grant").
- The public OpenCode permissions docs do not state, and for 2.3.0 misdescribe,
  how a project's `permissions` combine with the shared config. Deliberately not
  reported upstream: the tracker is too busy for a meaningful duplicate search.
  The measured behaviour is recorded above; treat it as liable to change.
- `ocdash.py` still uses the legacy `~/.config/ocweb/` and
  `~/.local/state/ocweb/` paths; consider renaming for consistency.

## Part 5 — Upstream reports

Two security issues were reported to the Fence project (which follows a 90-day
disclosure policy):

1. Default mounts expose `/run` (SSH agent, D-Bus, Docker socket) despite
   `defaultDenyRead: true`.
2. With `-p`, the host `/tmp` is mounted read-write and `denyRead` entries under
   `/tmp` are ignored, exposing pathname Unix sockets (X11 was shown to be an
   escape).

Provider-key exposure and the agent reading its own database are accepted
limitations for now, not reported.
