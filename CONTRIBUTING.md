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
- Match the surrounding style. The storage, environment and policy helpers
  shared by the launchers live in `occommon.py`, imported by `ocweb.py` and
  `octui.py`; keep the entry-point scripts thin and put shared logic there.
  (`ocdash.py` is still self-contained; migrating it is an open item.)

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

There is no automated test suite yet. When you change the dashboard, exercise the
affected endpoint and the page in a browser. When you change the sandbox launch,
run it against the real `fence` and `opencode` and confirm the agent still cannot
read files outside its project.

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
