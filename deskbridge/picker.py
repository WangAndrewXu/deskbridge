"""A modeless path picker that leaves the DeskBridge input loop active."""

import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk


class PathPicker:
    def __init__(self, root, post, initial, directories, on_select, on_close):
        self.post = post
        self.directories = directories
        self.on_select = on_select
        self.on_close = on_close
        self.path = initial
        self.entries = []
        self.generation = 0
        self.closed = False

        self.window = tk.Toplevel(root)
        self.window.title("Choose download folder" if directories else "Choose files to send")
        self.window.geometry("620x395")
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda event: self.close())

        body = ttk.Frame(self.window, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        self.path_text = tk.StringVar(value=str(initial))
        path_entry = ttk.Entry(body, textvariable=self.path_text)
        path_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        path_entry.bind("<Return>", lambda event: self.navigate())
        ttk.Button(body, text="Open path", command=self.navigate).grid(row=0, column=1)
        ttk.Button(body, text="Up one folder", command=lambda: self.load(self.path.parent)).grid(row=0, column=2)

        self.list = tk.Listbox(body, selectmode="browse" if directories else "extended",
                               exportselection=False)
        self.list.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=8)
        scroll = ttk.Scrollbar(body, command=self.list.yview)
        scroll.grid(row=1, column=2, sticky="ns", pady=8)
        self.list.configure(yscrollcommand=scroll.set)
        self.list.bind("<Double-Button-1>", self.open_selection)
        self.list.bind("<Return>", self.open_selection)
        self.status = tk.StringVar()
        ttk.Label(body, textvariable=self.status, wraplength=540).grid(
            row=2, column=0, columnspan=3, sticky="w")
        actions = ttk.Frame(body)
        actions.grid(row=3, column=0, columnspan=3, sticky="e", pady=(6, 0))
        ttk.Button(actions, text="Cancel", command=self.close).pack(side="left", padx=8)
        ttk.Button(actions, text="Receive to this folder" if directories else "Send selected files",
                   command=self.confirm).pack(side="left")
        self.load(initial)

    def navigate(self):
        path = self.entered_path()
        if path is not None:
            self.load(path)

    def entered_path(self):
        try:
            path = Path(self.path_text.get()).expanduser()
        except (ValueError, RuntimeError) as error:
            self.status.set(str(error))
            return None
        return path if path.is_absolute() else self.path / path

    def load(self, path):
        self.generation += 1
        self.status.set("Reading folder…")
        self.list.delete(0, "end")
        self.entries = []
        threading.Thread(target=self._scan, args=(self.generation, path), daemon=True).start()

    def _scan(self, generation, path):
        try:
            entries = [(entry.is_dir(), entry) for entry in path.iterdir() if not entry.name.startswith(".")]
            entries = sorted((entry for entry in entries if entry[0] or not self.directories),
                             key=lambda entry: (not entry[0], entry[1].name.casefold()))
            self.post(self._show, generation, path, entries, "")
        except (OSError, ValueError, RuntimeError) as error:
            self.post(self._show, generation, path, [], str(error))

    def _show(self, generation, path, entries, error):
        if self.closed or generation != self.generation:
            return
        self.status.set(error or "")
        if error:
            return
        self.path = path
        self.path_text.set(str(path))
        self.entries = entries
        for directory, entry in entries:
            self.list.insert("end", f"{entry.name}/" if directory else entry.name)

    def open_selection(self, _event):
        if self.list.curselection():
            directory, path = self.entries[self.list.curselection()[0]]
            if directory:
                self.load(path)
            elif not self.directories:
                self.on_select((path,))
                self.close()

    def confirm(self):
        selected = [self.entries[index] for index in self.list.curselection()]
        if self.directories:
            typed = self.entered_path()
            if typed is None:
                return
            if typed == self.path and selected:
                typed = selected[0][1]
            self.on_select(typed)
        else:
            files = tuple(path for directory, path in selected if not directory)
            if not files:
                self.status.set("Select at least one file.")
                return
            self.on_select(files)
        self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.window.destroy()
            self.on_close()
