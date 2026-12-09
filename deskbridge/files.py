"""Transfer regular files into an explicitly selected destination."""

import errno
import hashlib
import hmac
import os
import queue
import select
import shutil
import stat
import tempfile
import time
from pathlib import Path

from .wire import read_exact, recv_json, send_json

CHUNK = 128 * 1024
MAX_FILE = 20 * 1024**3
MAX_BATCH = 128
APPROVAL_TIMEOUT = 180
RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{index}" for prefix in ("COM", "LPT") for index in "123456789¹²³"}


def safe_name(name):
    return (isinstance(name, str) and 0 < len(name) <= 240
            and name not in {".", ".."} and not name.endswith((".", " "))
            and all(ord(char) >= 32 and not 0xD800 <= ord(char) <= 0xDFFF
                    and char not in '<>:"/\\|?*' for char in name)
            and len(name.encode("utf-8")) <= 240
            and name.split(".", 1)[0].rstrip().upper() not in RESERVED)


def publish(path, destination, name):
    original = Path(name)
    for index in range(1000):
        candidate = destination / (f"{original.stem} ({index}){original.suffix}" if index else name)
        try:
            if os.name == "nt":
                path.rename(candidate)
            else:
                os.link(path, candidate)
            return candidate
        except FileExistsError:
            continue
    raise OSError("Too many files with the same name. Choose another download folder.")


def file_error(error):
    if error.errno in (errno.EACCES, errno.EPERM):
        return "No write permission for the download folder. Check system permissions or choose another folder."
    if error.errno in (errno.ENOENT, errno.ENOTDIR):
        return "The download folder is missing or was moved. Choose a folder again."
    if error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return "The download folder has insufficient disk space or quota."
    if error.errno == errno.EROFS:
        return "The download folder is on a read-only drive."
    return error.strerror or str(error)


def open_target(directory, size=0):
    if directory is None:
        raise OSError("The receiver has not chosen a download folder.")
    if size and shutil.disk_usage(directory).free < size:
        raise OSError(errno.ENOSPC, "Out of disk space")
    return tempfile.NamedTemporaryFile(prefix=".deskbridge-", suffix=".part",
                                       dir=directory, delete=False)


def verify_destination(directory):
    target = open_target(directory)
    try:
        with target:
            target.write(b"DeskBridge")
    finally:
        Path(target.name).unlink(missing_ok=True)


class FileOffer:
    def __init__(self, items):
        self.items = items
        self.decision = queue.Queue(maxsize=1)

    def respond(self, selected, directory):
        self.decision.put_nowait((selected, directory))


class Files:
    def __init__(self, destination, report, received, present_offer):
        self.destination = destination
        self.report = report
        self.received = received
        self.present_offer = present_offer
        self.outgoing = queue.Queue(maxsize=16)

    def enqueue(self, paths):
        paths = tuple(Path(item) for item in paths)
        queued = False
        for offset in range(0, len(paths), MAX_BATCH):
            try:
                self.outgoing.put_nowait(paths[offset:offset + MAX_BATCH])
                queued = True
            except queue.Full:
                self.report("The transfer queue is full.")
                break
        return queued

    def _prepare_batch(self, paths):
        entries = []
        for path in paths:
            try:
                info = path.lstat()
            except OSError:
                self.report(f"Cannot read: {path.name}")
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE or not safe_name(path.name):
                self.report(f"Skipped: {path.name} (requires a regular local file up to 20 GiB with a supported filename)")
                continue
            entries.append((path, info))
        return entries

    def send_loop(self, sock, stop):
        while not stop.is_set():
            try:
                paths = self.outgoing.get(timeout=0.4)
            except queue.Empty:
                continue
            entries = self._prepare_batch(paths)
            if not entries:
                continue
            send_json(sock, {"files": [{"name": path.name, "size": info.st_size} for path, info in entries]})
            self.report(f"Offered {len(entries)} file(s). Waiting for the receiver to choose.")
            response = recv_json(sock)
            while response.get("waiting") is True and not stop.is_set():
                response = recv_json(sock)
            if stop.is_set():
                return
            selected = response.get("selected")
            if selected is None and response.get("accept") is False:
                self.report("Update DeskBridge on the other computer to select individual files.")
                continue
            if (not isinstance(selected, list) or
                    any(type(index) is not int or not 0 <= index < len(entries) for index in selected) or
                    selected != sorted(set(selected))):
                raise ValueError("Invalid file selection response")
            if not selected:
                self.report(self._peer_failure("Receiver declined", f"{len(entries)} file(s)", response))
                continue
            for index in selected:
                path, original = entries[index]
                self._send_file(sock, path, original)

    def _send_file(self, sock, path, original):
        try:
            if path.is_symlink():
                raise OSError("The file is now a symbolic link.")
            source = path.open("rb")
        except OSError as error:
            send_json(sock, {"skip": True})
            self.report(f"Cannot open {path.name}: {error}")
            return
        with source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, original)
                    or info.st_size != original.st_size or info.st_mtime_ns != original.st_mtime_ns):
                send_json(sock, {"skip": True})
                self.report(f"File changed: {path.name}")
                return
            send_json(sock, {"start": True})
            response = recv_json(sock)
            if response.get("accept") is not True:
                self.report(self._peer_failure("Receiver declined", path.name, response))
                return
            self.report(f"Sending: {path.name}")
            digest = hashlib.sha256()
            remaining = info.st_size
            while remaining:
                data = source.read(min(CHUNK, remaining))
                if not data:
                    raise EOFError("The source file changed during transfer.")
                sock.sendall(data)
                digest.update(data)
                remaining -= len(data)
            sock.sendall(digest.digest())
            response = recv_json(sock)
            if response.get("saved") is True:
                self.report(f"Sent: {path.name}")
            else:
                self.report(self._peer_failure("Transfer failed", path.name, response))

    def _peer_failure(self, label, name, response):
        reason = response.get("reason")
        detail = f" ({reason[:160]})" if isinstance(reason, str) and reason else ""
        return f"{label}: {name}{detail}"

    def receive_loop(self, sock, stop):
        while not stop.is_set():
            if not sock.pending() and not select.select([sock], [], [], 0.4)[0]:
                continue
            batch = recv_json(sock).get("files")
            if batch is None:
                send_json(sock, {"accept": False, "reason": "Update DeskBridge on the sender to select individual files."})
                self.report("Update DeskBridge on the sender to select individual files.")
                continue
            if (not isinstance(batch, list) or not 0 < len(batch) <= MAX_BATCH or
                    any(not isinstance(item, dict) or not safe_name(item.get("name")) or
                        type(item.get("size")) is not int or not 0 <= item["size"] <= MAX_FILE
                        for item in batch)):
                send_json(sock, {"selected": [], "reason": "Invalid file list"})
                continue
            if self.destination() is None:
                send_json(sock, {"selected": [], "reason": "The receiver has disabled file receiving."})
                continue
            selection, directory, reason = self._wait_for_selection(sock, stop, batch)
            if stop.is_set():
                return
            send_json(sock, {"selected": selection, "reason": reason})
            for index in selection:
                self._receive_selected(sock, directory, batch[index])

    def _wait_for_selection(self, sock, stop, batch):
        offer = FileOffer(batch)
        self.present_offer(offer)
        deadline = time.monotonic() + APPROVAL_TIMEOUT
        try:
            while not stop.is_set() and time.monotonic() < deadline:
                try:
                    selected, directory = offer.decision.get(timeout=0.5)
                except queue.Empty:
                    send_json(sock, {"waiting": True})
                    continue
                if not selected or directory is None:
                    return [], None, "The receiver declined these files."
                return sorted(set(selected)), directory, ""
            return [], None, "Timed out waiting for file selection."
        finally:
            self.present_offer(None)

    def _receive_selected(self, sock, directory, item):
        response = recv_json(sock)
        name, size = item["name"], item["size"]
        if response.get("skip") is True:
            self.report(f"The sender skipped: {name}")
            return
        if response.get("start") is not True:
            raise ValueError("Invalid file transfer message")
        try:
            target = open_target(directory, size)
        except OSError as error:
            reason = file_error(error)
            send_json(sock, {"accept": False, "reason": reason})
            self.report(f"Could not receive {name}: {reason}")
            return
        self._receive(sock, target, directory, name, size)

    def _receive(self, sock, target, directory, name, size):
        part = Path(target.name)
        try:
            send_json(sock, {"accept": True})
            digest = hashlib.sha256()
            remaining = size
            write_error = None
            while remaining:
                data = read_exact(sock, min(CHUNK, remaining))
                remaining -= len(data)
                digest.update(data)
                if write_error is None:
                    try:
                        target.write(data)
                    except OSError as error:
                        write_error = error
            checksum = read_exact(sock, 32)
            try:
                target.close()
            except OSError as error:
                write_error = write_error or error
            try:
                if write_error:
                    raise write_error
                if not hmac.compare_digest(digest.digest(), checksum):
                    raise OSError("File checksum mismatch")
                saved = publish(part, directory, name)
            except OSError as error:
                reason = file_error(error)
                send_json(sock, {"saved": False, "reason": reason})
                self.report(f"Could not save {name}: {reason}")
            else:
                send_json(sock, {"saved": True})
                self.received(saved)
        finally:
            try:
                target.close()
                part.unlink(missing_ok=True)
            except OSError as error:
                self.report(f"Could not remove the incomplete file: {file_error(error)}")
