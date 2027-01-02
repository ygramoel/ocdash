# ocdash

[![tests](https://github.com/ygramoel/ocdash/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/ygramoel/ocdash/actions/workflows/tests.yml)

**Run AI coding agents on your own machine — one sandboxed server per project, with local-only data and no shared history between projects.**

ocdash is a small, standard-library-only Python tool that starts
[OpenCode](https://opencode.ai) inside a [Fence](https://github.com/fencesandbox/fence)
sandbox, one server per project, and gives you a local browser dashboard to
add, open, stop, move and remove projects. Each project keeps its own OpenCode data,
settings, caches and sessions inside the project folder, so one project's agent
cannot read another project's files or conversations. A single project can also
be run from the terminal (the TUI) in the same sandbox.

> Status: works on Linux; tested against Fence 0.1.67 and OpenCode 2.3.0.
> Aimed at a single user on a personal Linux desktop, not a multi-tenant server.

New to OpenCode, Fence, bubblewrap or local model providers? Start with the
[introduction](docs/introduction.md).

![The ocdash dashboard: a list of projects, each with Open, Config and related actions](docs/dashboard.png)

## Why

Handing an AI agent the ability to read and write your files raises two very
different questions:

1. **What can it reach?** An agent should be able to work on *this* project and
   nothing else — not your other projects, not your home directory.
2. **Where does the data go?** Conversation history, file snapshots and model
   requests should stay on your machine, apart from the requests you deliberately
   send to your model provider.

Most agent tooling answers neither question clearly: a permissive permission
system is not an OS-level sandbox, and a shared session database means one
project's transcripts are one query away from another project's agent. ocdash
takes the stricter path:

- The **whole agent process** (not just its shell) runs inside Fence, a
  bubblewrap-based sandbox. Filesystem, command and network policy are enforced
  at the OS level, and it **fails closed**: if the sandbox cannot start,
  OpenCode does not start.
- Each project gets its **own OpenCode data, state, cache and npm cache**, kept
  in `<project>/.opencode-local/`, so nothing is shared between projects.
- The launcher talks to **any OpenAI-compatible provider**; the author uses
  [Melious](https://melious.ai), which offers European-hosted inference, but no
  provider is special-cased.
- You can use OpenCode's **browser interface** or its **terminal interface**
  (TUI); both run the whole agent inside Fence.

See [Security model](#security-model-and-what-it-does-not-protect) for an honest
account of what this does and does not protect.

## Architecture

```
   your browser ──▶ ocdash dashboard (127.0.0.1:8750)
   your terminal ─▶ octui.py [project]  (or ocweb.py)
                          │  add / open / stop / move / remove
                          │  (one server per project; one TUI per project)
          ┌───────────────▼───────────────────────────────────────┐
          │  fence -p <port> --                                   │
          │      opencode serve --hostname 127.0.0.1 --port <port>│
          │  fence -- opencode --standalone                       │
          │  (Fence runs bubblewrap itself)                       │
          └───────────────┬───────────────────────────────────────┘
                          │  project-local storage
          ┌───────────────▼───────────────┐
          │  <project>/.opencode-local/   │  data, state, cache, npm-cache
          └───────────────────────────────┘
                          ▲
          filesystem / command / network policy
          ~/.config/fence/fence.jsonc
```

## Components

| File | What it does |
|------|--------------|
| `ocdash.py` | Local dashboard. Lists projects, starts/stops their sandboxed servers, moves or renames a project's folder, opens the browser already logged in, and shows logs, per-run credentials and session transcripts (HTML or PDF). |
| `ocweb.py` | Single-project browser launcher, for use from the command line. Shares the same sandbox launch and storage layout as the dashboard. |
| `octui.py` | Single-project terminal (TUI) launcher. Runs OpenCode's TUI with a private server in the same sandbox and storage layout. |
| `octranscript.py` | Render a project's OpenCode session as Markdown, HTML or PDF from the command line. Shares its database reading and rendering with the dashboard's **Transcript** action. |
| `occommon.py` | Shared helpers used by `ocdash.py`, `ocweb.py` and `octui.py` (private storage, sandbox environment and command, project-local Fence policy). |

All of them require only the Python standard library — no database, no
background service.

## How it works

- **One sandboxed server per project.** For a project, ocdash runs:
  ```
  fence -p PORT -- opencode serve --hostname 127.0.0.1 --port PORT
  ```
  Fence runs bubblewrap itself and discovers its own policy using the project
  as the working directory. ocdash does not wrap Fence in another bubblewrap: a
  nested unprivileged user namespace is refused on Ubuntu 24.04+/Mint, so the
  wrapper would stop the sandbox from starting.
- **Project-local storage.** `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`
  and npm's cache/log paths point inside `<project>/.opencode-local/`, so session
  databases, snapshots and caches never leave the project. `TMPDIR` points at a
  short per-project directory under the system temp directory: Fence puts its
  bridge sockets there and shares only that directory with the sandbox, so the
  host's real `/tmp` stays hidden. It has to be short, because a Unix socket path
  is limited to about 107 bytes.
- **Automatic login.** Each start gets a fresh random password, passed to the
  server as `OPENCODE_PASSWORD`. The browser is opened with `?auth_token=…`, so
  there is no login screen and no copy-paste. The password is never written to
  disk.
- **Stable port per project.** The chosen port is saved in
  `.opencode-local/port`, so each project keeps its own browser origin (and thus
  its own remembered project/session state).
- **Terminal interface, same sandbox.** `octui.py` runs
  `fence -- opencode --standalone` for one project. `--standalone` gives the TUI
  its own private server, so one terminal is one project and no shared
  background service is started. There is no port and no password; the terminal
  is passed straight through.
- **One instance per project.** `ocdash.py`, `ocweb.py` and `octui.py` take an
  advisory lock on `<project>/.opencode-local/lock` for as long as a project is
  open, so the terminal and a browser server cannot use the same data at once.
  The launcher passes the lock's file descriptor to Fence, which holds it for the
  sandbox's lifetime; the kernel drops the lock when Fence exits, so there is no
  stale lock to clear.
- **Fail closed.** OpenCode is only ever started through Fence. A missing or
  broken policy makes the start fail; there is no unsandboxed fallback.

### Moving or renaming a project

The dashboard's **Move** action is the supported way to move or rename a
project's folder. It moves the folder on disk and follows it in the list, so none
of the manual steps are missed. Because the project's data lives in
`<project>/.opencode-local/`, its sessions, settings and stable port move with
it. **Move** is disabled while the project is open — its server running, a
terminal session in `octui.py`, or another launcher — with a tooltip saying why;
stop it first. It accepts only destinations inside your `roots`. A move across
filesystems copies the folder instead of renaming it.

OpenCode records a project's folder as an absolute path, and for a plain folder
its identity is derived from that path. Left alone, a move would therefore leave
the project — and its sessions — named after the old location in OpenCode's own
UI. **Move** follows the change into the project's OpenCode database, so a
renamed folder keeps its name and its sessions. A git project needs nothing:
OpenCode identifies it independently of the path and repairs itself.

A move made **by hand, or with an older ocdash**, and a **copy** of a project,
can still leave sessions filed under a different path (OpenCode then shows the
other path's name). The dashboard notices: the project's status shows how many
sessions are filed elsewhere, and **Repair** (under the **⋯** menu) moves them to
the current path. A **Move** now folds such locations in automatically. The old
entries are archived, not deleted, so their sessions are kept. A copy is also
given its own port, so it does not share the original's browser origin.

Doing it by hand also works: stop the project, **Remove** it from the dashboard
without deleting its data, move the folder, then **Add project…** again. The
stored path points at the old location until you re-add it, so the entry shows
"missing" in between.

## Requirements

- Linux with user namespaces enabled
- [`bwrap`](https://github.com/containers/bubblewrap) and `socat`
- [`fence`](https://github.com/fencesandbox/fence) (tested with 0.1.67)
- the [OpenCode](https://opencode.ai) **CLI** 2.x — not the desktop app, which is
  a GUI and cannot serve inside the sandbox (see
  [Troubleshooting](#troubleshooting))
- Python 3.8+ (standard library only), including the `sqlite3` module. A Python
  built from source without the SQLite development files lacks it; see
  [Troubleshooting](#troubleshooting).
- A Fence policy that denies by default, and — recommended, not required — an
  OpenCode config with a provider. Without one, OpenCode's **free** models still
  work; they are served by OpenCode itself, so the policy has to let the project
  reach `opencode.ai` (`models.dev` supplies the model catalog). For the terminal
  interface the policy must also set `"allowPty": true` and allow reading the
  OpenCode install (`~/.opencode`, `~/.config/opencode`) — the example policy
  below does all of this.

## Install

```sh
git clone https://github.com/ygramoel/ocdash.git
cd ocdash
chmod +x ocdash.py ocweb.py octui.py octranscript.py
install -m755 ocdash.py ocweb.py octui.py octranscript.py occommon.py ~/.local/bin/   # or any directory on PATH
```

To update later, reinstall the same way (or, instead of copying, symlink
`ocdash.py`, `ocweb.py`, `octui.py`, `octranscript.py` and `occommon.py` from
this directory into your `PATH`; the scripts import `occommon.py`, so a symlink
must resolve to a directory that also contains it), then restart the dashboard.
See [Troubleshooting](#troubleshooting).

## Quick start

From a clone, run the dashboard:

```sh
ocdash.py
```

On first run it checks that the sandbox tools are present — and stops with a
clear message if one is missing — then opens `http://127.0.0.1:8750/` and creates
`~/.config/ocweb/config.json`. `ocdash.py --check` prints a fuller checklist
(missing config files, no provider, a `roots` entry that does not exist) and
exits, without starting anything. Then click **Add project…**, pick a folder
under an allowed root, and **Open**: Open is checked first, so a project that
cannot start is reported in its dashboard row rather than in a new tab, and later
Opens reuse the project's tab.

The steps below are the detail behind the preflight; start each file from
[`examples/`](examples/), which carry the comments and the settings this needs
(Fence's own `fence config init` produces a bare file instead). Steps 2 and 3 are
optional to begin with: OpenCode's free models work with no provider configured,
so a first project can run straight away.

1. A Fence policy at `~/.config/fence/fence.jsonc`
   ([`examples/fence.jsonc`](examples/fence.jsonc)). The important part is
   `"runtimeExecPolicy": "argv"`, which makes command rules reach the commands an
   agent runs indirectly.
2. Your provider key in the environment, e.g. `MELIOUS_API_KEY`. Keep it in a
   file only you can read and let your shell source that — do not write the
   `export` inline, because `~/.profile` is world-readable by default:

   ```sh
   umask 077
   install -d -m 700 ~/.config/ocdash
   printf 'export MELIOUS_API_KEY=%s\n' 'your-key' > ~/.config/ocdash/env

   # then, in ~/.profile (your shell reads this file; ocdash never does):
   [ -r "$HOME/.config/ocdash/env" ] && . "$HOME/.config/ocdash/env"
   ```

   Check the whole chain with `stat -c '%a %n' ~ ~/.profile ~/.config/ocdash/env`,
   and `chmod 700 ~` if your home is `755`: that lets other users read anything
   world-readable in it. Mode 600 stops *other users*, not your own processes —
   every child of the shell inherits the key, the agent included. For the
   narrower version, have a wrapper fetch the key from a keyring (`secret-tool`)
   or `pass`, export it, and `exec ocdash.py "$@"`; then no secret sits in your
   profile at all.
3. An OpenCode provider in `~/.config/opencode/opencode.jsonc`
   ([`examples/opencode.jsonc`](examples/opencode.jsonc)).

Steps 2 and 3 are edits on the host, and deliberately not something the agent can
do for you: the sandbox lets it read `~/.config/opencode`, never write it (that
rule keeps an agent from changing how it reaches the network). So ask it to work
out what your provider block should say, and make the edit yourself.

`opencode auth login` is the other way to connect a provider, but run it
**inside** the project — the TUI's `/connect` — not on the host: OpenCode keeps
logins in its data directory, which ocdash points into the project, so a
host-side login is invisible to a project's agent.

For a single project from the shell:

```sh
cd ~/projects/myproject
ocweb.py --init     # first time only
ocweb.py            # browser interface, later

octui.py            # terminal (TUI) interface, same project storage
```

`--init` in either launcher prepares the shared per-project storage, so it is
only needed once.

## Terminal interface (TUI)

`ocweb.py` and the dashboard serve OpenCode's browser interface. `octui.py`
runs OpenCode's terminal interface for a single project instead, in the same
sandbox:

```sh
cd ~/projects/myproject
octui.py            # after --init (either launcher); run octui.py --init if needed
```

- It runs `fence -- opencode --standalone`, so the TUI gets its own private
  OpenCode server: one terminal is one project, with no shared background service
  and no per-user session database.
- It uses the same `<project>/.opencode-local/` storage and the same
  `<project>/fence.json` policy (with the derived `<project>/opencode.json`), so
  the browser and terminal interfaces share that project's sessions and settings.
- It needs an interactive terminal, and supports the same `--allow-read` /
  `--allow-write` / `--allow-domain` flags as `ocweb.py`.
- Opening your editor (**Ctrl+X** then **E**, or `/editor`) runs `$EDITOR` /
  `$VISUAL` **inside the sandbox**, so make sure the variable is exported. The
  editor is a subprocess, so it runs below OpenCode's permission layer and Fence
  decides what it can read; to use your own editor config, allow its paths
  read-only in your Fence policy (see the commented block in
  [`examples/fence.jsonc`](examples/fence.jsonc)). `/editor` edits the prompt;
  use shell mode or the agent's `edit` tool to change files. The agent's **own**
  `read`/`edit` tools are different — those ask OpenCode's `permissions` first,
  which is why a project with extra access also gets an `opencode.json` (see
  [per-project configuration](docs/per-project-config.md)).
- A project can be open in only one of the three places at a time. `octui.py`,
  `ocweb.py` and the dashboard take a per-project lock and refuse, naming the
  tool that already has it, if it is open elsewhere. The kernel releases the
  lock when the holder exits, so a crash never leaves a stale lock.

## Configuration

### `~/.config/ocweb/config.json`

```json
{
  "port": 8750,
  "roots": ["~/work", "~/projects"]
}
```

`roots` limits which folders the dashboard may browse and add. Only
non-hidden subfolders below a root are allowed. If `~/work` does not exist on
first run, the default root is your home directory.

### `~/.config/fence/fence.jsonc`

Start from [`examples/fence.jsonc`](examples/fence.jsonc). It denies reads by
default, allows writes only to the project (`.`), and returns a network
allowlist for your provider, GitHub and package registries. The example also
carries commented, opt-in reads for your terminal-editor config and — after you
audit it for credentials — `~/.gitconfig`.

### `~/.config/opencode/opencode.jsonc`

See [`examples/opencode.jsonc`](examples/opencode.jsonc). The important part is
an OpenAI-compatible provider whose API key comes from an environment variable.

### Per-project overrides

A single project can add extra folders (for example, a data folder shared with a
few projects), extra web domains, and command rules, without touching the shared
config. From the dashboard, use the **Config** button (its **Show resolved
rules** button prints the resolved policy); from the command line, use
`ocweb.py --allow-read`, `--allow-write`, `--allow-domain`, `--deny-command` and
`--allow-command`. The folder and domain additions are written to the project's
**host-side** policy (`~/.config/ocdash/projects/<id>/policy.jsonc`) and mirrored
into a derived `<project>/opencode.json` for OpenCode's own permission layer;
`command.deny` blocks a command in the project and `command.allow` permits one
the shared config denies (Fence checks `allow` first). The generated Fence policy
is passed with `--settings`, and every policy-feeding project file is in Fence's
`denyWrite`, so the agent can never rewrite its own confinement.
See [`docs/per-project-config.md`](docs/per-project-config.md).

### Keep the private data out of Git and file sync

`.opencode-local/` holds databases and caches that must not be committed or
synced. ocdash writes a `.gitignore` containing `*` inside it automatically, but
also add `.opencode-local/` to your project's `.gitignore` (and, for Seafile
users, `*/.opencode-local/` to `seafile-ignore.txt`).

## Security model, and what it does *not* protect

**Protected:**

- The agent and every command it runs execute inside Fence's filesystem,
  process and network namespaces. Other projects, your home directory and other
  processes are out of reach.
- Each project has its own database, so transcripts and snapshots are not shared.
- Servers bind to `127.0.0.1` only, with per-run random credentials.

**Accepted limitations — read this before trusting it with secrets:**

- The agent inherits the server's environment, so it can read its own
  `OPENCODE_PASSWORD` and your provider API key (e.g. `MELIOUS_API_KEY`). Hiding
  the key would require a separate credential proxy.
- The agent can read and modify *its own* project's OpenCode database and
  session history.
- Fence's own documentation describes it as defense-in-depth, not a guarantee
  against a determined sandbox escape.
- The dashboard runs *outside* the sandbox (it starts processes). It is
  loopback-only, token-protected, checks the `Host` header, and restricts
  browsing to `roots`.

**Fence `-p` note.** Exposing a port with `-p` makes Fence share the directory
holding its bridge sockets — `os.TempDir()` — with the sandbox. ocdash points
`TMPDIR` at a short per-project directory under the system temp directory, so
Fence shares only that directory and the host's real `/tmp` (and the sockets in
it, for example X11) stays hidden; Fence's own `--tmpfs /tmp` does the rest.
(The underlying `-p` behaviour was reported upstream.)

## Files ocdash creates

```
~/.config/ocweb/config.json     dashboard port and allowed roots (mode 600)
~/.config/ocweb/projects.json   the project list (mode 600)
~/.config/ocweb/secret          dashboard access token (mode 600)
~/.local/state/ocweb/logs/      one log per project server
<project>/.opencode-local/      per-project data (git-ignored)
<project>/fence.json            per-project extra access, when configured
<project>/opencode.json         OpenCode permissions derived from fence.json
```

## Troubleshooting

- **`ModuleNotFoundError: No module named '_sqlite3'`** — the `python3` on your
  `PATH` was built without SQLite support, which is common for a Python installed
  with pyenv, conda or from source without the SQLite development files. See which
  one runs with `python3 -c "import sys; print(sys.executable)"`, then either run
  ocdash with your system Python (`/usr/bin/python3 ocdash.py`) or install the
  development files and rebuild it (`sudo apt install libsqlite3-dev`, then, for
  pyenv, `pyenv install --force <version>`).
- **"port … already in use"** — a previous server did not stop cleanly. Stop it
  from the dashboard, or delete `<project>/.opencode-local/port` to pick a new one.
- **Blank or stale OpenCode tab** — the web UI does not keep credentials across a
  reload. Go back to the dashboard and click **Open** for a fresh link.
- **"Can't reach this server" after opening a second tab** — the dashboard serves
  one server per project, but a browser allows only about six connections to one
  origin, and an OpenCode tab keeps several open (the event stream and per-session
  streams). Two tabs of the same project can exhaust that, and the next tab's
  requests hang until OpenCode reports the server unreachable. **Open** reuses the
  project's tab, so keep to one tab per project; different projects use different
  ports and do not interfere. Closing a surplus tab frees the connections, and
  the waiting tab recovers on its own.
- **Start fails** — open **Log** in the dashboard; a Fence policy error appears there.
- **`Cannot open: … the OpenCode desktop app`**, or a start that fails with a
  Wayland/X11 windowing error (`event loop: OS windowing error: …`) — the
  `opencode` in `PATH` is the desktop app, not the CLI. The sandbox has no display
  (deliberately, see [design notes](docs/design-notes.md)), so a GUI cannot run in
  it. Open refuses this before opening a tab, and `ocdash.py --check` warns at
  start-up. Install the CLI (`curl -fsSL https://opencode.ai/v2/install | bash`,
  or `npm install -g @opencode/cli`), then check that `command -v opencode`
  resolves to it: the desktop package installs a command called `opencode` too —
  in `/usr/bin` on Debian, Ubuntu and Mint — so PATH order decides which one wins.
- **`octui.py` says it needs a terminal** — run it from an interactive shell,
  not from a script or a tool that captures output.
- **The TUI starts but exits at once, or its commands fail** — the project's
  policy must set `"allowPty": true` and allow reading the OpenCode install
  (`~/.opencode`, `~/.config/opencode`); check with `fence config show` in the
  project directory.
- **"this project is already open in …"** — the project is in use by another
  `ocdash.py` / `ocweb.py` / `octui.py` instance; the message names it, with its
  pid. Stop that one first (the dashboard's **Stop**, or Ctrl+C in the terminal).
  There is no stale lock to remove.
- **Dashboard port busy** — change `port` in `config.json` and restart.
- **Changed the code, but nothing changed in the browser** — the dashboard serves
  the HTML compiled into the running Python process, so editing `ocdash.py` has
  no effect until the dashboard itself is restarted, and reloading the page will
  not help. If you run an installed copy (for example in `~/bin` or
  `~/.local/bin`), reinstall it after every change; otherwise the copy on your
  `PATH` stays stale. Changes to `ocweb.py` take effect the next time you run it.

## Status and roadmap

Working: multi-project dashboard, per-project sandboxed servers, local storage,
automatic login, stable ports, the terminal (TUI) interface, clean shutdown.

Open (see the issue tracker): running the OpenCode desktop app against a
project's sandboxed server; a single-project view that hides OpenCode's project
selector; hiding the provider key from the agent; optional systemd autostart;
running the dashboard as a local reverse proxy for stable URLs.

## Design and development notes

The reasoning behind the sandbox and the OpenCode integration, including known
limitations and open items, is in
[`docs/design-notes.md`](docs/design-notes.md).

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to help
and [CHANGELOG.md](CHANGELOG.md) for what has changed. To report a security
issue, please follow [SECURITY.md](SECURITY.md) instead of opening a public
issue.

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgements

Built on [Fence](https://github.com/fencesandbox/fence) /
[bubblewrap](https://github.com/containers/bubblewrap) and
[OpenCode](https://opencode.ai).
