"""Send preview input back to the particular window being shared."""

import ctypes
import sys
from ctypes import wintypes

from .control import number
from .native import KEYS
from .window_share import list_windows

SCALE = 10000
BUTTONS = {"left", "middle", "right"}
KEY_SYMS = {
    "return": "enter", "kp_enter": "enter", "prior": "page_up", "next": "page_down",
    "backspace": "backspace", "caps_lock": "caps", "iso_left_tab": "tab",
    "shift_l": "shift_l", "shift_r": "shift_r",
    "option_l": "alt_l", "option_r": "alt_r",
    "bracketleft": "left_bracket", "bracketright": "right_bracket", "apostrophe": "quote",
    "quotedbl": "quote", "grave": "grave", "asciitilde": "grave",
    "braceleft": "left_bracket", "braceright": "right_bracket", "underscore": "minus",
    "plus": "equal", "less": "comma", "greater": "period", "bar": "backslash",
    "colon": "semicolon", "question": "slash",
    **dict(zip(("exclam", "at", "numbersign", "dollar", "percent", "asciicircum",
                "ampersand", "asterisk", "parenleft", "parenright"), "1234567890")),
}
WIN_KEYCODES = {codes[0]: name for name, codes in KEYS.items()}


def preview_key(keysym, keycode, platform):
    name = keysym.lower()
    if name.endswith(("_l", "_r")):
        modifier, side = name.rsplit("_", 1)
        if modifier == "control":
            return f"{'system' if platform == 'darwin' else 'primary'}_{side}"
        if modifier in {"command", "meta", "super", "win"}:
            return f"{'primary' if platform == 'darwin' else 'system'}_{side}"
    if platform == "win32" and keycode in WIN_KEYCODES:
        return WIN_KEYCODES[keycode]
    name = KEY_SYMS.get(name, name)
    return name if name in KEYS else None


def window_target(window, relative=None):
    """Return the on-screen point or foreground status for this exact window."""
    if sys.platform == "win32":
        user = ctypes.windll.user32
        user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user.GetForegroundWindow.restype = wintypes.HWND
        pid = wintypes.DWORD()
        if not user.GetWindowThreadProcessId(window.handle, ctypes.byref(pid)) or pid.value != window.owner:
            return None
        if relative is None:
            return user.GetForegroundWindow() == window.handle
        user.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        rect = wintypes.RECT()
        if not user.GetWindowRect(window.handle, ctypes.byref(rect)):
            return None
        try:
            dwm = ctypes.windll.dwmapi.DwmGetWindowAttribute
            dwm.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
            frame = wintypes.RECT()
            if dwm(window.handle, 9, ctypes.byref(frame), ctypes.sizeof(frame)) == 0 and frame.right > frame.left:
                rect = frame
        except OSError:
            pass
        x, y = to_window_point((rect.left, rect.top, rect.right, rect.bottom), relative)
        user.WindowFromPoint.argtypes = (wintypes.POINT,)
        user.WindowFromPoint.restype = wintypes.HWND
        user.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
        user.GetAncestor.restype = wintypes.HWND
        hit = user.WindowFromPoint(wintypes.POINT(x, y))
        return (x, y) if hit and user.GetAncestor(hit, 2) == window.handle else None

    windows = list_windows(include_self=True)
    if relative is None:
        from AppKit import NSWorkspace

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None or app.processIdentifier() != window.owner:
            return False
        front = next((item for item in windows if item.owner == window.owner), None)
        return front is not None and front.handle == window.handle
    current = next((item for item in windows if item.handle == window.handle and item.owner == window.owner), None)
    if current is None:
        return None
    x, y = to_window_point(current.bounds, relative)
    target = next((item for item in windows if item.bounds[0] <= x < item.bounds[2]
                   and item.bounds[1] <= y < item.bounds[3]), None)
    return (x, y) if target is not None and target.handle == window.handle else None


def to_window_point(bounds, relative):
    left, top, right, bottom = bounds
    return (left + round(relative[0] * max(0, right - left - 1) / SCALE),
            top + round(relative[1] * max(0, bottom - top - 1) / SCALE))


def activate_window(window):
    if sys.platform == "win32":
        foreground = ctypes.windll.user32.SetForegroundWindow
        foreground.argtypes = (wintypes.HWND,)
        foreground(window.handle)
    elif sys.platform == "darwin":
        from AppKit import NSRunningApplication

        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(window.owner)
        if app is not None:
            app.activateWithOptions_(0)


class WindowInput:
    def __init__(self, native, warning):
        self.native = native
        self.warning = warning
        self.held = set()
        self.identity = None
        self.window = None
        self.point = None
        self.blocked = False

    def inject(self, kind, data):
        post_to_window = getattr(self.native, "inject_window", None)
        if post_to_window is not None and self.window is not None:
            post_to_window(self.window.owner, kind, data, self.point)
        else:
            self.native.inject(kind, data)

    def release(self):
        for kind, name in sorted(self.held, key=lambda entry: entry[0] == "key"):
            self.inject(kind, {"name": name, "down": False})
        self.held.clear()
        self.identity = None
        self.window = None
        self.point = None
        self.blocked = False

    def handle(self, active, message):
        if not active or not active[2] or message.get("id") != active[0]:
            return
        identity, window, _interactive = active
        if self.identity != identity:
            self.release()
            self.identity = identity
            self.window = window
        kind = message.get("event")
        if kind == "release":
            self.release()
            return
        if kind in ("key", "button"):
            name, down = message.get("name"), message.get("down")
            allowed = KEYS if kind == "key" else BUTTONS
            if not isinstance(name, str) or name not in allowed or type(down) is not bool:
                return
            item = kind, name
            if not down:
                if item in self.held:
                    if kind == "button":
                        try:
                            relative = tuple(number(message, axis, 0, SCALE) for axis in ("x", "y"))
                            if point := window_target(window, relative):
                                self.point = point
                                self.inject("position", {"x": point[0], "y": point[1]})
                        except ValueError:
                            pass
                    self.inject(kind, {"name": name, "down": False})
                    self.held.discard(item)
                return
        try:
            if kind == "key":
                target = window_target(window)
            elif kind in ("move", "button", "scroll"):
                relative = tuple(number(message, axis, 0, SCALE) for axis in ("x", "y"))
                target = window_target(window, relative)
            else:
                return
            if not target:
                if self.held:
                    self.release()
                if not self.blocked and kind != "move":
                    self.blocked = True
                    self.warning("Bring the shared window to the front before using its preview.")
                return
            self.blocked = False
            if kind != "key":
                self.point = target
                self.inject("position", {"x": target[0], "y": target[1]})
            if kind in ("key", "button"):
                self.inject(kind, {"name": name, "down": True})
                self.held.add((kind, name))
            elif kind == "scroll":
                self.inject(kind, {axis: number(message, axis, -1200, 1200) for axis in ("dx", "dy")})
        except ValueError:
            return


class PreviewInput:
    def __init__(self, widget, send):
        self.widget = widget
        self.send = send
        self.enabled = False
        self.size = None
        self.buttons = set()
        widget.bind("<FocusOut>", lambda event: self.release())
        widget.bind("<Motion>", self.move)
        widget.bind("<MouseWheel>", self.scroll)
        widget.bind("<KeyPress>", lambda event: self.key(event, True))
        widget.bind("<KeyRelease>", lambda event: self.key(event, False))
        names = ("left", "right", "middle") if sys.platform == "darwin" else ("left", "middle", "right")
        for index, name in enumerate(names, 1):
            widget.bind(f"<ButtonPress-{index}>", lambda event, name=name: self.button(event, name, True))
            widget.bind(f"<ButtonRelease-{index}>", lambda event, name=name: self.button(event, name, False))

    def show(self, size, enabled):
        if not enabled:
            self.release()
        self.size, self.enabled = size, enabled

    def relative(self, event):
        if not self.enabled or self.size is None:
            return None
        width, height = self.size
        x = event.x - (self.widget.winfo_width() - width) // 2
        y = event.y - (self.widget.winfo_height() - height) // 2
        if not self.buttons and not (0 <= x < width and 0 <= y < height):
            return None
        return {"x": round(max(0, min(width - 1, x)) * SCALE / max(1, width - 1)),
                "y": round(max(0, min(height - 1, y)) * SCALE / max(1, height - 1))}

    def move(self, event):
        if self.widget.focus_get() == self.widget and (point := self.relative(event)) is not None:
            self.send("move", **point)

    def button(self, event, name, down):
        if (point := self.relative(event)) is None:
            return
        if down:
            self.widget.focus_set()
            self.buttons.add(name)
        else:
            self.buttons.discard(name)
        self.send("button", name=name, down=down, **point)
        return "break"

    def scroll(self, event):
        if (point := self.relative(event)) is not None:
            self.widget.focus_set()
            delta = event.delta
            if sys.platform == "darwin" and abs(delta) < 120:
                delta *= 120
            dy = max(-1200, min(1200, delta))
            self.send("scroll", dx=0, dy=dy, **point)
            return "break"

    def key(self, event, down):
        if self.enabled and (name := preview_key(event.keysym, event.keycode, sys.platform)):
            self.send("key", name=name, down=down)
            return "break"

    def release(self):
        if self.enabled:
            self.send("release")
        self.buttons.clear()
