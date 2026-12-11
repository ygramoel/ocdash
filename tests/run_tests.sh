#!/bin/sh
# Run the tests that work anywhere, including inside an ocdash sandbox.
set -eu
cd "$(dirname "$0")/.."
exec python3 -m unittest discover -s tests -t . -v "$@"
