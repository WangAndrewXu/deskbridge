"""Send the live pixels of one explicitly chosen window to a paired desktop."""

import ctypes
import io
import logging
import os
import secrets
import select
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .wire import read_exact, recv_json, send_json

logger = logging.getLogger(__name__)

FRAME_LIMIT = 512 * 1024
FRAME_SIZE = (1152, 720)
FRAME_INTERVAL = 0.18
NO_PICTURE = "The shared window shows a black screen. Keep it visible, check screen recording permissions, or select another window."


@dataclass(frozen=True)
class Window:
    handle: int
    title: str
    bounds: tuple
    owner: int


def list_windows(request_permission=False, include_self=False):
    if sys.platform == "win32":
        return _windows()
    if sys.platform == "darwin":
        import Quartz as q

        if request_permission and not q.CGPreflightScreenCaptureAccess():
            q.CGRequestScreenCaptureAccess()
            raise PermissionError("Grant Screen & System Audio Recording permission to Python or Terminal in macOS System Settings, then reopen DeskBridge.")
        windows = []
        for info in q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, q.kCGNullWindowID):
            if (info.get(q.kCGWindowLayer) != 0 or
                    (not include_self and info.get(q.kCGWindowOwnerPID) == os.getpid())):
                continue
            bounds = info.get(q.kCGWindowBounds)
            title = info.get(q.kCGWindowName) or info.get(q.kCGWindowOwnerName)
            if bounds and title and bounds["Width"] > 50 and bounds["Height"] > 30:
                left, top = int(bounds["X"]), int(bounds["Y"])
                windows.append(Window(int(info[q.kCGWindowNumber]), str(title),
                                      (left, top, left + int(bounds["Width"]), top + int(bounds["Height"])),
                                      int(info[q.kCGWindowOwnerPID])))
        return windows
    return []


def _windows():
    user = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user.IsWindowVisible.argtypes = user.IsIconic.argtypes = (wintypes.HWND,)
    windows = []

    @callback_type
    def visit(handle, _data):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if pid.value == os.getpid() or not user.IsWindowVisible(handle) or user.IsIconic(handle):
            return True
        title = ctypes.create_unicode_buffer(256)
        bounds = wintypes.RECT()
        if (user.GetWindowTextW(handle, title, len(title)) and
                user.GetWindowRect(handle, ctypes.byref(bounds)) and
                bounds.right - bounds.left > 50 and bounds.bottom - bounds.top > 30):
            windows.append(Window(handle, title.value, (bounds.left, bounds.top, bounds.right, bounds.bottom),
                                  pid.value))
        return True

    user.EnumWindows(visit, 0)
    return windows


def capture(window):
    from PIL import Image, ImageGrab

    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "window.png"
            subprocess.run(["/usr/sbin/screencapture", "-l", str(window.handle), "-o", "-x", str(target)],
                           check=True, timeout=3, capture_output=True)
            with Image.open(target) as image:
                image.thumbnail(FRAME_SIZE)
                return image.convert("RGB")
    with ImageGrab.grab(window=window.handle) as image:
        image.thumbnail(FRAME_SIZE)
        return image.convert("RGB")


def is_black(image):
    left, top = image.width // 20, image.height // 5
    with image.crop((left, top, image.width - left, image.height - image.height // 20)) as content:
        return all(peak <= 4 for _, peak in content.getextrema())


class GraphicsCapture:
    """Capture pixels from an explicitly selected window via Windows Graphics Capture."""

    def __init__(self, window):
        from PIL import Image
        from windows_capture import WindowsCapture

        self.frame = None
        self.ready = threading.Event()
        self.capture = WindowsCapture(window_hwnd=window.handle, cursor_capture=False)
        last_update = 0.0

        @self.capture.event
        def on_frame_arrived(frame, _control):
            nonlocal last_update
            now = time.monotonic()
            if now - last_update >= FRAME_INTERVAL:
                image = Image.frombytes("RGB", (frame.width, frame.height),
                                        frame.frame_buffer.tobytes(), "raw", "BGRX")
                image.thumbnail(FRAME_SIZE)
                self.frame = image
                last_update = now
                self.ready.set()

        @self.capture.event
        def on_closed():
            self.ready.set()

        try:
            self.control = self.capture.start_free_threaded()
        except Exception as error:
            # The extension reports capture startup failures as built-in Exception.
            raise OSError("Windows Graphics Capture could not open the selected window.") from error

    def read(self):
        self.ready.wait(0.7)
        frame = self.frame
        return frame.copy() if frame is not None else None

    def close(self):
        try:
            self.control.stop()
        except Exception:
            logger.debug("Could not stop Windows Graphics Capture", exc_info=True)


class MacGraphicsCapture:
    """Single-window ScreenCaptureKit fallback for macOS 14 and later."""

    def __init__(self, window):
        import ScreenCaptureKit as kit

        self.manager = kit.SCScreenshotManager
        content = self._await(kit.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_,
                              True, True)
        selected = next((item for item in content.windows() if item.windowID() == window.handle and
                         (owner := item.owningApplication()) is not None and
                         owner.processID() == window.owner), None)
        if selected is None:
            raise OSError("The capture API cannot access this window.")
        self.filter = kit.SCContentFilter.alloc().initWithDesktopIndependentWindow_(selected)
        self.config = kit.SCStreamConfiguration.alloc().init()
        width = window.bounds[2] - window.bounds[0]
        height = window.bounds[3] - window.bounds[1]
        scale = min(FRAME_SIZE[0] / width, FRAME_SIZE[1] / height, 1)
        self.config.setWidth_(max(1, round(width * scale)))
        self.config.setHeight_(max(1, round(height * scale)))
        self.config.setShowsCursor_(False)

    @staticmethod
    def _await(method, *args):
        ready = threading.Event()
        result = []

        def finish(value, error):
            result.extend((value, error))
            ready.set()

        method(*args, finish)
        if not ready.wait(1.5):
            raise TimeoutError("Timed out waiting for a macOS window frame.")
        if result[0] is None:
            raise OSError(str(result[1] or "macOS returned no frame."))
        return result[0]

    def read(self):
        from AppKit import NSBitmapImageFileTypePNG, NSBitmapImageRep
        from objc import autorelease_pool
        from PIL import Image

        with autorelease_pool():
            image = self._await(self.manager.captureImageWithFilter_configuration_completionHandler_,
                                self.filter, self.config)
            bitmap = NSBitmapImageRep.alloc().initWithCGImage_(image)
            data = bitmap.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
            with Image.open(io.BytesIO(bytes(data))) as decoded:
                return decoded.convert("RGB")

    def close(self):
        pass


def window_frame(window, graphics):
    if graphics is None and sys.platform == "win32":
        try:
            graphics = GraphicsCapture(window)
        except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
            graphics = False
    if graphics:
        try:
            image = graphics.read()
            if image is not None:
                if not is_black(image):
                    return image, graphics
                image.close()
        except (OSError, ValueError, RuntimeError):
            graphics.close()
            graphics = False
    try:
        image = capture(window)
    except (OSError, subprocess.SubprocessError):
        image = None
    if image is None or is_black(image):
        if image is not None:
            image.close()
        image = None
        if graphics is None and sys.platform == "darwin":
            try:
                graphics = MacGraphicsCapture(window)
            except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
                graphics = False
    return image, graphics


class WindowShare:
    def __init__(self, report, frame):
        self.report, self.frame = report, frame
        self.changed = threading.Event()
        self.closed = threading.Event()
        self.active = None

    def start(self, window, interactive=False):
        if self.closed.is_set():
            self.report("The window sharing channel is closed. Pair again to resume sharing.")
            return
        self.active = (secrets.token_hex(12), window, interactive)
        self.changed.set()

    def stop(self, identity=None):
        if identity is None or (self.active is not None and self.active[0] == identity):
            self.active = None
            self.changed.set()
            self.report("Window sharing stopped")

    def close(self):
        self.closed.set()
        self.active = None
        self.changed.set()

    def send_loop(self, sock, stop):
        previous = None
        graphics = None
        showing_notice = False
        blank_since = None
        try:
            while not stop.is_set() and not self.closed.is_set():
                active = self.active
                if previous and active != previous:
                    if graphics:
                        graphics.close()
                    graphics = None
                    showing_notice = False
                    blank_since = None
                    send_json(sock, {"id": previous[0], "bytes": 0})
                previous = active
                if not active:
                    self.changed.wait(0.2)
                    self.changed.clear()
                    continue
                identity, window, interactive = active
                start = time.monotonic()
                data = None
                try:
                    if not any(entry.handle == window.handle and entry.owner == window.owner for entry in list_windows()):
                        raise OSError("The shared window was closed or minimized.")
                    image, graphics = window_frame(window, graphics)
                    if image is not None:
                        with image, io.BytesIO() as buffer:
                            image.save(buffer, format="JPEG", quality=72)
                            data = buffer.getvalue()
                        if len(data) > FRAME_LIMIT:
                            raise ValueError("The window frame exceeds the transfer size limit.")
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    if self.active == active:
                        self.active = None
                        self.report(f"Could not share the window: {error}")
                    continue
                if self.active == active and not stop.is_set():
                    if data is not None:
                        blank_since = None
                        if showing_notice:
                            self.report(f"Sharing “{window.title}”")
                        showing_notice = False
                        send_json(sock, {"id": identity, "title": window.title[:240], "bytes": len(data),
                                         "interactive": interactive})
                        sock.sendall(data)
                    else:
                        if blank_since is None:
                            blank_since = start
                        if not showing_notice and time.monotonic() - blank_since >= 0.6:
                            showing_notice = True
                            self.report(NO_PICTURE)
                            send_json(sock, {"id": identity, "bytes": 0, "notice": NO_PICTURE})
                self.changed.wait(max(0, FRAME_INTERVAL - (time.monotonic() - start)))
                self.changed.clear()
        finally:
            if graphics:
                graphics.close()

    def receive_loop(self, sock, stop):
        from PIL import Image

        while not stop.is_set() and not self.closed.is_set():
            if not sock.pending() and not select.select([sock], [], [], 0.3)[0]:
                continue
            header = recv_json(sock)
            size, identity, title = (header.get(key) for key in ("bytes", "id", "title"))
            if (type(size) is not int or not 0 <= size <= FRAME_LIMIT or
                    not isinstance(identity, str) or len(identity) != 24 or
                    (size and (not isinstance(title, str) or len(title) > 240))):
                raise ValueError("Invalid window frame message")
            if size == 0:
                notice = header.get("notice", "")
                if isinstance(notice, str) and len(notice) <= 240:
                    self.frame(identity, notice, None, False)
                continue
            try:
                with Image.open(io.BytesIO(read_exact(sock, size)), formats=["JPEG"]) as image:
                    if not (0 < image.width <= FRAME_SIZE[0] and 0 < image.height <= FRAME_SIZE[1]):
                        raise ValueError("Invalid window frame dimensions")
                    self.frame(identity, title, image.convert("RGB"), header.get("interactive") is True)
            except Image.DecompressionBombError as error:
                raise ValueError("Invalid window frame dimensions") from error
