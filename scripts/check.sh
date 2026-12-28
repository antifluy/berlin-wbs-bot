#!/usr/bin/env bash
# Local check: compile code and run all unit tests.
# Extra arguments go to unittest (for example: bash scripts/check.sh -v).
set -euo pipefail
cd "$(dirname "$0")/.."
export BOT_TOKEN="${BOT_TOKEN:-1:test}"
python -m compileall -q wbsbot portals flatbot.py watchdog.py
python -m unittest discover -s tests "$@"
