#!/usr/bin/env bash
set -euo pipefail

# All code for the controller checks is in this checkout.
cd "$(dirname "$0")/.."
exec "${PYTHON:-python3}" test/klippy/test_winch.py "$@"
