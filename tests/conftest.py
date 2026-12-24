"""One Tcl interpreter per test session, with isolated windows for each test."""

import tkinter as tk

import pytest


@pytest.fixture(scope="session")
def tk_runtime():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        if "no display name" in str(exc) or "couldn't connect to display" in str(exc):
            pytest.skip(f"Tk display unavailable: {exc}")
        raise
    root.withdraw()
    try:
        yield root
    finally:
        root.destroy()


@pytest.fixture
def tk_window(tk_runtime):
    window = tk.Toplevel(tk_runtime)
    window.withdraw()
    scaling = float(window.tk.call("tk", "scaling"))
    existing = set(window.tk.call("after", "info"))
    try:
        yield window
    finally:
        for task in set(window.tk.call("after", "info")) - existing:
            window.after_cancel(task)
        if window.winfo_exists():
            window.destroy()
        tk_runtime.tk.call("tk", "scaling", scaling)
