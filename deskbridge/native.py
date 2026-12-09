"""Platform hooks and synthetic input for a shared ANSI keyboard layout."""

import ctypes
import logging
import sys
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path

MARK = 0x44425247
LOGGER = logging.getLogger(__name__)

# Mac hardware key codes are positional. Windows virtual keys use ANSI labels.
KEYS = {
    **{letter: (ord(letter.upper()), code) for letter, code in zip(
        "abcdefghijklmnopqrstuvwxyz", (0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46,
                                      45, 31, 35, 12, 15, 1, 17, 32, 9, 13, 7, 16, 6))},
    **{digit: (ord(digit), code) for digit, code in zip("0123456789", (29, 18, 19, 20, 21, 23, 22, 26, 28, 25))},
    **{f"f{index}": (111 + index, code) for index, code in enumerate(
        (122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111), 1)},
    "space": (32, 49), "escape": (27, 53), "enter": (13, 36), "tab": (9, 48),
    "backspace": (8, 51), "delete": (46, 117), "home": (36, 115), "end": (35, 119),
    "page_up": (33, 116), "page_down": (34, 121), "left": (37, 123), "right": (39, 124),
    "down": (40, 125), "up": (38, 126), "shift_l": (160, 56), "shift_r": (161, 60),
    "alt_l": (164, 58), "alt_r": (165, 61), "primary_l": (162, 55), "primary_r": (163, 54),
    "system_l": (91, 59), "system_r": (92, 62), "caps": (20, 57),
    "minus": (189, 27), "equal": (187, 24), "left_bracket": (219, 33),
    "right_bracket": (221, 30), "backslash": (220, 42), "semicolon": (186, 41),
    "quote": (222, 39), "comma": (188, 43), "period": (190, 47),
    "slash": (191, 44), "grave": (192, 50),
}


class Hooks:
    def __init__(self, event):
        self.event = event
        self.listeners = []

    def start(self):
        for listener in self.listeners:
            listener.start()

    def close(self):
        for listener in self.listeners:
            listener.stop()

    def alive(self):
        return all(listener.is_alive() for listener in self.listeners)


class Windows(Hooks):
    def __init__(self, event):
        super().__init__(event)
        from pynput import keyboard, mouse

        self.user = ctypes.windll.user32
        self.metrics = self.user.GetSystemMetrics
        self.keys = {name: values[0] for name, values in KEYS.items()}
        self.names = {code: name for name, code in self.keys.items()}
        self.refresh()
        self.listeners = [mouse.Listener(win32_event_filter=self._mouse),
                          keyboard.Listener(win32_event_filter=self._keyboard)]

        class MouseInput(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("data", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

        class KeyInput(ctypes.Structure):
            _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

        class Contents(ctypes.Union):
            _fields_ = [("mouse", MouseInput), ("key", KeyInput)]

        class Input(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("contents", Contents)]

        self.MouseInput, self.KeyInput, self.Contents, self.Input = MouseInput, KeyInput, Contents, Input
        self.user.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int)

    def refresh(self):
        self.bounds = (0, 0, self.metrics(0), self.metrics(1))

    def _keyboard(self, message, data):
        if data.flags & 0x10 or data.dwExtraInfo == MARK:
            return False
        name = self.names.get(data.vkCode, "unsupported")
        if self.event("key", {"name": name, "down": message in (0x100, 0x104)}):
            self.listeners[1].suppress_event()
        return False

    def _mouse(self, message, data):
        if data.flags & 1 or data.dwExtraInfo == MARK:
            return False
        if message == 0x200:
            position = wintypes.POINT()
            self.user.GetCursorPos(ctypes.byref(position))
            kind = "move"
            payload = {"x": data.pt.x, "y": data.pt.y,
                       "dx": data.pt.x - position.x, "dy": data.pt.y - position.y}
        elif message in (0x20A, 0x20E):
            delta = ctypes.c_short(data.mouseData >> 16).value
            kind = "scroll"
            payload = {"dx": delta if message == 0x20E else 0, "dy": delta if message == 0x20A else 0}
        else:
            names = {0x201: "left", 0x202: "left", 0x204: "right", 0x205: "right",
                     0x207: "middle", 0x208: "middle", 0x20B: "extra", 0x20C: "extra"}
            if message not in names:
                return False
            kind = "button"
            name = names[message]
            if name == "extra":
                name = "back" if data.mouseData >> 16 == 1 else "forward"
            payload = {"name": name, "down": message in (0x201, 0x204, 0x207, 0x20B)}
        if self.event(kind, payload):
            self.listeners[0].suppress_event()
        return False

    def _send(self, *, key=None, mouse_data=None):
        contents = self.Contents(key=key) if key is not None else self.Contents(mouse=mouse_data)
        value = self.Input(1 if key is not None else 0, contents)
        self.user.SendInput(1, ctypes.byref(value), ctypes.sizeof(value))

    def _pointer(self, flags, data=0, x=0, y=0):
        self._send(mouse_data=self.MouseInput(x, y, data & 0xFFFFFFFF, flags, 0, MARK))

    def inject(self, kind, data):
        if kind == "position":
            x = round((data["x"] - self.metrics(76)) * 65535 / max(1, self.metrics(78) - 1))
            y = round((data["y"] - self.metrics(77)) * 65535 / max(1, self.metrics(79) - 1))
            self._pointer(0xC001, x=x, y=y)
        elif kind == "key" and data["name"] in self.keys:
            key = self.keys[data["name"]]
            extended = key in {33, 34, 35, 36, 37, 38, 39, 40, 46, 91, 92, 163, 165}
            self._send(key=self.KeyInput(key, 0, int(extended) | (0 if data["down"] else 2), 0, MARK))
        elif kind == "button":
            buttons = {"left": (2, 4, 0), "right": (8, 16, 0), "middle": (32, 64, 0),
                       "back": (128, 256, 1), "forward": (128, 256, 2)}
            if data["name"] in buttons:
                down, up, value = buttons[data["name"]]
                self._pointer(down if data["down"] else up, value)
        elif kind == "scroll":
            if data["dy"]:
                self._pointer(0x0800, data["dy"])
            if data["dx"]:
                self._pointer(0x1000, data["dx"])


class Mac:
    def __init__(self, event):
        import ApplicationServices
        import CoreFoundation
        import Quartz

        self.event = event
        if not ApplicationServices.AXIsProcessTrustedWithOptions(
                {ApplicationServices.kAXTrustedCheckOptionPrompt: True}):
            raise PermissionError("Grant Accessibility permission in macOS System Settings and restart DeskBridge.")
        self.q = Quartz
        self.cf = CoreFoundation
        q = self.q
        if hasattr(q, "CGPreflightListenEventAccess") and not q.CGPreflightListenEventAccess():
            q.CGRequestListenEventAccess()
            raise PermissionError("Grant Input Monitoring permission in macOS System Settings and restart DeskBridge.")
        self.keys = {name: values[1] for name, values in KEYS.items()}
        self.names = {code: name for name, code in self.keys.items()}
        self.modifiers = {"shift": q.kCGEventFlagMaskShift, "primary": q.kCGEventFlagMaskCommand,
                          "system": q.kCGEventFlagMaskControl, "alt": q.kCGEventFlagMaskAlternate,
                          "caps": q.kCGEventFlagMaskAlphaShift}
        self.physical_mods = set()
        self.remote_mods = set()
        self.buttons = {}
        self.last_button = {}
        self.mouse_point = None
        self.parked_point = None
        self.cursor_hidden = False
        self.source = q.CGEventSourceCreate(q.kCGEventSourceStatePrivate)
        if self.source is not None:
            q.CGEventSourceSetLocalEventsSuppressionInterval(self.source, 0)
        self.refresh()
        self.key_events = (q.kCGEventKeyDown, q.kCGEventKeyUp, q.kCGEventFlagsChanged)
        self.mouse_events = (
            q.kCGEventMouseMoved, q.kCGEventLeftMouseDragged, q.kCGEventRightMouseDragged,
            q.kCGEventOtherMouseDragged, q.kCGEventScrollWheel,
            q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp, q.kCGEventRightMouseDown,
            q.kCGEventRightMouseUp, q.kCGEventOtherMouseDown, q.kCGEventOtherMouseUp,
        )
        self.tap = None
        self.ready = threading.Event()
        self.stopped = threading.Event()
        self.start_error = None
        self.listener = threading.Thread(target=self._listen, name="macOS input", daemon=True)

    def start(self):
        self.listener.start()
        if not self.ready.wait(3):
            self.close()
            raise RuntimeError("Timed out starting macOS input monitoring.")
        if self.start_error:
            raise self.start_error

    def close(self):
        self.stopped.set()
        if self.listener.is_alive():
            self.listener.join(timeout=0.5)
        self.unpark_pointer()

    def alive(self):
        tap = self.tap
        return (tap is not None and self.listener.is_alive() and not self.stopped.is_set()
                and self.q.CGEventTapIsEnabled(tap))

    def _listen(self):
        q, cf = self.q, self.cf
        tap = source = loop = None
        try:
            # Read physical key codes directly. The listener never queries the input
            # source or keyboard layout through HIToolbox on a background thread.
            mask = sum(1 << kind for kind in (*self.key_events, *self.mouse_events))
            tap = q.CGEventTapCreate(q.kCGSessionEventTap, q.kCGHeadInsertEventTap,
                                     q.kCGEventTapOptionDefault, mask, self._dispatch, None)
            if tap is None:
                raise PermissionError("Could not start macOS input monitoring. Check Accessibility and Input Monitoring permissions.")
            source = cf.CFMachPortCreateRunLoopSource(None, tap, 0)
            if source is None:
                raise RuntimeError("Could not create the macOS input event source.")
            loop = cf.CFRunLoopGetCurrent()
            cf.CFRunLoopAddSource(loop, source, cf.kCFRunLoopDefaultMode)
            self.tap = tap
            self.ready.set()
            while not self.stopped.is_set():
                result = cf.CFRunLoopRunInMode(cf.kCFRunLoopDefaultMode, 0.2, False)
                if result in (cf.kCFRunLoopRunFinished, cf.kCFRunLoopRunStopped):
                    break
        except Exception as error:
            if not self.ready.is_set():
                self.start_error = RuntimeError(f"Could not start macOS input monitoring: {error}")
            LOGGER.exception("macOS input listener failed")
        finally:
            self.tap = None
            if loop is not None:
                cf.CFRunLoopRemoveSource(loop, source, cf.kCFRunLoopDefaultMode)
            if tap is not None:
                cf.CFMachPortInvalidate(tap)
            self.ready.set()

    def _dispatch(self, _proxy, kind, event, _user_info):
        try:
            if kind == self.q.kCGEventTapDisabledByTimeout and self.tap is not None:
                self.q.CGEventTapEnable(self.tap, True)
                return event
            if event is None or self.stopped.is_set() or self._own(event):
                return event
            if kind in self.key_events:
                return self._keyboard(kind, event)
            if kind in self.mouse_events:
                return self._mouse(kind, event)
        except Exception:
            LOGGER.exception("macOS input callback failed")
            self.stopped.set()
        return event

    def refresh(self):
        area = self.q.CGDisplayBounds(self.q.CGMainDisplayID())
        self.bounds = (int(area.origin.x), int(area.origin.y),
                       int(area.origin.x + area.size.width), int(area.origin.y + area.size.height))

    def _own(self, event):
        return self.q.CGEventGetIntegerValueField(event, self.q.kCGEventSourceUserData) == MARK

    def _keyboard(self, kind, event):
        q = self.q
        name = self.names.get(q.CGEventGetIntegerValueField(event, q.kCGKeyboardEventKeycode), "unsupported")
        down = kind == q.kCGEventKeyDown
        if kind == q.kCGEventFlagsChanged:
            family = name.split("_", 1)[0]
            if family not in self.modifiers:
                return event
            flags = q.CGEventGetFlags(event)
            down = bool(flags & self.modifiers[family]) and name not in self.physical_mods
            if name == "caps":
                capture = self.event("key", {"name": name, "down": True})
                self.event("key", {"name": name, "down": False})
                return None if capture else event
            if down:
                self.physical_mods.add(name)
            else:
                self.physical_mods.discard(name)
        return None if self.event("key", {"name": name, "down": down}) else event

    def _mouse(self, kind, event):
        q = self.q
        moved = None
        if kind in (q.kCGEventMouseMoved, q.kCGEventLeftMouseDragged,
                    q.kCGEventRightMouseDragged, q.kCGEventOtherMouseDragged):
            point = q.CGEventGetLocation(event)
            previous = self.mouse_point
            moved = (point.x, point.y)
            dx = q.CGEventGetIntegerValueField(event, q.kCGMouseEventDeltaX)
            dy = q.CGEventGetIntegerValueField(event, q.kCGMouseEventDeltaY)
            if dx == dy == 0 and previous is not None:
                dx, dy = round(point.x - previous[0]), round(point.y - previous[1])
            name = "move"
            payload = {"x": int(point.x), "y": int(point.y),
                       "dx": dx, "dy": dy}
        elif kind == q.kCGEventScrollWheel:
            name = "scroll"
            payload = {axis: max(-1200, min(1200, q.CGEventGetIntegerValueField(event, field) * 120))
                       for axis, field in (("dy", q.kCGScrollWheelEventDeltaAxis1),
                                           ("dx", q.kCGScrollWheelEventDeltaAxis2))}
        else:
            downs = (q.kCGEventLeftMouseDown, q.kCGEventRightMouseDown, q.kCGEventOtherMouseDown)
            ups = (q.kCGEventLeftMouseUp, q.kCGEventRightMouseUp, q.kCGEventOtherMouseUp)
            if kind not in (*downs, *ups):
                return event
            button = q.CGEventGetIntegerValueField(event, q.kCGMouseEventButtonNumber)
            name = "button"
            names = {0: "left", 1: "right", 2: "middle", 3: "back", 4: "forward"}
            payload = {"name": names.get(button, "unsupported"), "down": kind in downs}
        if self.event(name, payload):
            # A suppressed motion event can leave macOS reporting a stationary
            # cursor and no useful deltas. Keep the event active, parked on this Mac.
            parked = getattr(self, "parked_point", None)
            if kind == q.kCGEventMouseMoved and parked is not None:
                q.CGEventSetLocation(event, parked)
                return event
            return None
        self.parked_point = None
        if moved is not None:
            self.mouse_point = moved
        return event

    def park_pointer(self, x, y):
        self.parked_point = self.mouse_point = (x, y)
        if not self.cursor_hidden:
            self.cursor_hidden = self.q.CGDisplayHideCursor(self.q.CGMainDisplayID()) == 0
        self.q.CGWarpMouseCursorPosition((x, y))

    def unpark_pointer(self):
        self.parked_point = None
        if self.cursor_hidden:
            self.cursor_hidden = self.q.CGDisplayShowCursor(self.q.CGMainDisplayID()) != 0

    def inject_window(self, owner, kind, data, point):
        self.inject(kind, data, owner=owner, location=point)

    def inject(self, kind, data, *, owner=None, location=None):
        q = self.q
        event = None
        if kind == "key" and data["name"] in self.keys:
            name = data["name"]
            family = name.split("_", 1)[0]
            event = q.CGEventCreateKeyboardEvent(self.source, self.keys[name], data["down"])
            if family in self.modifiers:
                if family == "caps":
                    if not data["down"]:
                        return
                    self.remote_mods.symmetric_difference_update({name})
                elif data["down"]:
                    self.remote_mods.add(name)
                else:
                    self.remote_mods.discard(name)
                q.CGEventSetType(event, q.kCGEventFlagsChanged)
        elif kind in ("position", "button"):
            button_types = {
                "left": (0, q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp, q.kCGEventLeftMouseDragged),
                "right": (1, q.kCGEventRightMouseDown, q.kCGEventRightMouseUp, q.kCGEventRightMouseDragged),
                "middle": (2, q.kCGEventOtherMouseDown, q.kCGEventOtherMouseUp, q.kCGEventOtherMouseDragged),
                "back": (3, q.kCGEventOtherMouseDown, q.kCGEventOtherMouseUp, q.kCGEventOtherMouseDragged),
                "forward": (4, q.kCGEventOtherMouseDown, q.kCGEventOtherMouseUp, q.kCGEventOtherMouseDragged),
            }
            if kind == "position":
                if owner is None:
                    self.mouse_point = (data["x"], data["y"])
                    if self.parked_point is not None or self.cursor_hidden:
                        self.unpark_pointer()
                button, _, _, movement = button_types[next(iter(self.buttons))] if self.buttons else (
                    0, 0, 0, q.kCGEventMouseMoved)
                event = q.CGEventCreateMouseEvent(self.source, movement, (data["x"], data["y"]), button)
            elif data["name"] in button_types:
                name = data["name"]
                button, down, up, _ = button_types[name]
                point = location if location is not None else q.CGEventGetLocation(q.CGEventCreate(None))
                event = q.CGEventCreateMouseEvent(self.source, down if data["down"] else up, point, button)
                now = time.monotonic()
                last, last_x, last_y, count = self.last_button.get(name, (0, 0, 0, 0))
                if data["down"]:
                    x, y = point if isinstance(point, tuple) else (point.x, point.y)
                    count = count + 1 if now - last < 0.4 and abs(last_x - x) < 4 and abs(last_y - y) < 4 else 1
                    self.last_button[name] = (now, x, y, count)
                    self.buttons[name] = count
                else:
                    count = self.buttons.pop(name, 1)
                q.CGEventSetIntegerValueField(event, q.kCGMouseEventClickState, count)
        elif kind == "scroll":
            event = q.CGEventCreateScrollWheelEvent(
                self.source, q.kCGScrollEventUnitPixel, 2, round(data["dy"] / 3), round(data["dx"] / 3))
        if event is not None:
            flags = self.modifiers
            active = {flags[name.split("_", 1)[0]] for name in self.remote_mods}
            q.CGEventSetFlags(event, sum(active))
            q.CGEventSetIntegerValueField(event, q.kCGEventSourceUserData, MARK)
            if owner is None:
                q.CGEventPost(q.kCGHIDEventTap, event)
            else:
                if location is not None and kind == "scroll":
                    q.CGEventSetLocation(event, location)
                q.CGEventPostToPid(owner, event)


def create_hooks(event):
    if sys.platform == "win32":
        return Windows(event)
    if sys.platform == "darwin":
        return Mac(event)
    raise RuntimeError("DeskBridge supports Windows and macOS.")


def downloads_directory():
    if sys.platform != "win32":
        return Path.home() / "Downloads"
    # Request the user's current Downloads folder even if it was redirected.
    folder_id = (ctypes.c_ubyte * 16).from_buffer_copy(
        uuid.UUID("374de290-123f-4565-9164-39c4925e467b").bytes_le)
    result = ctypes.c_void_p()
    ole = ctypes.windll.ole32
    initialized = ole.CoInitializeEx(None, 2) in (0, 1)
    try:
        # KF_FLAG_DONT_VERIFY allows reading the configured path without touching it.
        status = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), 0x4000, None, ctypes.byref(result))
        if status == 0 and result:
            return Path(ctypes.wstring_at(result))
    finally:
        if result:
            ole.CoTaskMemFree(result)
        if initialized:
            ole.CoUninitialize()
    return Path.home() / "Downloads"
