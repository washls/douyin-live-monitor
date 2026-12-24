"""Prepare Tk geometry and visible controls before presenting a new frame."""

from __future__ import annotations

import logging
import tkinter as tk
from contextlib import ExitStack
from tkinter import ttk

from .windows_frame import hold_page
from .windows_integration import IS_WINDOWS


def paint_widgets(surface: tk.Misc) -> None:
    surface.update_idletasks()

    # A Canvas maps its embedded frame during the next idle pass.
    # Expose those first, then batch the remaining controls together.
    def expose(widget: tk.Misc) -> None:
        widget.event_generate(
            "<Expose>", x=0, y=0, width=widget.winfo_width(),
            height=widget.winfo_height(), count=0, when="now",
        )

    def visit(widget: tk.Misc, canvases: bool) -> None:
        if isinstance(widget, tk.Canvas) == canvases:
            expose(widget)
        for child in widget.winfo_children():
            if not isinstance(child, tk.Toplevel) and child.winfo_viewable():
                visit(child, canvases)

    for canvases in (True, False):
        visit(surface, canvases)
        surface.update_idletasks()


def show_dialog(window: tk.Toplevel) -> None:
    """Map the form at its final size before revealing it on Windows."""
    if not IS_WINDOWS:
        window.deiconify()
        return

    opacity = window.attributes("-alpha")
    window.attributes("-alpha", 0.0)
    try:
        window.deiconify()
        # On Windows the native size is ready before the first Tk Configure
        # event. Let grid place the canvas before flushing its child widgets.
        window.event_generate("<Configure>", width=window.winfo_width(), height=window.winfo_height(), when="now")
        paint_widgets(window)
    finally:
        if window.winfo_exists():
            window.attributes("-alpha", opacity)


def present_page(notebook: ttk.Notebook) -> None:
    with ExitStack() as cleanup:
        try:
            hold_page(notebook, cleanup)
        except OSError:
            logging.debug("Windows page buffer unavailable", exc_info=True)
        paint_widgets(notebook)
