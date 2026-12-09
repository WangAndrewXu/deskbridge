#!/bin/sh
set -eu

cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
    python=''
    for candidate in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        if "$candidate" -c 'import sys, tkinter; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            python="$candidate"
            break
        fi
    done
    if [ -z "$python" ]; then
        echo 'Install Python 3.11 or newer with Tk, then open this launcher again.' >&2
        exit 1
    fi
    "$python" -m venv .venv
fi

if ! cmp -s pyproject.toml .venv/deskbridge-installed.toml; then
    echo 'Installing DeskBridge dependencies. Keep your network connection active.'
    .venv/bin/python -m pip install .
    cp pyproject.toml .venv/deskbridge-installed.toml
fi

exec .venv/bin/python -m deskbridge
