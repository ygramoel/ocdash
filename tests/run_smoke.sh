#!/bin/sh
# Run the host-only end-to-end tests (real bwrap + fence).
# Run this from a normal login shell, outside ocdash.
set -eu
cd "$(dirname "$0")/.."
exec python3 -m unittest discover -s tests -t . -p 'test_smoke_host.py' -v "$@"
