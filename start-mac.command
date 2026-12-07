#!/usr/bin/env bash
# Double-click to start Drop & Download on a Mac (Linux: run ./start-linux.sh).
# The first run sets everything up (a minute or two); later runs start straight away.
cd "$(dirname "$0")" || exit 1

fail() { echo; echo "$1"; read -r -p "Press Enter to close." _; exit 1; }

if [ ! -f .venv/.setup-done ]; then
    PY="$(command -v python3 || command -v python)" || fail "Python 3.9 or newer is required. Install it from https://www.python.org/downloads/"
    "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || fail "Python 3.9 or newer is required. Install it from https://www.python.org/downloads/"
    echo "First run: setting up Drop & Download..."
    "$PY" -m venv .venv &&
        .venv/bin/python -m pip install --upgrade pip &&
        .venv/bin/python -m pip install -r requirements.txt &&
        { echo n | .venv/bin/spotdl --download-ffmpeg; } &&
        { echo n | .venv/bin/spotdl --download-deno; } ||
        fail "Setup failed. Check your internet connection and try again."
    touch .venv/.setup-done
fi

.venv/bin/python app.py || fail "The app exited with an error."
