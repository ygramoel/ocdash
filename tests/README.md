# Tests

Two layers, because some things cannot be tested from inside ocdash's own
sandbox:

| Layer | Files | Needs | Runs inside ocdash? |
|-------|-------|-------|---------------------|
| Fast / anywhere | `test_occommon.py`, `test_ocdash.py`, `test_launchers.py`, `test_octranscript.py` | Python 3 only | yes |
| Host-only end-to-end | `test_smoke_host.py` | real `bwrap`, `fence` + `socat` | no (auto-skips) |

Standard library only (`unittest`); no third-party dependency, no build step.

## Run everything that works here

```sh
tests/run_tests.sh
```

or directly:

```sh
python3 -m unittest discover -s tests -t . -v
```

`-t .` matters: it puts the repository root on `sys.path` so the tests can
`import occommon`, `ocweb`, `octui` and `ocdash`.

## Run the host-only end-to-end tests

From a normal login shell, **outside** ocdash:

```sh
tests/run_smoke.sh
```

`test_smoke_host.py` skips itself when `FENCE_SANDBOX=1`, when the real `bwrap`,
`fence` or `socat` is missing, or when a trivial `bwrap --dev-bind / / --tmpfs
/tmp /bin/true` cannot start, so it is safe to run the whole suite
(`tests/run_tests.sh`) either way; only the smoke tests will be reported as
skipped inside ocdash.

## Why a host-only layer exists

The fast tests never create a sandbox, so they run anywhere. The smoke tests
launch the real command

```
fence -p PORT -- opencode serve ...
```

which cannot run inside the ocdash sandbox: Fence's own bubblewrap cannot create
a user namespace there. The outer sandbox's Landlock layer allows writes only
under `/tmp` and the project, so the namespace cannot write
`/proc/self/uid_map` (`bwrap: setting up uid map: Permission denied`), and
Fence's seccomp filter denies `mount`. That is why the sandbox-launch tests are
kept separate and run on the host instead.

To keep the smoke tests free of a model provider, they substitute a stub
`opencode` that only serves a minimal HTTP API, placed inside the project (which
the policy allows executing). Real `bwrap` and `fence` still run, so the sandbox
command, the `-p` port bridge and the launchers' readiness poll are all exercised
for real.

The fixtures live in a scratch directory that the sandbox can actually see. It
defaults to the XDG cache directory (`$XDG_CACHE_HOME`, or `~/.cache`); override
it with `OCDASH_SMOKE_TMP`. It must not be under `/tmp`, because the real command
mounts a private tmpfs there (hiding it). Nothing else about the location
matters: Fence binds exactly what each test needs — the project as `.`
(`allowWrite`) and `shared` via `allowRead`.

## Stub sandbox tools (`tests/stubs`)

`test_launchers.py` puts `tests/stubs` first on `PATH`, so the launchers see a
fake `bwrap`, `fence`, `opencode` and `socat` and never build a real sandbox:

* `fence` records each invocation (argv, cwd, the XDG/npm/`TMPDIR`/`OPENCODE_*`
  environment) to the file named by `OCDASH_TEST_STUB_LOG`, then, for a
  `-p PORT ... serve` invocation, serves HTTP on `PORT` so the launcher reaches
  "Server ready". This is what lets the whole `ocweb.py` path run without a real
  sandbox. It also answers `fence config show` with a small resolved config, so
  `ocdash.py`'s Show resolved rules action can be tested.
* `bwrap` exists only to satisfy the launchers' preflight check: Fence needs
  bubblewrap, but the launchers no longer call it themselves.
* `opencode` is the minimal HTTP server, reused by the host-only smoke tests.
* `socat` exists only to satisfy the launchers' preflight check; `fence` is
  stubbed here, so it is never run.

The stubs are plain Python scripts and rely on their executable bit; keep it set
(`chmod +x tests/stubs/*`). The environment variable `OCDASH_TEST_STUB_HANG=1`
makes the `fence` stub block when it would otherwise exit at once, which is
useful when poking at things by hand.

## What is covered

* `test_occommon.py` — auth token/login URL, port helpers, private storage
  layout and permissions, project resolution, stored ports, the managed
  per-project Fence policy (absent/local/shadowed/foreign, validation,
  extension) and the derived OpenCode permissions file, the project lock, and
  the exact `fence` command vectors and sandbox environment.
* `test_ocdash.py` — root and hidden-folder checks, project ids, port
  allocation, the project store, the config loader, `App` routes (add/browse/
  mkdir/policy/verify/log), the move/rename action (path and id follow the
  folder, data and port kept, locked/outside-root/existing-target refusals), the
  transcript routes (session listing and the HTML/PDF hand-off links), and the
  HTTP layer (token, `Host`, JSON, size limits, security headers, 404).
* `test_octranscript.py` — reading a project's session database (list and read a
  session), the Markdown→HTML renderer (headings, bold, code, lists, tables,
  escaping) and the tool/reasoning toggles.
* `test_launchers.py` — the launchers end to end against the stubs: the exact
  command line, the lock fd, the per-project environment, the saved port, the
  `--init` gate, an in-use port, a second instance reporting the lock, policy
  flags (writing both `fence.json` and the derived `opencode.json`), and the TUI
  command.
* `test_smoke_host.py` — with the real sandbox: a `denyRead` path is really
  unreadable (with a positive control proving the allow-read directory is
  visible), `ocweb.py` starts and answers, and the dashboard starts, opens and
  stops a project.
