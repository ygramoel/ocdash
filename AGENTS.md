# Notes for agents working in this repo

## A nested sandbox cannot work here — do not try

A session runs inside the sandbox ocdash manages, so it cannot itself launch
`bwrap`/`fence` (or `unshare`/`nsenter`). This is deliberate and settled, not a
bug to investigate or fix:

- Landlock allows writes only under the project and `/tmp`, so a nested user
  namespace cannot write its `/proc/self/uid_map` —
  `bwrap: setting up uid map: Permission denied`.
- Fence's seccomp filter denies `mount` (also `umount2`/`pivot_root`), and
  `unshare`/`nsenter` are on Fence's default command-deny list.

Nested user namespaces are fine in the kernel itself; it is these outer layers
that stop it. So anything that launches the real `bwrap`/`fence` must run on the
host: the end-to-end tests live in `tests/test_smoke_host.py` and skip themselves
inside a session (`FENCE_SANDBOX=1`).

See `docs/design-notes.md` (Part 3, "Known limitations") and `tests/README.md`
("Why a host-only layer exists").

## Running the tests

- `tests/run_tests.sh` — fast layer; runs anywhere, including inside a session.
- `tests/run_smoke.sh` — end-to-end; needs the real `bwrap`/`fence`, so run it on
  the host.
