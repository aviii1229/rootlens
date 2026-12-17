#!/usr/bin/env sh
# RootLens - macOS/Linux launcher. First run creates a virtual environment.
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt || exit 1
fi
exec .venv/bin/python -m rootlens
