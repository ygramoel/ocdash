# Contributing

Thanks for your interest in ocdash. This is a small, single-maintainer project;
issues and pull requests are welcome.

## Ways to help

- **Bug reports** — open an issue with what you did, what you expected, and what
  actually happened, plus your OS, `fence --version` and `opencode --version`.
- **Feature requests** — open an issue describing the use case. Keep the goals in
  mind: local-only data, one sandbox per project, and a small, auditable tool.
- **Documentation and examples** — improvements to the README and `docs/`.
- **Code** — small, focused pull requests.

Please **do not report security problems in public issues**; see
[SECURITY.md](SECURITY.md).

## Before you start

This tool exists to keep an AI agent contained, so changes that touch the sandbox
or the dashboard's security deserve extra care:

- Keep the sandbox **fail-closed**: OpenCode must never start outside Fence.
- The dashboard runs outside the sandbox and can start processes. Keep its checks
  (loopback-only, bearer token, `Host` header, `roots` restriction) intact.
- Prefer the Python standard library. A new dependency needs a good reason and
  should be discussed in an issue first.
- Match the surrounding style. The storage, environment, sandbox-command and
  policy helpers shared by the launcher scripts live in `occommon.py`, imported
  by `ocdash.py`, `ocweb.py` and `octui.py`; keep the entry-point scripts thin
  and put shared logic there.

## Development

There are no third-party dependencies and no build step.

```sh
# run the dashboard from a checkout
./ocdash.py

# run the single-project launchers
./ocweb.py --init ~/projects/demo
./octui.py ~/projects/demo
```

At minimum, check that your changes compile:

```sh
python3 -m py_compile ocdash.py ocweb.py octui.py occommon.py
```

Run the automated tests:

```sh
tests/run_tests.sh    # fast; runs anywhere, including inside ocdash
tests/run_smoke.sh    # end-to-end; needs real bwrap/fence, so run it outside ocdash
```

The fast layer covers the shared helpers, the dashboard and the launchers (the
launchers run against stub sandbox tools, so no real sandbox is created). The
smoke layer exercises the real `bwrap`/`fence` wrapping and skips itself
automatically when the tests run inside a sandbox — a nested sandbox cannot be
created there, because Fence's Landlock layer denies the `/proc/self/uid_map`
write it needs and its seccomp filter denies `mount`. See `tests/README.md` for
the two layers and what each covers.

CI (`.github/workflows/tests.yml`) runs the fast layer on every push, and can be
run on demand from the repository's Actions tab. The smoke layer is not run
there — it needs the real Fence and a sandbox — so run it locally when you change
the sandbox launch.

Releasing: pushing a `vX.Y.Z` tag runs `.github/workflows/release.yml`, which
runs the fast layer once more and then publishes a GitHub Release titled `vX.Y.Z`
with that version's section from [CHANGELOG.md](CHANGELOG.md) as its notes (the
same body the manual `gh release create` produced). It can also be run on demand
for a tag that already exists.

## Pull requests

1. Fork the repository and branch off `main`.
2. Keep commits focused and explain the "why" in the message.
3. Update the README, `docs/` and [CHANGELOG.md](CHANGELOG.md) when behaviour
   changes.
4. Make sure `python3 -m py_compile ocdash.py ocweb.py octui.py occommon.py`
   passes.

## License

By contributing, you agree that your contributions are licensed under the
[MIT License](LICENSE).
