"""Brief, nonactivating feedback on the edge used for a handoff."""

import ctypes
import sys
import tkinter as tk
from ctypes import wintypes


class EdgeFlash:
    def __init__(self, root):
        self.root = root
        self.window = None
        self.timer = None

    def show(self, bounds, side):
        if self.window is None:
            window = tk.Toplevel(self.root, takefocus=False)
            window.withdraw()
            window.overrideredirect(True)
            window.title("DeskBridge Edge")
            window.configure(background="#2ee4be")
            window.attributes("-topmost", True)
            window.attributes("-alpha", 0.86)
            self.window = window
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        left, top, right, bottom = bounds
        thickness = 5
        x = left if side == "left" else right - thickness
        self.window.geometry(f"{thickness}x{bottom - top}{x:+d}{top:+d}")
        self.window.deiconify()
        self._ignore_mouse()
        self.timer = self.root.after(200, self.hide)

    def _ignore_mouse(self):
        if sys.platform == "win32":
            user = ctypes.windll.user32
            user.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
            user.GetAncestor.restype = wintypes.HWND
            user.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
            user.SetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_long)
            window = user.GetAncestor(self.window.winfo_id(), 2)
            if window:
                style = user.GetWindowLongW(window, -20)
                user.SetWindowLongW(window, -20, style | 0x08080020)
        elif sys.platform == "darwin":
            from AppKit import NSApplication

            for native in NSApplication.sharedApplication().windows():
                if native.title() == "DeskBridge Edge":
                    native.setIgnoresMouseEvents_(True)
                    break

    def hide(self):
        if self.window is not None:
            self.window.withdraw()
        self.timer = None
