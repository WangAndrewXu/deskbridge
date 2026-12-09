"""Local preferences shared by the desktop launch methods."""

import os
import sys
import tempfile
from pathlib import Path


def last_peer_path():
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path.home() / "Library" / "Application Support"
    return base / "DeskBridge" / "last-peer.txt"


def load_last_peer():
    try:
        return last_peer_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def save_last_peer(address):
    path = last_peer_path()
    pending = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as file:
            pending = Path(file.name)
            file.write(address + "\n")
        pending.replace(path)
    except OSError:
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass
