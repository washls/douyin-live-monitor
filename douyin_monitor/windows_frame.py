"""Keep the last visible client frame in place during a Windows Tk page change."""

from __future__ import annotations

import ctypes
from contextlib import ExitStack
from ctypes import wintypes as w
from tkinter import TclError, ttk

from .windows_integration import IS_WINDOWS

if IS_WINDOWS:
    # Private DLL instances keep these pointer-sized signatures local.
    _user = ctypes.WinDLL("user32")
    _gdi = ctypes.WinDLL("gdi32")
    _user.GetAncestor.restype = _user.GetForegroundWindow.restype = w.HWND
    _user.CreateWindowExW.restype = w.HWND
    _user.GetDC.restype = _gdi.CreateCompatibleDC.restype = w.HDC
    _gdi.CreateCompatibleBitmap.restype = w.HBITMAP
    _gdi.SelectObject.restype = w.HGDIOBJ


def window_frame_size(window) -> tuple[int, int]:
    """Return the native border and title bar omitted by Tk's geometry size."""
    if not IS_WINDOWS:
        return 0, 0
    try:
        owner = w.HWND(_user.GetAncestor(w.HWND(window.winfo_id()), 2))
        outer, client = w.RECT(), w.RECT()
        if (owner and _user.GetWindowRect(owner, ctypes.byref(outer))
                and _user.GetClientRect(owner, ctypes.byref(client))):
            return (max(0, outer.right - outer.left - client.right),
                    max(0, outer.bottom - outer.top - client.bottom))
    except (TclError, AttributeError, OSError, TypeError, ValueError, ctypes.ArgumentError):
        pass
    return 0, 0


def hold_page(notebook: ttk.Notebook, cleanup: ExitStack) -> None:
    """Show only our notebook's previous pixels, without taking input or focus.

    Tk child windows can paint at different times even within one idle pass.
    Keep a non-activating, owned layer until those paints have all finished.
    All resources live for just this synchronous switch. If a Win32 operation
    fails the controls still paint normally.
    """
    if not IS_WINDOWS:
        return
    window = notebook.winfo_toplevel()
    owner = w.HWND(_user.GetAncestor(w.HWND(window.winfo_id()), 2))  # GA_ROOT
    if not owner or _user.GetForegroundWindow() != owner.value:
        return

    # Print only the owning window's client area, never the desktop.
    with ExitStack() as buffers:
        dc = w.HDC(_user.GetDC(owner))
        if not dc:
            return
        buffers.callback(_user.ReleaseDC, owner, dc)
        frame = w.HDC(_gdi.CreateCompatibleDC(dc))
        if not frame:
            return
        buffers.callback(_gdi.DeleteDC, frame)
        bitmap = w.HBITMAP(_gdi.CreateCompatibleBitmap(dc, window.winfo_width(), window.winfo_height()))
        if not bitmap:
            return
        buffers.callback(_gdi.DeleteObject, bitmap)
        original = w.HGDIOBJ(_gdi.SelectObject(frame, bitmap))
        if not original:
            return
        buffers.callback(_gdi.SelectObject, frame, original)
        if not _user.PrintWindow(owner, frame, 3):  # PW_CLIENTONLY | PW_RENDERFULLCONTENT
            return

        # WS_EX_LAYERED | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT
        styles = 0x80000 | 0x08000000 | 0x80 | 0x20
        layer = w.HWND(_user.CreateWindowExW(
            styles, "STATIC", None, 0x80000000, 0, 0, 0, 0, owner, None, None, None,
        ))
        if not layer:
            return
        cleanup.callback(_user.DestroyWindow, layer)
        x, y = notebook.winfo_rootx(), notebook.winfo_rooty()
        dest = w.POINT(x, y)
        size = w.SIZE(notebook.winfo_width(), notebook.winfo_height())
        source = w.POINT(x - window.winfo_rootx(), y - window.winfo_rooty())
        if _user.UpdateLayeredWindow(
            layer, None, ctypes.byref(dest), ctypes.byref(size), frame, ctypes.byref(source),
            0, None, 4,  # ULW_OPAQUE
        ):
            _user.ShowWindow(layer, 4)  # SW_SHOWNOACTIVATE
