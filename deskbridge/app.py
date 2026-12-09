"""Desktop pairing, clipboard and native file-drop UI."""

import ctypes
import ipaddress
import queue
import socket
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from tkinterdnd2 import COPY, DND_FILES, REFUSE_DROP, TkinterDnD

from .control import Control
from .edge import EdgeFlash
from .files import Files, file_error, verify_destination
from .interfaces import link_addresses
from .native import create_hooks, downloads_directory
from .picker import PathPicker
from .preferences import load_last_peer, save_last_peer
from .session import PORT, Session
from .window_input import PreviewInput, WindowInput, activate_window
from .window_share import WindowShare, list_windows

MAX_CLIPBOARD = 64 * 1024
INPUT_POLL_MS = 6


class App:
    def __init__(self, root):
        self.root = root
        self.edge = EdgeFlash(root)
        self.jobs = queue.Queue(maxsize=4096)
        self.session = None
        self.default_path = downloads_directory()
        self.receive_path = self.default_path
        self.receive_request = 0
        self.directory_checking = False
        self.offer = None
        self.checked = set()
        self.picker = None
        self.marker = None
        self.native = None
        self.control = None
        self.received_paths = []
        self.tick = 0
        self.armed_window = None
        self.preview = None
        self.preview_image = None
        self.preview_id = None
        self.preview_input = None
        self.shared_input = None
        self.ignored_preview = None
        self.last_peer = load_last_peer()

        self.address = tk.StringVar(value="0.0.0.0")
        self.port = tk.StringVar(value=str(PORT))
        self.side = tk.StringVar(value="Right")
        self.invite = tk.StringVar()
        self.window_status = tk.StringVar(value="No window shared")
        self.connection = tk.StringVar(value="Disconnected")
        self.focus = tk.StringVar(value="Local keyboard and mouse")
        self.transfer = tk.StringVar(value="No file transfers")
        self.destination_label = tk.StringVar(value=f"Save to {self.receive_path}")
        self.mode = tk.StringVar(value="host")
        self.wired = tk.BooleanVar()
        self.interface = tk.StringVar()
        self.interfaces = {}
        self.motion_gain = 0.65 if sys.platform == "darwin" else 1.0
        self.speed_label = tk.StringVar(value=f"{self.motion_gain:.0%}")

        root.title("DeskBridge")
        root.minsize(630, 580)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._layout()
        root.after(INPUT_POLL_MS, self.poll)

    def _layout(self):
        frame = ttk.Frame(self.root, padding=18)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        pair = ttk.LabelFrame(frame, text="Pairing", padding=12)
        pair.grid(row=0, column=0, sticky="ew")
        pair.columnconfigure(1, weight=1)
        choices = ttk.Frame(pair)
        choices.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        ttk.Radiobutton(choices, text="Host a connection", variable=self.mode, value="host",
                        command=self.set_mode).pack(side="left")
        ttk.Radiobutton(choices, text="Join with an invite", variable=self.mode, value="join",
                        command=self.set_mode).pack(side="left", padx=12)
        self.address_label = ttk.Label(pair, text="Listen address")
        self.address_label.grid(row=1, column=0, sticky="w")
        self.address_box = ttk.Entry(pair, textvariable=self.address)
        self.address_box.grid(row=1, column=1, sticky="ew", padx=8)
        self.port_box = ttk.Entry(pair, textvariable=self.port, width=8)
        self.port_box.grid(row=1, column=2)
        ttk.Label(pair, text="Peer display").grid(row=2, column=0, sticky="w", pady=6)
        self.side_box = ttk.Combobox(pair, textvariable=self.side, values=("Left", "Right"),
                                     width=12, state="readonly")
        self.side_box.grid(row=2, column=1, sticky="w", padx=8)
        ttk.Label(pair, text="Invite code").grid(row=3, column=0, sticky="w")
        self.invite_box = ttk.Entry(pair, textvariable=self.invite, show="•", state="readonly")
        self.invite_box.grid(row=3, column=1, sticky="ew", padx=8)
        ttk.Button(pair, text="Copy", command=self.copy_invite).grid(row=3, column=2)
        actions = ttk.Frame(pair)
        actions.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        self.connect = ttk.Button(actions, text="Connect", command=self.connect_now)
        self.connect.pack(side="left")
        ttk.Button(actions, text="Disconnect", command=self.disconnect).pack(side="left", padx=6)
        ttk.Button(actions, text="Switch control", command=self.switch).pack(side="left", padx=6)
        ttk.Label(pair, textvariable=self.connection, wraplength=520).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.address_hint = ttk.Label(pair, text="", wraplength=520)
        self.address_hint.grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))
        wire = ttk.Frame(pair)
        wire.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self.wired_button = ttk.Checkbutton(wire, text="Direct Ethernet", variable=self.wired, command=self.toggle_wired)
        self.wired_button.pack(side="left")
        self.wired_box = ttk.Combobox(wire, width=26, textvariable=self.interface, state="readonly")
        self.wired_box.bind("<<ComboboxSelected>>", self.select_wired_address)
        self.wired_refresh = ttk.Button(wire, text="Refresh adapters", command=self.refresh_interfaces)
        ttk.Label(frame, textvariable=self.focus).grid(row=1, column=0, sticky="w", pady=(10, 0))
        speed = ttk.Frame(frame)
        speed.grid(row=2, column=0, sticky="w", pady=(3, 10))
        ttk.Label(speed, text="Remote pointer speed").pack(side="left", padx=(0, 8))
        slider = ttk.Scale(speed, from_=0.25, to=1.25, length=155, command=self.change_speed)
        slider.set(self.motion_gain)
        slider.pack(side="left")
        ttk.Label(speed, textvariable=self.speed_label, width=6).pack(side="left", padx=6)

        files = ttk.LabelFrame(frame, text="Files", padding=12)
        files.grid(row=3, column=0, sticky="nsew")
        frame.rowconfigure(3, weight=1)
        files.columnconfigure(0, weight=1)
        files.rowconfigure(3, weight=1)
        file_actions = ttk.Frame(files)
        file_actions.grid(row=0, column=0, sticky="ew")
        ttk.Button(file_actions, text="Choose download folder", command=self.choose_destination).pack(side="left")
        ttk.Button(file_actions, text="Use default folder", command=self.use_default_destination).pack(side="left", padx=6)
        ttk.Button(file_actions, text="Disable receiving", command=self.stop_receiving).pack(side="left", padx=6)
        ttk.Button(file_actions, text="Send files…", command=self.pick_files).pack(side="right")
        ttk.Label(files, textvariable=self.destination_label, wraplength=550).grid(
            row=1, column=0, sticky="w", pady=5)
        drop = ttk.Label(files, text="Drop files here to send", anchor="center", relief="groove",
                         padding=16, wraplength=520)
        drop.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        drop.drop_target_register(DND_FILES)
        drop.dnd_bind("<<Drop>>", self.drop)
        ttk.Label(files, textvariable=self.transfer, wraplength=520).grid(
            row=6, column=0, sticky="w", pady=(6, 0))
        windows = ttk.Frame(files)
        windows.grid(row=7, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(windows, text="Choose a window to share", command=self.choose_window).pack(side="left")
        ttk.Button(windows, text="Stop sharing", command=self.stop_window).pack(side="left", padx=6)
        ttk.Label(windows, textvariable=self.window_status, wraplength=300).pack(side="left", padx=4)
        self._layout_offer(files)
        files.rowconfigure(3, weight=0)
        files.rowconfigure(4, weight=1)
        self.received = tk.Listbox(files, height=4, selectmode="extended")
        self.received.grid(row=4, column=0, sticky="nsew")
        self.received.drag_source_register(1, DND_FILES)
        self.received.dnd_bind("<<DragInitCmd>>", self.drag_received)
        ttk.Label(files, text="Drag received files from the list to your desktop or a folder.").grid(
            row=5, column=0, sticky="w", pady=(6, 0))
        self.set_mode(initial=True)

    def change_speed(self, value):
        self.motion_gain = float(value)
        self.speed_label.set(f"{self.motion_gain:.0%}")
        if self.control:
            self.control.set_motion_gain(self.motion_gain)

    def toggle_wired(self):
        if self.wired.get():
            if self.mode.get() == "join":
                self.address.set("")
            self.address_hint.configure(text="Choose the adapter connected by cable. Enter the host's wired IPv4 address when joining.")
            self.wired_box.pack(side="left", padx=8)
            self.wired_refresh.pack(side="left")
            self.refresh_interfaces()
        else:
            self.wired_box.pack_forget()
            self.wired_refresh.pack_forget()
            self.set_mode()

    def refresh_interfaces(self):
        self.interfaces = {f"{name} · {ip}": str(ip) for name, ip in link_addresses()}
        current = self.interface.get()
        self.wired_box.configure(values=tuple(self.interfaces))
        if current not in self.interfaces:
            self.interface.set(next(iter(self.interfaces), ""))
        self.select_wired_address()

    def select_wired_address(self, _event=None):
        if self.mode.get() == "host":
            self.address.set(self.interfaces.get(self.interface.get(), ""))

    def _layout_offer(self, parent):
        self.offer_panel = ttk.LabelFrame(parent, text="Incoming files", padding=8)
        panel = self.offer_panel
        panel.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        panel.columnconfigure(0, weight=1)
        self.offer_list = ttk.Treeview(panel, columns=("name", "size"), height=4, selectmode="browse")
        self.offer_list.heading("#0", text="Select")
        self.offer_list.heading("name", text="Filename")
        self.offer_list.heading("size", text="Size")
        self.offer_list.column("#0", width=48, minwidth=48, stretch=False, anchor="center")
        self.offer_list.column("name", width=270)
        self.offer_list.column("size", width=100, stretch=False, anchor="e")
        self.offer_list.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(panel, command=self.offer_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.offer_list.configure(yscrollcommand=scroll.set)
        self.offer_list.bind("<Button-1>", self.toggle_offer_row)
        self.offer_list.bind("<space>", lambda event: self.toggle_checked(self.offer_list.focus()))
        actions = ttk.Frame(panel)
        actions.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(actions, text="Select all", command=self.check_all).pack(side="left")
        ttk.Button(actions, text="Decline", command=lambda: self.resolve_offer(False)).pack(side="right")
        self.accept_files = ttk.Button(actions, text="Receive selected", command=lambda: self.resolve_offer(True))
        self.accept_files.pack(side="right", padx=6)
        panel.grid_remove()

    def present_offer(self, session, offer):
        if session is not self.session:
            return
        self.offer = offer
        self.checked.clear()
        self.offer_list.delete(*self.offer_list.get_children())
        if offer is None:
            self.offer_panel.grid_remove()
            return
        for index, item in enumerate(offer.items):
            self.offer_list.insert("", "end", iid=str(index), text="☐",
                                   values=(item["name"], f'{item["size"]:,} B'))
        self.update_accept_button()
        self.offer_panel.grid()

    def toggle_offer_row(self, event):
        if self.offer_list.identify_region(event.x, event.y) in {"tree", "cell"}:
            row = self.offer_list.identify_row(event.y)
            if row:
                self.offer_list.focus(row)
                self.offer_list.focus_set()
                self.offer_list.selection_set(row)
                return self.toggle_checked(row)
        return None

    def toggle_checked(self, row):
        if row and self.offer:
            index = int(row)
            self.checked.symmetric_difference_update({index})
            self.offer_list.item(row, text="☑" if index in self.checked else "☐")
            self.update_accept_button()
        return "break"

    def check_all(self):
        if self.offer:
            self.checked = set(range(len(self.offer.items)))
            for row in self.offer_list.get_children():
                self.offer_list.item(row, text="☑")
            self.update_accept_button()

    def update_accept_button(self):
        enabled = bool(self.checked and self.receive_path and not self.directory_checking)
        self.accept_files.configure(state="normal" if enabled else "disabled")

    def resolve_offer(self, accept):
        if not self.offer:
            return
        if accept and (not self.checked or self.receive_path is None or self.directory_checking):
            return
        self.offer.respond(tuple(sorted(self.checked)) if accept else (), self.receive_path)
        self.present_offer(self.session, None)

    def set_mode(self, initial=False):
        if self.session:
            self.disconnect()
        host = self.mode.get() == "host"
        self.address_label.configure(text="Listen address" if host else "Peer IP or hostname")
        self.invite_box.configure(state="readonly" if host else "normal")
        if not initial:
            self.address.set("0.0.0.0" if host else "" if self.wired.get() else self.last_peer)
            self.invite.set("")
        if self.wired.get():
            self.select_wired_address()
            self.address_hint.configure(text="Choose the adapter connected by cable. Enter the host's wired IPv4 address when joining.")
        elif host:
            try:
                addresses = sorted({entry[4][0] for entry in socket.getaddrinfo(
                    socket.gethostname(), None, socket.AF_INET) if not entry[4][0].startswith("127.")})
            except OSError:
                addresses = []
            self.address_hint.configure(text="Local addresses: " + ", ".join(addresses) if addresses else
                                        "Use the host's LAN or VPN address when joining.")
        else:
            self.address_hint.configure(text="Use the host's LAN address on the same network or its VPN address across networks.")

    def post(self, callback, *args):
        try:
            self.jobs.put_nowait((callback, args))
        except queue.Full:
            if self.session:
                self.session.close()

    def _hardware(self, kind, message):
        engine = self.control
        return bool(engine and engine.hardware(kind, message))

    def connect_now(self):
        if self.session:
            return
        try:
            port = int(self.port.get())
            if not 1 <= port <= 65535:
                raise ValueError("Enter a port from 1 to 65535.")
            address = self.address.get().strip()
            if not address:
                raise ValueError("Enter an address.")
            is_host = self.mode.get() == "host"
            source = None
            if self.wired.get():
                source = self.interfaces.get(self.interface.get())
                if source is None:
                    raise ValueError("Connect the wired adapter and select its IPv4 address.")
                address = source if is_host else str(ipaddress.IPv4Address(address))
            peer_address = None if is_host else address
            if not self.native:
                native = create_hooks(self._hardware)
                native.start()
                self.native = native
            session = None
            files = Files(lambda: self.receive_path, lambda msg: self.post(self.file_state, session, msg),
                          lambda path: self.post(self.file_received, session, path),
                          lambda offer: self.post(self.present_offer, session, offer))
            views = WindowShare(lambda msg: self.post(self.view_status, session, msg),
                                lambda identity, title, img, interactive: self.post(
                                    self.show_view, session, identity, title, img, interactive))
            session = Session(lambda msg: self.post(self.peer_message, session, msg),
                              lambda state, msg: self.post(self.peer_state, session, state, msg, peer_address),
                              files, views)
            self.session = session
            self.shared_input = WindowInput(self.native, self.window_status.set)
            self.control = Control(self.native, session.send, self.post,
                                   lambda msg: self.post(self.focus_state, session, msg),
                                   lambda side: self.flash_edge(session, side), self.motion_gain)
            if is_host:
                self.invite.set(session.host(address, port))
            else:
                session.join(address, port, self.invite.get(), source=source)
            self.side_box.configure(state="disabled")
            self.wired_button.configure(state="disabled")
            self.wired_box.configure(state="disabled")
            self.wired_refresh.configure(state="disabled")
            self.connect.configure(state="disabled")
        except (OSError, ValueError, RuntimeError) as error:
            self.disconnect()
            self.connection.set(str(error))

    def focus_state(self, session, message):
        if session is self.session:
            self.focus.set(message)

    def flash_edge(self, session, side):
        if session is self.session and self.native is not None:
            self.edge.show(self.native.bounds, side)

    def file_state(self, session, message):
        if session is self.session:
            self.transfer.set(message)

    def file_received(self, session, path):
        if session is self.session:
            self.received_paths.append(path)
            self.received.insert("end", path.name)
            self.transfer.set(f"Received: {path.name}")

    def peer_state(self, session, state, message, peer_address):
        if session is not self.session:
            return
        if state == "ready":
            self.control.start(self.side.get().lower(), session.is_host)
            self.reset_clipboard()
            if peer_address is not None:
                self.last_peer = peer_address
                save_last_peer(peer_address)
        elif state == "closed":
            self.disconnect()
        self.connection.set(message)

    def peer_message(self, session, message):
        if session is not self.session:
            return
        try:
            if message.get("type") == "clipboard":
                content = message.get("text")
                if not isinstance(content, str) or len(content) > MAX_CLIPBOARD:
                    raise ValueError("Invalid clipboard message")
                if "\0" not in content:
                    self.set_clipboard(content)
            elif message.get("type") == "view-stop":
                identity = message.get("id")
                if isinstance(identity, str) and len(identity) == 24:
                    session.views.stop(identity)
            elif message.get("type") == "view-input":
                self.shared_input.handle(session.views.active, message)
            else:
                self.control.handle(message)
        except (ValueError, tk.TclError) as error:
            self.disconnect()
            self.connection.set(str(error))

    def clipboard_text(self):
        try:
            return self.root.clipboard_get()
        except tk.TclError:
            return None

    def reset_clipboard(self):
        self.marker = self.clipboard_text()

    def set_clipboard(self, text):
        self.marker = text
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def copy_invite(self):
        if self.invite.get():
            self.set_clipboard(self.invite.get())
            self.connection.set("Invite code copied")

    def choose_destination(self):
        self.open_picker(self.receive_path or Path.home(), True, self.set_destination)

    def open_picker(self, path, directories, on_select):
        if self.picker:
            self.picker.close()
        self.picker = PathPicker(self.root, self.post, path, directories, on_select, self.clear_picker)

    def clear_picker(self):
        self.picker = None

    def use_default_destination(self):
        self.set_destination(self.default_path, create=True)

    def set_destination(self, path, create=False):
        self.receive_request += 1
        self.directory_checking = True
        self.destination_label.set("Checking download folder…")
        self.update_accept_button()
        threading.Thread(target=self.probe_destination, args=(self.receive_request, path, create),
                         daemon=True).start()

    def probe_destination(self, request, path, create):
        try:
            if create:
                path.mkdir(exist_ok=True)
            verify_destination(path)
        except OSError as error:
            self.post(self.update_destination, request, path, file_error(error))
        else:
            self.post(self.update_destination, request, path, None)

    def update_destination(self, request, path, error):
        if request != self.receive_request:
            return
        self.directory_checking = False
        if error:
            self.transfer.set(error)
        else:
            self.receive_path = path
        self.destination_label.set(f"Save to {self.receive_path}" if self.receive_path else "Receiving disabled")
        self.update_accept_button()

    def stop_receiving(self):
        self.resolve_offer(False)
        self.receive_request += 1
        self.directory_checking = False
        self.receive_path = None
        self.destination_label.set("Receiving disabled")
        self.update_accept_button()

    def pick_files(self):
        if self.session and self.session.ready.is_set():
            self.open_picker(Path.home(), False, self.send_files)
        else:
            self.transfer.set("Connect to the other computer first.")

    def send_files(self, paths):
        if not self.session or not self.session.ready.is_set():
            self.transfer.set("Connect to the other computer first.")
            return False
        queued = self.session.files.enqueue(paths)
        if queued:
            self.transfer.set("Files added to the send queue")
        return queued

    def drop(self, event):
        return COPY if self.send_files(self.root.tk.splitlist(event.data)) else REFUSE_DROP

    def drag_received(self, event):
        paths = [str(self.received_paths[index]) for index in self.received.curselection()
                 if self.received_paths[index].is_file()]
        return (COPY, DND_FILES, tuple(paths)) if paths else (REFUSE_DROP, DND_FILES, "")

    def switch(self):
        if self.control:
            self.control.switch()

    def view_status(self, session, message):
        if session is self.session:
            self.window_status.set(message)
            if session.views.closed.is_set():
                self.close_preview()

    def choose_window(self):
        if not self.session or not self.session.ready.is_set():
            self.window_status.set("Connect to the other computer first.")
            return
        try:
            windows = list_windows(request_permission=True)
        except (OSError, RuntimeError, ValueError) as error:
            self.window_status.set(str(error))
            return
        if not windows:
            self.window_status.set("No windows available to share")
            return
        session = self.session
        dialog = tk.Toplevel(self.root)
        dialog.title("Choose a window to share")
        body = ttk.Frame(dialog, padding=12)
        body.pack(fill="both", expand=True)
        entries = tk.Listbox(body, height=9, width=50, exportselection=False)
        entries.pack(fill="both", expand=True)
        for window in windows:
            entries.insert("end", window.title)
        entries.selection_set(0)
        interactive = tk.BooleanVar(value=False)
        ttk.Checkbutton(body, text="Allow the other computer to control this window", variable=interactive).pack(
            anchor="w", pady=(8, 0))

        def choose(drag):
            current = entries.curselection()
            if current and session is self.session:
                selected = windows[current[0]]
                if drag:
                    self.armed_window = selected, interactive.get()
                    side = self.control.side
                    self.window_status.set(f"Drag the title bar of “{selected.title}” to the {side} edge of the display.")
                else:
                    self.start_window(selected, interactive.get())
            dialog.destroy()

        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Share by dragging to the edge", command=lambda: choose(True)).pack(side="left")
        ttk.Button(buttons, text="Share now", command=lambda: choose(False)).pack(side="left", padx=8)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")

    def watch_window_drag(self):
        if self.armed_window is None or self.control is None or not self.session.ready.is_set():
            return
        with self.control.lock:
            if self.control.role != "local" or ("button", "left") not in self.control.physical:
                return
            point, side = self.control.local_point, self.control.side
        if point is None or abs(point[0] - self.control._edge()) > 8:
            return
        selected, interactive = self.armed_window
        for window in list_windows():
            if (window.handle == selected.handle and window.owner == selected.owner
                    and window.bounds[:2] != selected.bounds[:2]):
                self.start_window(window, interactive)
                self.flash_edge(self.session, side)
                return

    def start_window(self, window, interactive=False):
        self.armed_window = None
        if self.shared_input:
            self.shared_input.release()
        self.session.views.start(window, interactive)
        if not self.session.views.closed.is_set():
            if interactive:
                activate_window(window)
            self.window_status.set(f"Sharing “{window.title}”")

    def stop_window(self):
        self.armed_window = None
        if self.shared_input:
            self.shared_input.release()
        if self.session:
            self.session.views.stop()
        self.window_status.set("No window shared")

    def show_view(self, session, identity, title, image, interactive=False):
        if session is not self.session or identity == self.ignored_preview:
            return
        if image is None and not title:
            if identity == self.preview_id:
                self.close_preview()
            return
        from PIL import ImageTk

        if identity != self.preview_id:
            self.close_preview()
            self.preview = tk.Toplevel(self.root)
            self.preview.title(f"Remote window · {title}" if image is not None else "Remote window")
            self.preview.protocol("WM_DELETE_WINDOW", self.stop_preview)
            self.preview_label = ttk.Label(self.preview, anchor="center", takefocus=True)
            self.preview_label.pack(fill="both", expand=True)
            self.preview_id = identity
            self.preview_input = PreviewInput(self.preview_label, lambda kind, **data: self.send_view_input(
                session, identity, kind, data))
        if image is None:
            self.preview_input.show(None, False)
            self.preview_image = None
            self.preview_label.configure(image="", text=title, wraplength=390, padding=16)
            return
        suffix = " (interactive)" if interactive else ""
        self.preview.title(f"Remote window · {title}{suffix}")
        self.preview_input.show(image.size, interactive)
        self.preview_image = ImageTk.PhotoImage(image, master=self.preview)
        self.preview_label.configure(image=self.preview_image, text="", padding=0)

    def send_view_input(self, session, identity, kind, data):
        if session is not None and session is self.session and identity == self.preview_id:
            session.send({"type": "view-input", "id": identity, "event": kind, **data})

    def stop_preview(self):
        if self.session and self.preview_id:
            self.ignored_preview = self.preview_id
            self.session.send({"type": "view-stop", "id": self.preview_id})
        self.close_preview()

    def close_preview(self):
        if self.preview_input:
            self.preview_input.show(None, False)
            self.preview_input = None
        if self.preview is not None:
            self.preview.destroy()
            self.preview = None
        self.preview_image = self.preview_id = None

    def poll(self):
        for _ in range(240):
            try:
                callback, args = self.jobs.get_nowait()
            except queue.Empty:
                break
            callback(*args)
        self.tick += 1
        if self.tick % 10 == 0 and self.session is not None:
            self.watch_window_drag()
            active = self.session.views.active
            if self.shared_input.identity and (not active or active[0] != self.shared_input.identity):
                self.shared_input.release()
        if (self.session and self.session.stop.is_set() and self.jobs.empty()
                and self.session.worker is not None and not self.session.worker.is_alive()):
            self.disconnect()
            self.connection.set("Connection ended")
        if self.session and self.session.ready.is_set() and self.tick % 40 == 0:
            if not self.native.alive():
                self.disconnect()
                self.native.close()
                self.native = None
                self.connection.set("Input monitoring stopped. Check system permissions and reconnect.")
            else:
                self.native.refresh()
                text = self.clipboard_text()
                if text != self.marker:
                    self.marker = text
                    if text is not None and len(text) <= MAX_CLIPBOARD and text != self.invite.get():
                        self.session.send({"type": "clipboard", "text": text})
        self.root.after(INPUT_POLL_MS, self.poll)

    def disconnect(self):
        self.present_offer(self.session, None)
        self.stop_window()
        self.shared_input = None
        self.close_preview()
        self.ignored_preview = None
        if self.control:
            self.control.shutdown()
            self.control = None
        if self.session:
            self.session.disconnect()
            self.session = None
        self.focus.set("Local keyboard and mouse")
        self.connection.set("Disconnected")
        self.connect.configure(state="normal")
        self.side_box.configure(state="readonly")
        self.wired_button.configure(state="normal")
        self.wired_box.configure(state="readonly")
        self.wired_refresh.configure(state="normal")

    def close(self):
        session = self.session
        self.disconnect()
        if session and session.worker:
            session.worker.join(0.2)
        if self.native:
            self.native.close()
        self.root.destroy()


def main():
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except OSError:
            pass
    root = TkinterDnD.Tk()
    assets = Path(__file__).with_name("assets")
    if sys.platform == "win32":
        root.iconbitmap(default=str(assets / "deskbridge.ico"))
    else:
        root.iconphoto(True, tk.PhotoImage(file=assets / "deskbridge.png"))
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
