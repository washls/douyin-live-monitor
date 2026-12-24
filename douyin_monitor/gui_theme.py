"""Shared colors, scalable controls and table styles for the desktop windows."""

from __future__ import annotations

from tkinter import ttk

from PIL import Image, ImageDraw, ImageTk

COLORS = {
    "canvas": "#f5f7fa",
    "surface": "#ffffff",
    "text": "#192b42",
    "muted": "#53667c",
    "border": "#dde4ec",
    "outline": "#bdcbdb",
    "accent": "#225ec5",
    "selected": "#e5efff",
    "success": "#067856",
    "danger": "#b63630",
    "warning": "#935408",
}


class AutoScrollbar(ttk.Scrollbar):
    """Keep scrollbars keyboard- and wheel-compatible without an empty track."""

    def mount(self, *, row: int, column: int) -> None:
        """Reserve the gutter before Tk measures the first page of content."""
        vertical = str(self.cget("orient")) == "vertical"
        if vertical:
            self.master.grid_columnconfigure(column, minsize=self.winfo_reqwidth())
        else:
            self.master.grid_rowconfigure(row, minsize=self.winfo_reqheight())
        self.grid(row=row, column=column, sticky="ns" if vertical else "ew")

    def set(self, first, last):
        if float(first) <= 0 and float(last) >= 1:
            if self.winfo_manager():
                self.grid_remove()
        elif not self.winfo_manager():
            self.grid()
        super().set(first, last)


def _tile(root, px, fill, outline, *, tab=False):
    # Scale the edges only. Tk stretches the centre as the label changes.
    size = px(32)
    width = px(76)
    image = Image.new("RGBA", (width * 3, size * 3), fill if tab else (0, 0, 0, 0))
    pen = ImageDraw.Draw(image)
    if tab:
        pen.rectangle((0, (size - px(3)) * 3, width * 3, size * 3), fill=outline)
    else:
        pen.rounded_rectangle(
            (0, 0, width * 3 - 1, size * 3 - 1), radius=px(5) * 3,
            fill=fill, outline=outline, width=3,
        )
    return ImageTk.PhotoImage(image.resize((width, size), Image.Resampling.LANCZOS), master=root)


def status_lights(root, px):
    """A redundant status cue. The adjacent text always carries the meaning."""
    size = px(9)
    images = {}
    for state, color in {
        "live": "#07996e", "starting": COLORS["accent"], "error": COLORS["danger"],
        "retrying": "#d48113", "pending": "#a1adbc", "stopped": "#a1adbc",
    }.items():
        image = Image.new("RGBA", (size * 4, size * 4))
        ImageDraw.Draw(image).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=color)
        images[state] = ImageTk.PhotoImage(image.resize((size, size), Image.Resampling.LANCZOS), master=root)
    for state in ("unknown", "confirming", "suspended", "restricted"):
        images[state] = images["retrying"]
    return images


def configure_theme(root, px, fonts, compact):
    style = ttk.Style(root)
    style.theme_use("clam")
    white = COLORS["surface"]
    ink, muted = COLORS["text"], COLORS["muted"]
    accent, line = COLORS["accent"], COLORS["border"]
    canvas, selection = COLORS["canvas"], COLORS["selected"]
    style.configure(".", background=white, foreground=ink, font=fonts["body"],
                    bordercolor=line, lightcolor=white, darkcolor=white,
                    selectbackground=accent, selectforeground=white, focuscolor=accent)
    style.configure("App.TFrame", background=canvas)
    style.configure("TSeparator", background=line)
    style.configure("Title.TLabel", font=fonts["title"])
    style.configure("Inspector.TLabel", font=(fonts["body"].actual("family"), 13 if compact else 15, "bold"))
    style.configure("Section.TLabel", font=fonts["heading"])
    style.configure("Muted.TLabel", foreground=muted)
    style.configure("Subtitle.TLabel", foreground=muted, background=canvas)
    style.configure("Accent.TLabel", foreground=accent)
    style.configure("TCheckbutton", indicatormargin=(0, 0, px(6), 0))
    for control in ("TCheckbutton", "TRadiobutton"):
        style.configure(control, indicatorsize=px(15), indicatorbackground=white)
        style.map(control, background=[("focus", selection), ("active", white)],
                  foreground=[("disabled", muted), ("active", accent)],
                  indicatorbackground=[("selected", selection)], indicatorforeground=[("selected", accent)])
    for control in ("TEntry", "TCombobox"):
        style.configure(control, padding=(px(8), px(5)), bordercolor=COLORS["outline"],
                        fieldbackground=white, arrowsize=px(14), arrowcolor=muted)
        style.map(control, bordercolor=[("focus", accent), ("active", "#829ab9")],
                  fieldbackground=[("disabled", canvas), ("readonly", white)],
                  foreground=[("disabled", muted)], background=[("readonly", white)])
    style.configure("TScrollbar", arrowsize=px(12), troughcolor=canvas, background="#cdd7e3",
                    bordercolor=canvas, darkcolor=canvas, lightcolor=canvas, arrowcolor=muted)
    style.map("TScrollbar", background=[("active", "#acbdcf")])

    # PhotoImages are owned by the Tcl interpreter, never shared between Tk roots.
    tiles = []
    for direction in ("Horizontal", "Vertical"):
        style.layout(direction + ".TSeparator", [("Frame.border", {"sticky": "nsew"})])
        style.configure(direction + ".TSeparator", background=line, borderwidth=0)

    def check_image(checked, disabled=False):
        fill = ("#a3b4ca" if disabled else accent) if checked else white
        icon = Image.new("RGBA", (66, 48))
        pen = ImageDraw.Draw(icon)
        pen.rounded_rectangle((0, 0, 47, 47), radius=9, fill=fill,
                              outline=fill if checked else "#879bb5", width=3)
        if checked:
            pen.line([(10, 24), (20, 34), (38, 14)], fill=white, width=6)
        image = ImageTk.PhotoImage(icon.resize((px(22), px(16)), Image.Resampling.LANCZOS), master=root)
        tiles.append(image)
        return image

    check = check_image(False)
    key = "Check" + str(check)
    style.element_create(key, "image", check, ("disabled", "selected", check_image(True, True)),
                         ("selected", check_image(True)))
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        (key, {"side": "left", "sticky": ""}),
        ("Checkbutton.label", {"side": "left", "sticky": "w"}),
    ]})])
    # Keep the one-pixel inset previously supplied by Tk's dotted focus element.
    inset = 1
    style.configure("TCheckbutton", padding=(inset, px(3) + inset))

    def element(name, states, tab=False):
        images = [_tile(root, px, fill, edge, tab=tab) for _, fill, edge in states]
        tiles.extend(images)
        key = name + str(images[0])
        style.element_create(key, "image", images[0],
                             *((state, image) for (state, _, _), image in zip(states[1:], images[1:])),
                             border=px(6), width=px(14), height=px(14), padding=0, sticky="nsew")
        return key

    for name, text, normal, hover, pressed, edge in (
        ("TButton", ink, white, "#f3f7ff", selection, COLORS["outline"]),
        ("Primary.TButton", white, accent, "#174eac", "#123d8d", accent),
        ("Stop.TButton", COLORS["danger"], white, "#fff5f3", "#ffe9e5", "#e3b8b4"),
        ("Filter.TRadiobutton", muted, white, canvas, selection, white),
    ):
        is_filter = name == "Filter.TRadiobutton"
        states = [("", normal, edge), ("disabled", canvas, line), ("pressed", pressed, pressed)]
        if is_filter:
            states += [("focus", selection, accent), ("selected", selection, selection)]
        else:
            states += [("focus", hover, accent)]
        states += [("active", hover, hover if is_filter else edge)]
        base = element("Control", states)
        style.layout(name, [(base, {"sticky": "nsew", "children": [
            ("Button.padding", {"sticky": "nsew", "children": [
                ("Button.label", {"sticky": "nsew"}),
            ]}),
        ]})])
        style.configure(name, foreground=text, anchor="center", width=0,
                        padding=(px(10 if compact or is_filter else 14) + inset, px(5 if compact else 7) + inset))
        # The images draw state feedback. Keep clam's rectangular fills out of their transparent corners.
        style.map(name, background=[("", white)],
                  foreground=[("disabled", "#8492a4"), ("selected", accent if is_filter else text)])
    style.layout("TNotebook", [("Notebook.client", {"sticky": "nsew"})])
    style.configure("TNotebook", tabmargins=(px(7), 0, 0, 0), borderwidth=0, background=white)
    tab = element("Page", [("", white, white), ("selected focus", "#f0f5ff", accent),
                           ("selected", white, accent),
                           ("active", canvas, canvas)], tab=True)
    style.layout("TNotebook.Tab", [(tab, {"sticky": "nsew", "children": [
        ("Notebook.padding", {"sticky": "nsew", "children": [
            ("Notebook.label", {"sticky": "nsew"}),
        ]}),
    ]})])
    style.configure("TNotebook.Tab", foreground=muted, font=fonts["body"],
                    padding=(px(19) + inset, px(8 if compact else 11) + inset))
    style.map("TNotebook.Tab", foreground=[("selected", accent), ("active", ink)],
              padding=[], expand=[])
    style.configure("Treeview.Item", padding=(px(11), 0, 0, 0))
    style.configure("Treeview", background=white, fieldbackground=white, borderwidth=0,
                    rowheight=max(px(38 if compact else 42), fonts["body"].metrics("linespace") + px(12)))
    style.configure("Treeview.Heading", font=fonts["heading"], padding=(0, px(8)),
                    background=canvas, foreground="#3b4e65", relief="flat",
                    bordercolor=canvas, darkcolor=canvas, lightcolor=canvas)
    style.map("Treeview.Heading", background=[("active", canvas)])
    style.map("Treeview", background=[("selected", selection)], foreground=[("selected", "#113f89")])
    style.layout("Treeview.Item", [("Treeitem.padding", {"sticky": "nsew", "children": [
        ("Treeitem.image", {"side": "left", "sticky": ""}),
        ("Treeitem.text", {"side": "left", "sticky": "w"}),
    ]})])
    return tiles
