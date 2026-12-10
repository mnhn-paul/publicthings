#!/usr/bin/env python3
"""
data.public.lu Manager – unified tool
=====================================

One Tkinter application for working with datasets on data.public.lu
(the Luxembourg open-data portal, a uData instance). All API access goes
through ``datapublic_client.py``, which also fetches the platform's own
vocabularies (licenses, frequencies, resource types, allowed extensions,
tag / zone / format suggestions) so that everything you enter is validated
against what the API actually accepts.

Tabs
----
1. Keyword editor – list the datasets of an organisation (or add single
   datasets by ID / slug / URL), tick the ones to change, and ADD / REMOVE
   tags (keywords). Tag input is autocompleted from GET /tags/suggest/.
   The right panel shows tags as bubbles:
     grey   = existing tag        (click: stage its REMOVAL)
     red    = will be REMOVED     (click: undo)
     green  = will be ADDED       (click: undo)
     blue   = keyword you typed   (click ×: drop it)
   Nothing is sent until "Upload staged changes"; on upload each dataset is
   re-fetched and the merged tag list is written back with PUT.
   CSV import supported (ID|keyword – prefix a keyword with "-" to remove).

2. Dataset metadata – edit title, acronym, description, license, update
   frequency, spatial coverage (zones autocompleted from
   GET /spatial/zones/suggest/), temporal coverage, contact point and
   visibility of the ticked datasets. License / frequency dropdowns are
   filled from GET /datasets/licenses/ and /datasets/frequencies/; changes
   are validated client-side before PUT /datasets/{id}/.

3. File uploader – add files or links to existing datasets. Resource types
   come from GET /datasets/resource_types/, file extensions are checked
   against GET /datasets/extensions/, formats against
   GET /datasets/suggest/formats/. For links (add_link) the resource type
   is selectable (default "other") and the format is locked to "URL"
   (data.public.lu stores remote resources as filetype "remote",
   format "url"). Uploads are chunked (10 MB parts) via
   POST /datasets/{id}/upload/. Queue can be filled from the form or
   imported from a CSV / Excel table (columns: dataset_id, operation_type
   [file_upload | add_link], file_path, url, type, format, title,
   description); file names are resolved against the "Data folder".
   An output_report_<timestamp>.csv is written after each run.

4. New dataset – create datasets (form or Excel/CSV import with columns
   dataset_title, dataset_description, license, tags, …). License and
   frequency are chosen from the API vocabularies and validated before
   POST /datasets/.

Extras: dark / light theme, adjustable text size (A− / A+, Ctrl +/−/0),
"Remove from list" (local only!). Theme, text size, organisation ID and
data folder are remembered in ~/.datapublic_keyword_manager.json – the API
key is never stored.

Requirements: Python 3.8+, `pip install requests` (tkinter ships with
Python; on Debian/Ubuntu: `sudo apt install python3-tk`). Excel import
additionally needs `pip install pandas openpyxl`.
"""

import csv
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
import webbrowser
from collections import Counter
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
import tkinter as tk

sys.path.insert(0, str(Path(__file__).resolve().parent))

from datapublic_client import (  # noqa: E402
    ApiError,
    DataPublicClient,
    LINK_DEFAULT_TYPE,
    LINK_FORMAT,
    SUPPORTED_FORMATS,
    CHUNK_SIZE,
    clean,
    count_resources,
    extract_dataset_ref,
    human_size,
    merge_tags,
    normalise_resource_type,
    normalise_tags,
    parse_keywords,
    read_input_table,
    resolve_table_path,
)

DEFAULT_ORG_ID = "57b5a8f16cd58279b1e2a86b"  # same organisation as the dashboard
CONFIG_PATH = Path.home() / ".datapublic_keyword_manager.json"
CHECK_ON, CHECK_OFF = "☑", "☐"
MINUS = "−"

# Granularity values commonly used on data.public.lu (free text field on the
# API; when a zone is picked its level is used automatically).
COMMON_GRANULARITIES = ["country", "grande-region", "region", "canton",
                        "commune", "lu:commune", "address", "poi", "other"]

PALETTES = {
    "light": {
        "bg": "#f3f4f6", "panel": "#ffffff", "fg": "#1f2937", "muted": "#6b7280",
        "border": "#d1d5db", "accent": "#2563eb", "field": "#ffffff",
        "header": "#e5e7eb", "btn": "#e5e7eb", "btn_fg": "#1f2937",
        "sel_bg": "#dbeafe", "sel_fg": "#1e3a8a",
        "add_bg": "#dcfce7", "add_fg": "#166534", "add_bd": "#86efac", "add_btn": "#16a34a",
        "rem_bg": "#fee2e2", "rem_fg": "#991b1b", "rem_bd": "#fca5a5", "rem_btn": "#dc2626",
        "both_bg": "#fef3c7", "both_fg": "#92400e",
        "chip_bg": "#e5e7eb", "chip_fg": "#111827", "chip_bd": "#cbd5e1",
        "kw_bg": "#dbeafe", "kw_fg": "#1e40af", "kw_bd": "#93c5fd",
        "sug_bg": "#ffffff", "sug_fg": "#374151", "sug_bd": "#cbd5e1",
    },
    "dark": {
        "bg": "#1b1c21", "panel": "#25272e", "fg": "#e5e7eb", "muted": "#9ca3af",
        "border": "#3b3f4a", "accent": "#3b82f6", "field": "#2d303a",
        "header": "#30333d", "btn": "#3a3e4a", "btn_fg": "#f3f4f6",
        "sel_bg": "#1e3a5f", "sel_fg": "#dbeafe",
        "add_bg": "#14532d", "add_fg": "#bbf7d0", "add_bd": "#15803d", "add_btn": "#16a34a",
        "rem_bg": "#7f1d1d", "rem_fg": "#fecaca", "rem_bd": "#b91c1c", "rem_btn": "#dc2626",
        "both_bg": "#78350f", "both_fg": "#fde68a",
        "chip_bg": "#3b3f4a", "chip_fg": "#f3f4f6", "chip_bd": "#4b5563",
        "kw_bg": "#1e3a8a", "kw_fg": "#bfdbfe", "kw_bd": "#2563eb",
        "sug_bg": "#25272e", "sug_fg": "#d1d5db", "sug_bd": "#4b5563",
    },
}


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def shade(hex_color, factor):
    """factor > 1 lightens, factor < 1 darkens."""
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    if factor >= 1:
        r, g, b = (int(c + (255 - c) * (factor - 1)) for c in (r, g, b))
    else:
        r, g, b = (int(c * factor) for c in (r, g, b))
    return f"#{r:02x}{g:02x}{b:02x}"


def load_config():
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ----------------------------------------------------------------------------
# Bubble ("chip") widget
# ----------------------------------------------------------------------------

class TagFlow(ttk.Frame):
    """Wrapping rows of rounded bubbles drawn on a canvas.

    chips: list of dicts with keys
        text  - label
        kind  - existing | add | remove | kw | suggest   (decides colours)
        icon  - optional trailing symbol, e.g. "×"
    Any other keys are passed back to on_click(chip) untouched.
    """

    PAD_X, PAD_Y, GAP = 10, 3, 6

    def __init__(self, master, app, on_click, lines=3, empty_text=""):
        super().__init__(master)
        self.app = app
        self.on_click = on_click
        self.lines = lines
        self.empty_text = empty_text
        self.chips = []

        self.canvas = tk.Canvas(self, highlightthickness=1, bd=0)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vsb.pack(side="right", fill="y")

        self.canvas.bind("<Configure>", lambda _e: self.redraw())
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda _e: self._scroll(-1))
        self.canvas.bind("<Button-5>", lambda _e: self._scroll(1))
        self.apply_height()

    def apply_height(self):
        line = self.app.chip_font.metrics("linespace") + 2 * self.PAD_Y + self.GAP
        self.canvas.configure(height=line * self.lines + self.GAP)

    def set_chips(self, chips, empty_text=None):
        self.chips = chips
        if empty_text is not None:
            self.empty_text = empty_text
        self.redraw()

    # -- drawing -----------------------------------------------------------
    def _round_rect(self, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x1 + r, y1, x2 - r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
               x2, y1 + r, x2, y2 - r, x2, y2 - r, x2, y2, x2 - r, y2, x2 - r, y2,
               x1 + r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y2 - r, x1, y1 + r,
               x1, y1 + r, x1, y1]
        return self.canvas.create_polygon(pts, smooth=True, **kw)

    def redraw(self):
        c, p, gap = self.canvas, self.app.p, self.GAP
        c.delete("all")
        c.configure(bg=p["panel"], highlightbackground=p["border"],
                    highlightcolor=p["border"])
        width = max(c.winfo_width(), 60)
        font, strike = self.app.chip_font, self.app.chip_font_strike
        h = font.metrics("linespace") + 2 * self.PAD_Y
        if not self.chips:
            c.create_text(gap + 2, gap + 2, anchor="nw", text=self.empty_text,
                          fill=p["muted"], font=font, width=width - 2 * gap)
            c.configure(scrollregion=(0, 0, width, h + 2 * gap))
            return
        x, y = gap, gap
        for idx, chip in enumerate(self.chips):
            kind = chip.get("kind", "existing")
            bg, fg, bd = self.app.chip_colors(kind)
            text_font = strike if kind == "remove" else font
            icon = chip.get("icon", "")
            text_w = text_font.measure(chip["text"])
            icon_w = font.measure(icon) + 8 if icon else 0
            w = min(text_w + icon_w + 2 * self.PAD_X, width - 2 * gap)
            if x + w > width - gap and x > gap:
                x, y = gap, y + h + gap
            tag = f"chip{idx}"
            self._round_rect(x, y, x + w, y + h, h // 2, fill=bg, outline=bd, tags=(tag,))
            c.create_text(x + self.PAD_X, y + h / 2, anchor="w", text=chip["text"],
                          fill=fg, font=text_font, tags=(tag,))
            if icon:
                c.create_text(x + w - self.PAD_X, y + h / 2, anchor="e", text=icon,
                              fill=fg, font=font, tags=(tag,))
            x += w + gap
        c.configure(scrollregion=(0, 0, width, y + h + gap))

    # -- interaction -------------------------------------------------------
    def _chip_under_pointer(self):
        items = self.canvas.find_withtag("current")
        if not items:
            return None
        for tag in self.canvas.gettags(items[0]):
            if tag.startswith("chip"):
                idx = int(tag[4:])
                if idx < len(self.chips):
                    return idx
        return None

    def _on_press(self, _event):
        idx = self._chip_under_pointer()
        if idx is not None:
            self.on_click(self.chips[idx])

    def _on_motion(self, _event):
        self.canvas.configure(cursor="hand2" if self._chip_under_pointer() is not None else "")

    def _on_wheel(self, event):
        self._scroll(-1 if event.delta > 0 else 1)

    def _scroll(self, units):
        self.canvas.yview_scroll(units, "units")


# ----------------------------------------------------------------------------
# Autocomplete popup for entries (tags / zones / …), fed by the API suggest
# endpoints through a debounced background call.
# ----------------------------------------------------------------------------

class SuggestPopup:
    """A small list popup under an entry.

    ``suggest(text)`` is called in a worker thread and must return a list of
    strings. Selecting an item replaces the text after the last comma in the
    entry (or the whole entry if there is no comma).
    """

    def __init__(self, app, entry, suggest):
        self.app = app
        self.entry = entry
        self.suggest = suggest
        self.win = None
        self.listbox = None
        self._after_id = None
        self._req_id = 0

    def schedule(self, text):
        if self._after_id is not None:
            self.app.after_cancel(self._after_id)
        self._after_id = self.app.after(250, lambda: self._fetch(text))

    def cancel(self):
        if self._after_id is not None:
            self.app.after_cancel(self._after_id)
            self._after_id = None
        self.hide()

    def _fetch(self, text):
        self._after_id = None
        token = text.split(",")[-1].strip()
        if len(token) < 2:
            self.hide()
            return
        req = self._req_id = self._req_id + 1

        def work():
            try:
                items = [str(i.get("text") or i.get("id") or i.get("name") or i)
                         for i in self.suggest(token)][:12]
            except Exception:  # noqa: BLE001 - autocomplete must never break the UI
                items = []
            self.app.ui(lambda: self._show(items) if req == self._req_id else None)

        threading.Thread(target=work, daemon=True).start()

    def _show(self, items):
        self.hide()
        if not items:
            return
        self.win = tk.Toplevel(self.entry)
        self.win.attributes("-topmost", True)
        x = self.entry.winfo_rootx()
        y = self.entry.winfo_rooty() + self.entry.winfo_height()
        self.win.geometry(f"+{x}+{y}")
        self.listbox = tk.Listbox(self.win, height=min(len(items), 10), exportselection=False)
        for it in items:
            self.listbox.insert("end", it)
        self.listbox.pack(fill="both", expand=True)
        self.listbox.bind("<Button-1>", self._pick)
        self.listbox.bind("<Return>", self._pick)
        self.entry.bind("<Escape>", lambda _e: self.hide(), add="+")

    def _pick(self, _event):
        sel = self.listbox.curselection()
        if not sel:
            return
        value = self.listbox.get(sel[0])
        text = self.entry.get()
        head = text.rsplit(",", 1)[0] if "," in text else ""
        self.entry.delete(0, "end")
        self.entry.insert(0, (head + ", " if head else "") + value + ", ")
        self.hide()

    def hide(self):
        if self.win is not None:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None
            self.listbox = None


# ----------------------------------------------------------------------------
# Application
# ----------------------------------------------------------------------------

class KeywordManager(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("data.public.lu – Manager")
        self.geometry("1400x960")
        self.minsize(1100, 700)

        cfg = load_config()
        self.theme = cfg.get("theme") if cfg.get("theme") in PALETTES else "light"
        self.font_size = min(max(int(cfg.get("font_size", 10)), 8), 26) \
            if str(cfg.get("font_size", "10")).isdigit() else 10
        self.p = PALETTES[self.theme]

        self.datasets = {}    # id -> {"id", "title", "slug", "tags", "page", "n_resources"}
        self.order = []       # ids in load order
        self.checked = set()  # ticked dataset ids
        self.pending = {}     # id -> [keywords to add]
        self.removals = {}    # id -> [existing tags to remove]
        self.meta_staged = {} # id -> validated metadata payload (metadata tab)
        self.input_kws = []   # keyword bubbles typed by the user
        self.queue = []       # file-uploader queue items
        self.create_queue = []  # new-dataset queue items
        self._uid = 0
        self.edit_uid = None
        self.col_bases = []   # (treeview, {column: base width}) for font scaling
        self._auto_title = True
        self._auto_format = True
        self.sort_state = {"col": None, "reverse": False}
        self._last_checked = None
        self.busy = False
        self.ui_queue = queue.Queue()
        self.vocab = {"licenses": [], "frequencies": [], "types": {}, "extensions": []}
        self.meta_loaded = None  # dataset currently loaded in the metadata form

        self.api_key = tk.StringVar()
        self.org_id = tk.StringVar(value=cfg.get("org_id") or DEFAULT_ORG_ID)
        self.dataset_ref = tk.StringVar()
        self.filter_text = tk.StringVar()
        self.only_checked = tk.BooleanVar(value=False)
        self.only_staged = tk.BooleanVar(value=False)
        self.kw_var = tk.StringVar()
        self.status = tk.StringVar(value="Enter your API key to get started.")
        self.show_key = tk.BooleanVar(value=False)
        self.data_folder = tk.StringVar(value=cfg.get("data_folder") or "")
        self.up_filter = tk.StringVar()
        self.f_op = tk.StringVar(value="file_upload")
        self.f_path = tk.StringVar()
        self.f_url = tk.StringVar()
        self.f_type = tk.StringVar()
        self.f_format = tk.StringVar()
        self.f_title = tk.StringVar()
        # metadata tab variables
        self.m_ds = tk.StringVar()
        self.m_title = tk.StringVar()
        self.m_acronym = tk.StringVar()
        self.m_license = tk.StringVar()
        self.m_frequency = tk.StringVar()
        self.m_freq_date = tk.StringVar()
        self.m_private = tk.BooleanVar(value=False)
        self.m_zones = tk.StringVar()
        self.m_granularity = tk.StringVar()
        self.m_temp_start = tk.StringVar()
        self.m_temp_end = tk.StringVar()
        self.m_cp_name = tk.StringVar()
        self.m_cp_email = tk.StringVar()
        # new-dataset tab variables
        self.n_title = tk.StringVar()
        self.n_acronym = tk.StringVar()
        self.n_license = tk.StringVar()
        self.n_frequency = tk.StringVar()
        self.n_tags = tk.StringVar()
        self.n_private = tk.BooleanVar(value=False)

        # fonts (resized together by apply_fonts)
        self.base_fonts = []
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
                     "TkCaptionFont", "TkSmallFont", "TkTooltipFont", "TkFixedFont"):
            try:
                self.base_fonts.append(tkfont.nametofont(name))
            except tk.TclError:
                pass
        self.bold_font = tkfont.Font(font="TkDefaultFont")
        self.title_font = tkfont.Font(font="TkDefaultFont")
        self.chip_font = tkfont.Font(font="TkDefaultFont")
        self.chip_font_strike = tkfont.Font(font="TkDefaultFont")
        self.chip_font_strike.configure(overstrike=True)

        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        self.flows = []

        self._build_ui()
        self.apply_theme(self.theme)
        self.apply_fonts()
        self.refresh_tree()
        self.refresh_input_chips()

        self.filter_text.trace_add("write", lambda *_: self.refresh_tree())
        self.only_checked.trace_add("write", lambda *_: self.refresh_tree())
        self.only_staged.trace_add("write", lambda *_: self.refresh_tree())
        self.up_filter.trace_add("write", lambda *_: self.refresh_up_tree())
        for seq, delta in (("<Control-plus>", 1), ("<Control-equal>", 1),
                           ("<Control-KP_Add>", 1), ("<Control-minus>", -1),
                           ("<Control-KP_Subtract>", -1)):
            self.bind_all(seq, lambda _e, d=delta: self.change_font(d))
        self.bind_all("<Control-0>", lambda _e: self.change_font(0, reset=True))
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------- the API
    def api(self):
        """A client bound to the API key currently in the entry."""
        return DataPublicClient(api_key=self.api_key.get().strip())

    def require_key(self):
        if not self.api_key.get().strip():
            messagebox.showwarning("API key missing", "Please enter your API key first.")
            return False
        return True

    # ------------------------------------------------------------ UI build
    def _build_ui(self):
        pad = {"padx": 6, "pady": 3}

        # --- top bar -------------------------------------------------------
        top = ttk.Frame(self)
        top.pack(fill="x", padx=10, pady=(8, 0))
        ttk.Label(top, text="data.public.lu  ·  Manager",
                  font=self.title_font).pack(side="left")
        self.btn_theme = ttk.Button(top, command=self.toggle_theme)
        self.btn_theme.pack(side="right")
        ttk.Button(top, text="A+", width=3,
                   command=lambda: self.change_font(1)).pack(side="right", padx=(4, 10))
        ttk.Button(top, text="A" + MINUS, width=3,
                   command=lambda: self.change_font(-1)).pack(side="right", padx=4)
        ttk.Label(top, text="Text size:", style="Muted.TLabel").pack(side="right", padx=4)

        ttk.Label(self, textvariable=self.status, style="Status.TLabel", anchor="w").pack(
            fill="x", side="bottom")

        # --- connection ----------------------------------------------------
        conn = ttk.LabelFrame(self, text="1 · Connection")
        conn.pack(fill="x", padx=10, pady=(8, 4))
        conn.columnconfigure(1, weight=1)
        conn.columnconfigure(4, weight=1)

        ttk.Label(conn, text="API key:").grid(row=0, column=0, sticky="w", **pad)
        self.key_entry = ttk.Entry(conn, textvariable=self.api_key, show="•")
        self.key_entry.grid(row=0, column=1, sticky="ew", **pad)
        ttk.Checkbutton(conn, text="show", variable=self.show_key,
                        command=self._toggle_key).grid(row=0, column=2, **pad)
        self.btn_test = ttk.Button(conn, text="Test key", command=self.test_key)
        self.btn_test.grid(row=0, column=3, **pad)

        ttk.Label(conn, text="Organisation ID:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(conn, textvariable=self.org_id).grid(row=1, column=1, sticky="ew", **pad)
        self.btn_load = ttk.Button(conn, text="Load all datasets",
                                   style="Accent.TButton", command=self.load_org_datasets)
        self.btn_load.grid(row=1, column=3, **pad)

        ttk.Label(conn, text="…or a single dataset (ID / slug / URL):").grid(
            row=0, column=4, sticky="w", **pad)
        ref_entry = ttk.Entry(conn, textvariable=self.dataset_ref)
        ref_entry.grid(row=1, column=4, sticky="ew", **pad)
        ref_entry.bind("<Return>", lambda _e: self.add_single_dataset())
        self.btn_add_one = ttk.Button(conn, text="Add dataset",
                                      command=self.add_single_dataset)
        self.btn_add_one.grid(row=1, column=5, **pad)

        # --- mode tabs -----------------------------------------------------
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=(4, 6))
        self.tab_kw = ttk.Frame(self.notebook)
        self.tab_meta = ttk.Frame(self.notebook)
        self.tab_up = ttk.Frame(self.notebook)
        self.tab_new = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_kw, text="Keyword editor")
        self.notebook.add(self.tab_meta, text="Dataset metadata")
        self.notebook.add(self.tab_up, text="File uploader")
        self.notebook.add(self.tab_new, text="New dataset")

        self._build_keyword_tab()
        self._build_metadata_tab()
        self._build_upload_tab()
        self._build_new_tab()

    def _build_keyword_tab(self):
        pad = {"padx": 6, "pady": 3}
        tab = self.tab_kw

        # --- main split ----------------------------------------------------
        main = ttk.PanedWindow(tab, orient="horizontal")
        main.pack(fill="both", expand=True, padx=4, pady=4)

        left = ttk.LabelFrame(main, text="2 · Datasets  (tick the boxes of the ones to change)")
        main.add(left, weight=5)

        bar = ttk.Frame(left)
        bar.pack(fill="x", padx=4, pady=(4, 2))
        ttk.Label(bar, text="Filter:").pack(side="left")
        ttk.Entry(bar, textvariable=self.filter_text, width=26).pack(side="left", padx=4)
        ttk.Checkbutton(bar, text="only ticked", variable=self.only_checked).pack(
            side="left", padx=6)
        ttk.Checkbutton(bar, text="only with staged changes",
                        variable=self.only_staged).pack(side="left", padx=6)
        self.count_label = ttk.Label(bar, text="", style="Muted.TLabel")
        self.count_label.pack(side="right")

        bar2 = ttk.Frame(left)
        bar2.pack(fill="x", padx=4, pady=(0, 4))
        ttk.Button(bar2, text="Tick all shown", command=self.check_all_shown).pack(side="left")
        ttk.Button(bar2, text="Untick all", command=self.uncheck_all).pack(side="left", padx=4)
        ttk.Button(bar2, text="Clear list", command=self.clear_list).pack(side="right")
        ttk.Button(bar2, text="Remove ticked from list",
                   command=self.remove_from_list).pack(side="right", padx=4)

        cols = ("check", "title", "id", "tags", "pending", "removal")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="extended")
        self.col_base = {"check": 46, "title": 270, "id": 170, "tags": 250,
                         "pending": 150, "removal": 150}
        self.col_bases.append((self.tree, self.col_base))
        titles = {"title": "Title", "id": "ID", "tags": "Existing tags",
                  "pending": "+ To add", "removal": MINUS + " To remove"}
        self.tree.heading("check", text=CHECK_OFF, command=self.toggle_all_visible)
        self.tree.column("check", width=self.col_base["check"], stretch=False, anchor="center")
        for col, text in titles.items():
            self.tree.heading(col, text=text, command=lambda c=col: self.sort_by(c))
            self.tree.column(col, width=self.col_base[col], anchor="w")
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        hsb.pack(side="bottom", fill="x")
        vsb.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Button-1>", self.on_tree_click)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.on_targets_changed())
        self.tree.bind("<space>", self.on_space)
        self.tree.bind("<Control-a>", lambda _e: (self.check_all_shown(), "break")[1])
        self.tree.bind("<Double-1>", self.open_in_browser)

        # --- right: keywords ----------------------------------------------
        right = ttk.LabelFrame(main, text="3 · Keywords")
        main.add(right, weight=3)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(3, weight=3)
        right.rowconfigure(9, weight=2)

        self.sel_label = ttk.Label(right, text="", font=self.bold_font)
        self.sel_label.grid(row=0, column=0, sticky="w", **pad)

        legend = ttk.Frame(right)
        legend.grid(row=1, column=0, sticky="w", padx=6)
        ttk.Label(legend, text="existing", style="LegExisting.TLabel").pack(side="left", padx=(0, 4))
        ttk.Label(legend, text="+ will be ADDED", style="LegAdd.TLabel").pack(side="left", padx=4)
        ttk.Label(legend, text=MINUS + " will be REMOVED", style="LegRemove.TLabel").pack(
            side="left", padx=4)
        ttk.Label(legend, text="keyword to apply", style="LegKw.TLabel").pack(side="left", padx=4)

        ttk.Label(right, text="Tags on the ticked datasets  (click a tag to stage / undo removal)",
                  style="Muted.TLabel").grid(row=2, column=0, sticky="w", **pad)
        self.flow_tags = TagFlow(right, self, self.on_tag_chip, lines=5)
        self.flow_tags.grid(row=3, column=0, sticky="nsew", **pad)

        ttk.Label(right, text="Keywords to apply  (type, then Enter or comma; suggestions come from the API)",
                  style="Muted.TLabel").grid(row=4, column=0, sticky="w", **pad)
        entry_row = ttk.Frame(right)
        entry_row.grid(row=5, column=0, sticky="ew", **pad)
        entry_row.columnconfigure(0, weight=1)
        self.kw_entry = ttk.Entry(entry_row, textvariable=self.kw_var)
        self.kw_entry.grid(row=0, column=0, sticky="ew")
        self.kw_entry.bind("<Return>", lambda _e: (self.commit_entry(), "break")[1])
        self.kw_entry.bind("<KeyRelease>", self.on_kw_key)
        self.kw_entry.bind("<BackSpace>", self.on_kw_backspace)
        self.kw_suggest = SuggestPopup(self, self.kw_entry,
                                       lambda q: self.api().suggest_tags(q))
        ttk.Button(entry_row, text="Clear", command=self.clear_input).grid(
            row=0, column=1, padx=(6, 0))
        self.flow_input = TagFlow(right, self, self.on_input_chip, lines=2,
                                  empty_text="Typed keywords appear here as bubbles.")
        self.flow_input.grid(row=6, column=0, sticky="ew", **pad)

        actions = ttk.Frame(right)
        actions.grid(row=7, column=0, sticky="ew", **pad)
        actions.columnconfigure(0, weight=1)
        actions.columnconfigure(1, weight=1)
        ttk.Button(actions, text="+  Add to ticked", style="Add.TButton",
                   command=self.stage_add_clicked).grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(actions, text=MINUS + "  Remove from ticked", style="Remove.TButton",
                   command=self.stage_remove_clicked).grid(row=0, column=1, sticky="ew", padx=(4, 0))

        ttk.Label(right, text="Popular keywords on loaded datasets  (click to use)",
                  style="Muted.TLabel").grid(row=8, column=0, sticky="w", **pad)
        self.flow_pop = TagFlow(right, self, self.on_pop_chip, lines=4,
                                empty_text="Load datasets to see their most used keywords.")
        self.flow_pop.grid(row=9, column=0, sticky="nsew", **pad)

        misc = ttk.Frame(right)
        misc.grid(row=10, column=0, sticky="ew", **pad)
        ttk.Button(misc, text="Un-stage ticked", command=self.unstage_selected).pack(side="left")
        ttk.Button(misc, text="Clear all staged", command=self.clear_all_staged).pack(
            side="left", padx=6)
        ttk.Button(misc, text="Import CSV…", command=self.import_csv).pack(side="right")
        self.flows = [self.flow_tags, self.flow_input, self.flow_pop]

        # --- upload + log --------------------------------------------------
        bottom = ttk.LabelFrame(tab, text="4 · Upload keyword changes")
        bottom.pack(fill="both", padx=4, pady=(4, 4))
        topline = ttk.Frame(bottom)
        topline.pack(fill="x", padx=4, pady=4)
        self.sum_ds = ttk.Label(topline, text="No staged changes.")
        self.sum_ds.pack(side="left")
        self.sum_add = ttk.Label(topline, text="", style="AddText.TLabel")
        self.sum_add.pack(side="left", padx=(10, 0))
        self.sum_rem = ttk.Label(topline, text="", style="RemText.TLabel")
        self.sum_rem.pack(side="left", padx=(10, 0))
        self.btn_upload = ttk.Button(topline, text="Upload staged changes",
                                     style="Accent.TButton", command=self.upload_changes)
        self.btn_upload.pack(side="right")
        self.progress = ttk.Progressbar(topline, length=220, mode="determinate")
        self.progress.pack(side="right", padx=10)

        log_frame = ttk.Frame(bottom)
        log_frame.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        self.log_box = tk.Text(log_frame, height=7, wrap="word", state="disabled",
                               relief="flat", highlightthickness=1, bd=0)
        lsb = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=lsb.set)
        self.log_box.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

    # -------------------------------------------------- theme and font size
    def chip_colors(self, kind):
        p = self.p
        return {
            "existing": (p["chip_bg"], p["chip_fg"], p["chip_bd"]),
            "add": (p["add_bg"], p["add_fg"], p["add_bd"]),
            "remove": (p["rem_bg"], p["rem_fg"], p["rem_bd"]),
            "kw": (p["kw_bg"], p["kw_fg"], p["kw_bd"]),
            "suggest": (p["sug_bg"], p["sug_fg"], p["sug_bd"]),
        }.get(kind, (p["chip_bg"], p["chip_fg"], p["chip_bd"]))

    def apply_theme(self, name):
        self.theme = name
        p = self.p = PALETTES[name]
        st = self.style
        dark = name == "dark"

        def hover(colour):
            return shade(colour, 1.15 if dark else 0.93)

        self.configure(bg=p["bg"])
        st.configure(".", background=p["bg"], foreground=p["fg"], bordercolor=p["border"],
                     lightcolor=p["bg"], darkcolor=p["bg"], troughcolor=p["bg"],
                     fieldbackground=p["field"], focuscolor=p["accent"],
                     insertcolor=p["fg"], selectbackground=p["sel_bg"],
                     selectforeground=p["sel_fg"])
        st.configure("TFrame", background=p["bg"])
        st.configure("TLabel", background=p["bg"], foreground=p["fg"])
        st.configure("Muted.TLabel", foreground=p["muted"])
        st.configure("Status.TLabel", background=p["header"], foreground=p["muted"],
                     padding=(8, 3))
        st.configure("AddText.TLabel", foreground=p["add_btn"], font=self.bold_font)
        st.configure("RemText.TLabel", foreground=p["rem_btn"], font=self.bold_font)
        for style_name, bg, fg in (("LegExisting.TLabel", p["chip_bg"], p["chip_fg"]),
                                   ("LegAdd.TLabel", p["add_bg"], p["add_fg"]),
                                   ("LegRemove.TLabel", p["rem_bg"], p["rem_fg"]),
                                   ("LegKw.TLabel", p["kw_bg"], p["kw_fg"])):
            st.configure(style_name, background=bg, foreground=fg, padding=(8, 2))
        st.configure("TLabelframe", background=p["bg"], bordercolor=p["border"],
                     lightcolor=p["bg"], darkcolor=p["bg"])
        st.configure("TLabelframe.Label", background=p["bg"], foreground=p["fg"],
                     font=self.bold_font)

        def style_button(name, bg, fg, border):
            st.configure(name, background=bg, foreground=fg, bordercolor=border,
                         lightcolor=bg, darkcolor=bg, focuscolor=bg,
                         padding=(10, 4), relief="flat", borderwidth=1)
            st.map(name,
                   background=[("disabled", p["border"]), ("pressed", shade(bg, 0.8)),
                               ("active", hover(bg))],
                   foreground=[("disabled", p["muted"])],
                   lightcolor=[("active", hover(bg))], darkcolor=[("active", hover(bg))])

        style_button("TButton", p["btn"], p["btn_fg"], p["border"])
        style_button("Accent.TButton", p["accent"], "#ffffff", p["accent"])
        style_button("Add.TButton", p["add_btn"], "#ffffff", p["add_btn"])
        style_button("Remove.TButton", p["rem_btn"], "#ffffff", p["rem_btn"])

        st.configure("TEntry", fieldbackground=p["field"], foreground=p["fg"],
                     bordercolor=p["border"], lightcolor=p["field"], darkcolor=p["field"],
                     insertcolor=p["fg"], padding=3)
        st.map("TEntry", bordercolor=[("focus", p["accent"])],
               lightcolor=[("focus", p["accent"])], darkcolor=[("focus", p["accent"])],
               fieldbackground=[("disabled", p["header"])],
               foreground=[("disabled", p["muted"])])
        st.configure("TCombobox", fieldbackground=p["field"], background=p["btn"],
                     foreground=p["fg"], arrowcolor=p["fg"], bordercolor=p["border"],
                     lightcolor=p["field"], darkcolor=p["field"], padding=3,
                     selectbackground=p["field"], selectforeground=p["fg"])
        st.map("TCombobox",
               fieldbackground=[("disabled", p["header"]), ("readonly", p["field"])],
               foreground=[("disabled", p["muted"])],
               selectbackground=[("readonly", p["field"])],
               selectforeground=[("readonly", p["fg"])],
               bordercolor=[("focus", p["accent"])])
        self.option_add("*TCombobox*Listbox.background", p["field"])
        self.option_add("*TCombobox*Listbox.foreground", p["fg"])
        self.option_add("*TCombobox*Listbox.selectBackground", p["sel_bg"])
        self.option_add("*TCombobox*Listbox.selectForeground", p["sel_fg"])
        st.configure("TRadiobutton", background=p["bg"], foreground=p["fg"],
                     indicatorbackground=p["field"], indicatorforeground=p["fg"],
                     indicatorcolor=p["field"])
        st.map("TRadiobutton", background=[("active", p["bg"])],
               indicatorcolor=[("selected", p["accent"])])
        st.configure("TNotebook", background=p["bg"], bordercolor=p["border"],
                     lightcolor=p["bg"], darkcolor=p["bg"], tabmargins=(0, 4, 0, 0))
        st.configure("TNotebook.Tab", background=p["header"], foreground=p["muted"],
                     padding=(22, 7), bordercolor=p["border"], lightcolor=p["header"],
                     darkcolor=p["header"], font=self.bold_font)
        st.map("TNotebook.Tab",
               background=[("selected", p["accent"]), ("active", hover(p["header"]))],
               foreground=[("selected", "#ffffff"), ("active", p["fg"])],
               lightcolor=[("selected", p["accent"])],
               darkcolor=[("selected", p["accent"])])
        st.configure("TCheckbutton", background=p["bg"], foreground=p["fg"],
                     indicatorbackground=p["field"], indicatorforeground=p["fg"],
                     indicatorcolor=p["field"])
        st.map("TCheckbutton", background=[("active", p["bg"])],
               indicatorcolor=[("selected", p["accent"])])

        st.configure("Treeview", background=p["panel"], fieldbackground=p["panel"],
                     foreground=p["fg"], bordercolor=p["border"],
                     lightcolor=p["panel"], darkcolor=p["panel"])
        st.map("Treeview", background=[("selected", p["sel_bg"])],
               foreground=[("selected", p["sel_fg"])])
        st.configure("Treeview.Heading", background=p["header"], foreground=p["fg"],
                     bordercolor=p["border"], lightcolor=p["header"],
                     darkcolor=p["header"], relief="flat", padding=(6, 4))
        st.map("Treeview.Heading", background=[("active", hover(p["header"]))])

        for orient in ("Vertical", "Horizontal"):
            st.configure(f"{orient}.TScrollbar", background=p["btn"], troughcolor=p["bg"],
                         bordercolor=p["bg"], arrowcolor=p["fg"],
                         lightcolor=p["btn"], darkcolor=p["btn"])
            st.map(f"{orient}.TScrollbar", background=[("active", hover(p["btn"]))])
        st.configure("Horizontal.TProgressbar", background=p["accent"],
                     troughcolor=p["header"], bordercolor=p["border"],
                     lightcolor=p["accent"], darkcolor=p["accent"])
        st.configure("TPanedwindow", background=p["bg"])

        self.tree.tag_configure("pending", background=p["add_bg"], foreground=p["add_fg"])
        self.tree.tag_configure("removal", background=p["rem_bg"], foreground=p["rem_fg"])
        self.tree.tag_configure("both", background=p["both_bg"], foreground=p["both_fg"])
        self.queue_tree.tag_configure("q_ok", background=p["add_bg"], foreground=p["add_fg"])
        self.queue_tree.tag_configure("q_err", background=p["rem_bg"], foreground=p["rem_fg"])
        self.queue_tree.tag_configure("q_busy", background=p["both_bg"], foreground=p["both_fg"])
        self.create_tree.tag_configure("q_ok", background=p["add_bg"], foreground=p["add_fg"])
        self.create_tree.tag_configure("q_err", background=p["rem_bg"], foreground=p["rem_fg"])
        self.create_tree.tag_configure("q_busy", background=p["both_bg"], foreground=p["both_fg"])
        for box in (self.log_box, self.ulog_box, self.f_desc, self.m_desc, self.n_desc):
            box.configure(bg=p["field"], fg=p["fg"], insertbackground=p["fg"],
                          highlightbackground=p["border"], highlightcolor=p["accent"],
                          selectbackground=p["sel_bg"], selectforeground=p["sel_fg"])
        self.btn_theme.configure(text="Light mode" if dark else "Dark mode")
        for flow in self.flows:
            flow.redraw()

    def toggle_theme(self):
        self.apply_theme("light" if self.theme == "dark" else "dark")
        self.save_config()

    def apply_fonts(self):
        size = self.font_size
        for f in self.base_fonts:
            f.configure(size=size)
        self.bold_font.configure(size=size, weight="bold")
        self.title_font.configure(size=size + 4, weight="bold")
        for f in (self.chip_font, self.chip_font_strike):
            f.configure(size=max(size - 1, 7))
        base = tkfont.nametofont("TkDefaultFont")
        self.style.configure("Treeview", rowheight=base.metrics("linespace") + 10)
        for tree, bases in self.col_bases:
            for col, width in bases.items():
                tree.column(col, width=int(width * size / 10))
        for flow in self.flows:
            flow.apply_height()
            flow.redraw()

    def change_font(self, delta, reset=False):
        self.font_size = 10 if reset else min(max(self.font_size + delta, 8), 26)
        self.apply_fonts()
        self.save_config()

    def save_config(self):
        try:
            CONFIG_PATH.write_text(json.dumps({
                "theme": self.theme, "font_size": self.font_size,
                "org_id": self.org_id.get().strip(),
                "data_folder": self.data_folder.get().strip()}), encoding="utf-8")
        except OSError:
            pass  # settings are a convenience, never fatal

    def on_close(self):
        self.save_config()
        self.destroy()

    # ------------------------------------------------------------ plumbing
    def _toggle_key(self):
        self.key_entry.configure(show="" if self.show_key.get() else "•")

    def _poll_queue(self):
        try:
            while True:
                self.ui_queue.get_nowait()()
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def ui(self, func):
        """Schedule func on the Tk main thread (safe from worker threads)."""
        self.ui_queue.put(func)

    def log(self, message):
        def _write():
            self.log_box.configure(state="normal")
            self.log_box.insert("end", message + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self.ui(_write)

    def set_status(self, message):
        self.ui(lambda: self.status.set(message))

    def set_busy(self, busy):
        def _apply():
            self.busy = busy
            state = "disabled" if busy else "normal"
            for b in (self.btn_test, self.btn_load, self.btn_add_one, self.btn_upload,
                      self.btn_queue_upload, self.btn_meta_upload, self.btn_create):
                b.configure(state=state)
        self.ui(_apply)

    def run_in_thread(self, target):
        if self.busy:
            messagebox.showinfo("Busy", "Another operation is still running.")
            return
        self.set_busy(True)

        def wrapper():
            try:
                target()
            except Exception as exc:  # noqa: BLE001 - surface everything to the user
                logging.exception("Background task failed")
                self.log(f"UNEXPECTED ERROR: {exc}")
                self.set_status(f"Error: {exc}")
            finally:
                self.set_busy(False)

        threading.Thread(target=wrapper, daemon=True).start()

    # --------------------------------------------------------- API actions
    def test_key(self):
        if not self.require_key():
            return
        client = self.api()

        def work():
            self.set_status("Checking API key…")
            try:
                me = client.me()
            except ApiError as exc:
                self.log(f"Authentication failed ({exc.status}): {exc.body[:300]}")
                self.set_status("API key rejected.")
                return
            name = f"{me.get('first_name', '')} {me.get('last_name', '')}".strip()
            self.log(f"Authentication OK – logged in as {name or me.get('slug', '?')}.")
            self.set_status("API key is valid – loading vocabularies…")
            self.load_vocab(client, in_thread=True)

        self.run_in_thread(work)

    def load_vocab(self, client=None, in_thread=False):
        """Fetch the API vocabularies (licenses, frequencies, resource types,
        extensions) and refresh the dropdowns that depend on them."""
        client = client or self.api()

        def work():
            try:
                self.vocab["licenses"] = client.licenses()
                self.vocab["frequencies"] = client.frequencies()
                self.vocab["types"] = client.resource_type_map()
                self.vocab["extensions"] = client.extensions()
            except ApiError as exc:
                self.log(f"Could not load vocabularies: {exc}")
                self.set_status("Vocabularies unavailable – using built-in fallback values.")
                return

            def apply():
                self._refresh_vocab_widgets()
                n = len(self.vocab["licenses"])
                self.log(f"Vocabularies loaded: {n} licenses, "
                         f"{len(self.vocab['frequencies'])} frequencies, "
                         f"{len(self.vocab['types'])} resource types, "
                         f"{len(self.vocab['extensions'])} allowed extensions.")
                self.set_status("API vocabularies loaded.")
            self.ui(apply)

        if in_thread:
            work()  # already running inside a worker thread
        else:
            self.run_in_thread(work)

    def _license_choices(self):
        return [""] + [f"{l['id']} – {l.get('title') or l['id']}"
                       for l in self.vocab["licenses"]]

    def _frequency_choices(self):
        return [""] + [f"{f['id']} – {f.get('label') or f['id']}"
                       for f in self.vocab["frequencies"]]

    def _type_choices(self):
        return [f"{rid} ({label})" for rid, label in self.vocab["types"].items()] \
            or ["main (Fichier principal)"]

    def _refresh_vocab_widgets(self):
        """Re-fill the comboboxes that are driven by the API vocabularies."""
        for combo, values in ((getattr(self, "m_license_combo", None), self._license_choices()),
                              (getattr(self, "n_license_combo", None), self._license_choices()),
                              (getattr(self, "m_freq_combo", None), self._frequency_choices()),
                              (getattr(self, "n_freq_combo", None), self._frequency_choices()),
                              (getattr(self, "f_type_combo", None), self._type_choices())):
            if combo is not None:
                combo.configure(values=values)
        if getattr(self, "f_type_combo", None) and not self.f_type.get():
            self.f_type.set(self._type_choices()[0])

    def load_org_datasets(self):
        org = self.org_id.get().strip()
        if not org:
            messagebox.showwarning("Organisation ID missing",
                                   "Please enter an organisation ID.")
            return
        self.save_config()
        client = self.api()

        def work():
            self.log(f"Loading datasets of organisation {org}…")
            try:
                loaded = client.list_org_datasets(org)
            except ApiError as exc:
                self.log(f"ERROR loading datasets: {exc}")
                self.set_status("Loading failed.")
                return

            def apply():
                for ds in loaded:
                    self._store_dataset(ds)
                self.refresh_tree()
                self.rebuild_frequent()
            self.ui(apply)
            self.log(f"Loaded {len(loaded)} dataset(s).")
            self.set_status(f"Loaded {len(loaded)} dataset(s).")
            if not self.vocab["licenses"]:
                self.load_vocab(client, in_thread=True)

        self.run_in_thread(work)

    def add_single_dataset(self):
        ref = extract_dataset_ref(self.dataset_ref.get())
        if not ref:
            messagebox.showwarning("Nothing entered", "Enter a dataset ID, slug or URL.")
            return
        client = self.api()

        def work():
            self.set_status(f"Fetching dataset {ref}…")
            try:
                ds = client.get_dataset(ref)
            except ApiError as exc:
                self.log(f"ERROR fetching {ref}: {exc.status} {exc.body[:300]}")
                self.set_status("Dataset not found.")
                return

            def apply():
                self._store_dataset(ds)
                self.checked.add(ds["id"])
                self.refresh_tree()
                self.rebuild_frequent()
                if self.tree.exists(ds["id"]):
                    self.tree.see(ds["id"])
            self.ui(apply)
            self.log(f"Added dataset: {ds.get('title')} ({ds['id']})")
            self.set_status("Dataset added and ticked.")

        self.run_in_thread(work)

    def upload_changes(self):
        if not self.pending and not self.removals:
            messagebox.showinfo("Nothing to upload", "No staged keyword changes.")
            return
        if not self.require_key():
            return
        job_ids = list(dict.fromkeys(list(self.pending) + list(self.removals)))
        n_add = sum(len(v) for v in self.pending.values())
        n_rem = sum(len(v) for v in self.removals.values())
        if not messagebox.askyesno(
                "Confirm upload",
                f"Apply keyword changes to {len(job_ids)} dataset(s) on data.public.lu?\n\n"
                f"  +  {n_add} keyword(s) to ADD\n"
                f"  {MINUS}  {n_rem} keyword(s) to REMOVE\n\n"
                f"All other existing tags are kept."):
            return
        jobs = {i: (list(self.pending.get(i, [])), list(self.removals.get(i, [])))
                for i in job_ids}
        client = self.api()

        def work():
            ok = unchanged = failed = 0
            self.ui(lambda: self.progress.configure(maximum=len(jobs), value=0))
            for i, (ds_id, (adds, rems)) in enumerate(jobs.items(), start=1):
                title = self.datasets.get(ds_id, {}).get("title", ds_id)
                self.set_status(f"Uploading {i}/{len(jobs)}: {title}")
                try:
                    added, removed, new_tags = client.update_tags(ds_id, add=adds, remove=rems)
                    if not added and not removed:
                        self.log(f"UNCHANGED {ds_id} ({title}): nothing to add or remove.")
                        unchanged += 1
                    else:
                        self.log(f"OK {ds_id} ({title}): added {added}, removed {removed}")
                        ok += 1
                    self.ui(lambda d=ds_id, t=new_tags: self._mark_done(d, t))
                except ApiError as exc:
                    self.log(f"FAILED {ds_id} ({title}): {exc}")
                    failed += 1
                finally:
                    self.ui(lambda v=i: self.progress.configure(value=v))
                    time.sleep(0.3)  # be polite to the API

            summary = f"Upload finished – updated: {ok}, unchanged: {unchanged}, failed: {failed}"
            self.log(summary)
            self.set_status(summary)
            self.ui(self.refresh_tree)
            self.ui(self.rebuild_frequent)

        self.run_in_thread(work)

    def _mark_done(self, ds_id, tags):
        # Called on the main thread after a dataset was handled successfully.
        if ds_id in self.datasets:
            self.datasets[ds_id]["tags"] = tags
        self.pending.pop(ds_id, None)
        self.removals.pop(ds_id, None)

    # -------------------------------------------------------- data handling
    def _store_dataset(self, ds):
        ds_id = ds["id"]
        if ds_id not in self.datasets:
            self.order.append(ds_id)
        self.datasets[ds_id] = {
            "id": ds_id,
            "title": ds.get("title", ""),
            "slug": ds.get("slug", ""),
            "tags": normalise_tags(ds.get("tags")),
            "page": ds.get("page", ""),
            "n_resources": count_resources(ds),
        }

    def visible_ids(self):
        needle = self.filter_text.get().strip().casefold()
        only_checked, only_staged = self.only_checked.get(), self.only_staged.get()
        ids = []
        for ds_id in self.order:
            if only_checked and ds_id not in self.checked:
                continue
            if only_staged and ds_id not in self.pending and ds_id not in self.removals \
                    and ds_id not in self.meta_staged:
                continue
            ds = self.datasets[ds_id]
            haystack = " ".join([ds["title"], ds_id, " ".join(ds["tags"]),
                                 " ".join(self.pending.get(ds_id, [])),
                                 " ".join(self.removals.get(ds_id, []))]).casefold()
            if not needle or needle in haystack:
                ids.append(ds_id)
        col = self.sort_state["col"]
        if col:
            def key(i):
                d = self.datasets[i]
                if col == "title":
                    return d["title"].casefold()
                if col == "id":
                    return i
                if col == "tags":
                    return len(d["tags"])
                if col == "pending":
                    return len(self.pending.get(i, []))
                return len(self.removals.get(i, []))
            ids.sort(key=key, reverse=self.sort_state["reverse"])
        return ids

    def refresh_tree(self):
        selected = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        ids = self.visible_ids()
        for ds_id in ids:
            ds = self.datasets[ds_id]
            pend = self.pending.get(ds_id, [])
            rem = self.removals.get(ds_id, [])
            row_tag = "both" if pend and rem else "pending" if pend else "removal" if rem else None
            self.tree.insert(
                "", "end", iid=ds_id,
                values=(CHECK_ON if ds_id in self.checked else CHECK_OFF,
                        ds["title"], ds_id, ", ".join(ds["tags"]),
                        "+ " + ", ".join(pend) if pend else "",
                        MINUS + " " + ", ".join(rem) if rem else ""),
                tags=(row_tag,) if row_tag else ())
        keep = [i for i in ids if i in selected]
        if keep:
            self.tree.selection_set(keep)
        self.count_label.configure(
            text=f"{len(ids)} shown · {len(self.order)} loaded · {len(self.checked)} ticked")
        n_add = sum(len(v) for v in self.pending.values())
        n_rem = sum(len(v) for v in self.removals.values())
        n_ds = len(set(self.pending) | set(self.removals) | set(self.meta_staged))
        if n_ds:
            self.sum_ds.configure(text=f"{n_ds} dataset(s) with staged changes:")
            self.sum_add.configure(text=f"+{n_add} to add")
            self.sum_rem.configure(text=f"{MINUS}{n_rem} to remove")
        else:
            self.sum_ds.configure(text="No staged changes.")
            self.sum_add.configure(text="")
            self.sum_rem.configure(text="")
        self._update_header_check()
        self.on_targets_changed()

    def _update_header_check(self):
        children = self.tree.get_children()
        all_on = bool(children) and all(c in self.checked for c in children)
        self.tree.heading("check", text=CHECK_ON if all_on else CHECK_OFF)

    def rebuild_frequent(self):
        counter = Counter(t for d in self.datasets.values() for t in d["tags"])
        chips = [{"text": f"{tag}  {n}", "kind": "suggest", "icon": "+", "key": tag}
                 for tag, n in counter.most_common(60)]
        self.flow_pop.set_chips(chips)
        self.refresh_up_tree()   # keeps the uploader's dataset list in sync
        self.refresh_meta_ds_list()

    def sort_by(self, col):
        if self.sort_state["col"] == col:
            self.sort_state["reverse"] = not self.sort_state["reverse"]
        else:
            self.sort_state = {"col": col, "reverse": False}
        self.refresh_tree()

    # -------------------------------------------------------- tick boxes
    def target_ids(self):
        """Ticked datasets; if nothing is ticked, the highlighted rows."""
        if self.checked:
            return [i for i in self.order if i in self.checked]
        return [i for i in self.tree.selection() if i in self.datasets]

    def _set_check_cells(self, ids):
        for i in ids:
            if self.tree.exists(i):
                self.tree.set(i, "check", CHECK_ON if i in self.checked else CHECK_OFF)
        self.count_label.configure(
            text=f"{len(self.tree.get_children())} shown · {len(self.order)} loaded · "
                 f"{len(self.checked)} ticked")
        self._update_header_check()
        self.on_targets_changed()

    def on_tree_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        if self.tree.identify_column(event.x) != "#1":
            return None
        row = self.tree.identify_row(event.y)
        if not row:
            return None
        new_state = row not in self.checked
        ids = [row]
        children = list(self.tree.get_children())
        if event.state & 0x0001 and self._last_checked in children:  # Shift = range
            a, b = children.index(self._last_checked), children.index(row)
            ids = children[min(a, b):max(a, b) + 1]
        for i in ids:
            (self.checked.add if new_state else self.checked.discard)(i)
        self._last_checked = row
        self._set_check_cells(ids)
        return "break"

    def on_space(self, _event):
        sel = list(self.tree.selection())
        if sel:
            new_state = not all(i in self.checked for i in sel)
            for i in sel:
                (self.checked.add if new_state else self.checked.discard)(i)
            self._set_check_cells(sel)
        return "break"

    def toggle_all_visible(self):
        children = list(self.tree.get_children())
        if not children:
            return
        if all(c in self.checked for c in children):
            self.checked.difference_update(children)
        else:
            self.checked.update(children)
        self._set_check_cells(children)

    def check_all_shown(self):
        children = list(self.tree.get_children())
        self.checked.update(children)
        self._set_check_cells(children)

    def uncheck_all(self):
        ids = list(self.checked)
        self.checked.clear()
        if self.only_checked.get():
            self.refresh_tree()
        else:
            self._set_check_cells(ids)

    def open_in_browser(self, event):
        if self.tree.identify_column(event.x) == "#1":
            return
        row = self.tree.identify_row(event.y)
        if row and self.datasets[row].get("page"):
            webbrowser.open(self.datasets[row]["page"])

    # ----------------------------------------------- remove from list (local)
    def remove_from_list(self):
        if self.busy:
            messagebox.showinfo("Busy", "Wait until the running operation has finished.")
            return
        ids = self.target_ids()
        if not ids:
            messagebox.showinfo("Nothing ticked", "Tick the datasets to remove from the list.")
            return
        staged = [i for i in ids if i in self.pending or i in self.removals
                  or i in self.meta_staged]
        msg = (f"Remove {len(ids)} dataset(s) from this list?\n\n"
               f"This only removes them from this window – nothing is deleted "
               f"on data.public.lu.")
        if staged:
            msg += f"\n\n{len(staged)} of them have staged changes that will be discarded."
        if messagebox.askyesno("Remove from list", msg):
            self._drop(ids)
            self.set_status(f"Removed {len(ids)} dataset(s) from the list.")

    def clear_list(self):
        if self.busy:
            messagebox.showinfo("Busy", "Wait until the running operation has finished.")
            return
        if not self.order:
            return
        msg = ("Remove ALL datasets from this list?\n\nThis only clears this window – "
               "nothing is deleted on data.public.lu.")
        if self.pending or self.removals or self.meta_staged:
            msg += "\n\nAll staged changes will be discarded."
        if messagebox.askyesno("Clear list", msg):
            self._drop(list(self.order))
            self.set_status("List cleared.")

    def _drop(self, ids):
        for i in ids:
            self.datasets.pop(i, None)
            self.pending.pop(i, None)
            self.removals.pop(i, None)
            self.meta_staged.pop(i, None)
            self.checked.discard(i)
        self.order = [i for i in self.order if i in self.datasets]
        self._last_checked = None
        self.refresh_tree()
        self.rebuild_frequent()

    # ----------------------------------------------- keyword bubbles (input)
    def on_kw_key(self, event):
        if event.keysym in ("Return", "BackSpace"):
            self.kw_suggest.cancel()
            return
        if "," in self.kw_var.get() or ";" in self.kw_var.get():
            self.commit_entry()
            self.kw_suggest.cancel()
        else:
            self.kw_suggest.schedule(self.kw_var.get())

    def on_kw_backspace(self, _event):
        if not self.kw_var.get() and self.input_kws:
            self.input_kws.pop()
            self.refresh_input_chips()

    def commit_entry(self):
        new = parse_keywords(self.kw_var.get())
        self.kw_var.set("")
        known = {k.casefold() for k in self.input_kws}
        changed = False
        for kw in new:
            if kw.casefold() not in known:
                self.input_kws.append(kw)
                known.add(kw.casefold())
                changed = True
        if changed:
            self.refresh_input_chips()

    def clear_input(self):
        self.kw_var.set("")
        self.input_kws = []
        self.refresh_input_chips()

    def refresh_input_chips(self):
        self.flow_input.set_chips(
            [{"text": kw, "kind": "kw", "icon": "×", "key": kw} for kw in self.input_kws])

    def on_input_chip(self, chip):
        self.input_kws = [k for k in self.input_kws if k != chip["key"]]
        self.refresh_input_chips()

    def on_pop_chip(self, chip):
        if chip["key"].casefold() not in {k.casefold() for k in self.input_kws}:
            self.input_kws.append(chip["key"])
            self.refresh_input_chips()

    # ------------------------------------- bubbles for ticked datasets' tags
    def on_targets_changed(self):
        ids = self.target_ids()
        n = len(ids)
        if self.checked:
            self.sel_label.configure(text=f"{n} dataset(s) ticked")
        elif n:
            self.sel_label.configure(text=f"{n} dataset(s) highlighted  (tick boxes to select)")
        else:
            self.sel_label.configure(text="No datasets ticked")

        counter, display = Counter(), {}
        staged_rm, staged_add, add_display = Counter(), Counter(), {}
        for i in ids:
            rem_keys = {t.casefold() for t in self.removals.get(i, [])}
            for t in self.datasets[i]["tags"]:
                k = t.casefold()
                counter[k] += 1
                display.setdefault(k, t)
                if k in rem_keys:
                    staged_rm[k] += 1
            for t in self.pending.get(i, []):
                k = t.casefold()
                staged_add[k] += 1
                add_display.setdefault(k, t)

        chips = []
        for k, cnt in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])):
            label = display[k] + (f"  {cnt}/{n}" if n > 1 else "")
            if staged_rm[k]:
                if n > 1 and staged_rm[k] < cnt:
                    label += f"  ({MINUS}{staged_rm[k]})"
                chips.append({"text": label, "kind": "remove", "icon": "↺",
                              "action": "toggle_remove", "key": k})
            else:
                chips.append({"text": label, "kind": "existing", "icon": "×",
                              "action": "toggle_remove", "key": k})
        for k, cnt in sorted(staged_add.items(), key=lambda kv: (-kv[1], kv[0])):
            label = "+ " + add_display[k] + (f"  {cnt}/{n}" if n > 1 else "")
            chips.append({"text": label, "kind": "add", "icon": "×",
                          "action": "unstage_add", "key": k})
        empty = ("Tick datasets in the table to see their tags here." if not ids
                 else "The ticked datasets have no tags.")
        self.flow_tags.set_chips(chips, empty_text=empty)

    def on_tag_chip(self, chip):
        ids = self.target_ids()
        key = chip["key"]
        if chip["action"] == "unstage_add":
            self.unstage_add(ids, key)
        else:
            have = [i for i in ids
                    if key in {t.casefold() for t in self.datasets[i]["tags"]}]
            all_staged = bool(have) and all(
                key in {t.casefold() for t in self.removals.get(i, [])} for i in have)
            if all_staged:
                self.unstage_removal(have, key)
            else:
                self.stage_removal(have, [key])
        self.refresh_tree()

    # --------------------------------------------------------------- staging
    def stage(self, ids, keywords):
        # Stage keywords to ADD; returns the number of assignments changed.
        count = 0
        for ds_id in ids:
            ds = self.datasets.get(ds_id)
            if not ds:
                continue
            # Adding a tag that is staged for removal just cancels the removal.
            rem = self.removals.get(ds_id, [])
            rem_keys = {t.casefold() for t in rem}
            rest = []
            for kw in keywords:
                key = kw.strip().casefold()
                if key in rem_keys:
                    rem[:] = [t for t in rem if t.casefold() != key]
                    rem_keys.discard(key)
                    count += 1
                else:
                    rest.append(kw)
            if ds_id in self.removals and not self.removals[ds_id]:
                del self.removals[ds_id]
            already = ds["tags"] + self.pending.get(ds_id, [])
            _, added = merge_tags(already, rest)
            if added:
                self.pending.setdefault(ds_id, []).extend(added)
                count += len(added)
        return count

    def stage_removal(self, ids, keywords):
        # Stage keywords to REMOVE; datasets lacking a keyword are skipped.
        count = 0
        for ds_id in ids:
            ds = self.datasets.get(ds_id)
            if not ds:
                continue
            existing = {t.casefold(): t for t in ds["tags"]}
            staged = {t.casefold() for t in self.removals.get(ds_id, [])}
            for kw in keywords:
                key = kw.strip().casefold()
                if not key:
                    continue
                pend = self.pending.get(ds_id, [])
                if any(p.casefold() == key for p in pend):  # cancel a staged addition
                    pend[:] = [p for p in pend if p.casefold() != key]
                    if not pend:
                        self.pending.pop(ds_id, None)
                    count += 1
                if key in existing and key not in staged:
                    self.removals.setdefault(ds_id, []).append(existing[key])
                    staged.add(key)
                    count += 1
        return count

    def unstage_add(self, ids, key):
        for i in ids:
            if i in self.pending:
                self.pending[i] = [t for t in self.pending[i] if t.casefold() != key]
                if not self.pending[i]:
                    del self.pending[i]

    def unstage_removal(self, ids, key):
        for i in ids:
            if i in self.removals:
                self.removals[i] = [t for t in self.removals[i] if t.casefold() != key]
                if not self.removals[i]:
                    del self.removals[i]

    def _targets_and_keywords(self):
        self.commit_entry()
        ids = self.target_ids()
        if not ids:
            messagebox.showinfo("Nothing ticked", "Tick at least one dataset first.")
            return None, None
        if not self.input_kws:
            messagebox.showinfo("No keywords",
                                "Type at least one keyword (Enter or comma makes a bubble).")
            return None, None
        return ids, list(self.input_kws)

    def stage_add_clicked(self):
        ids, kws = self._targets_and_keywords()
        if ids is None:
            return
        n = self.stage(ids, kws)
        self.refresh_tree()
        self.set_status(f"Staged {n} addition(s) for {len(ids)} dataset(s) – shown in green. "
                        f"Nothing uploaded yet.")

    def stage_remove_clicked(self):
        ids, kws = self._targets_and_keywords()
        if ids is None:
            return
        n = self.stage_removal(ids, kws)
        self.refresh_tree()
        self.set_status(f"Staged {n} removal(s) across {len(ids)} dataset(s) – shown in red "
                        f"(datasets without the keyword are skipped). Nothing uploaded yet.")

    def unstage_selected(self):
        for ds_id in self.target_ids():
            self.pending.pop(ds_id, None)
            self.removals.pop(ds_id, None)
        self.refresh_tree()

    def clear_all_staged(self):
        if (self.pending or self.removals or self.meta_staged) and messagebox.askyesno(
                "Clear", "Discard all staged changes?"):
            self.pending.clear()
            self.removals.clear()
            self.meta_staged.clear()
            self.refresh_tree()

    # ------------------------------------------------------------ CSV import
    def import_csv(self):
        path = filedialog.askopenfilename(
            title="Select CSV (ID|keyword – prefix a keyword with - to remove it)",
            filetypes=[("CSV / text", "*.csv *.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh, delimiter="|")
                if not reader.fieldnames or not {"ID", "keyword"} <= set(reader.fieldnames):
                    messagebox.showerror("Invalid CSV", "The file needs the header:  ID|keyword")
                    return
                rows = [(clean(r["ID"]), parse_keywords(r.get("keyword") or ""))
                        for r in reader if clean(r.get("ID"))]
        except OSError as exc:
            messagebox.showerror("Cannot read file", str(exc))
            return

        missing = [i for i, _ in rows if i not in self.datasets]
        client = self.api()

        def work():
            fetched = []
            for n, ds_id in enumerate(dict.fromkeys(missing), start=1):
                self.set_status(f"Fetching unknown dataset {ds_id} ({n})…")
                try:
                    fetched.append(client.get_dataset(ds_id))
                except ApiError as exc:
                    self.log(f"CSV: dataset {ds_id} not found ({exc.status}).")

            def apply():
                for ds in fetched:
                    self._store_dataset(ds)
                total = 0
                for i, kws in rows:
                    adds = [k for k in kws if not k.startswith("-")]
                    rems = [k[1:].strip() for k in kws if k.startswith("-") and k[1:].strip()]
                    total += self.stage([i], adds) + self.stage_removal([i], rems)
                self.refresh_tree()
                self.rebuild_frequent()
                self.log(f"CSV import: staged {total} change(s) from {len(rows)} row(s).")
                self.set_status("CSV staged – review, then upload.")
            self.ui(apply)

        self.run_in_thread(work)

    # ======================================================== METADATA TAB
    def _build_metadata_tab(self):
        pad = {"padx": 6, "pady": 3}
        tab = self.tab_meta

        picker = ttk.LabelFrame(tab, text="A · Dataset  (the ticked datasets of the Keyword editor are the targets)")
        picker.pack(fill="x", padx=6, pady=(8, 4))
        picker.columnconfigure(1, weight=1)
        ttk.Label(picker, text="Load into form:").grid(row=0, column=0, sticky="w", **pad)
        self.m_ds_combo = ttk.Combobox(picker, textvariable=self.m_ds, state="readonly")
        self.m_ds_combo.grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(picker, text="Load", command=self.meta_load_selected).grid(
            row=0, column=2, **pad)
        self.meta_info = ttk.Label(picker, text="", style="Muted.TLabel")
        self.meta_info.grid(row=1, column=0, columnspan=3, sticky="w", **pad)

        form = ttk.LabelFrame(tab, text="B · Metadata  (empty fields are left unchanged; "
                                        "license / frequency lists come from the API)")
        form.pack(fill="both", expand=True, padx=6, pady=4)
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)

        ttk.Label(form, text="Title:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.m_title).grid(row=0, column=1, columnspan=3, sticky="ew", **pad)
        ttk.Label(form, text="Acronym:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.m_acronym).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Label(form, text="License:").grid(row=1, column=2, sticky="w", **pad)
        self.m_license_combo = ttk.Combobox(form, textvariable=self.m_license,
                                            values=self._license_choices(), state="readonly")
        self.m_license_combo.grid(row=1, column=3, sticky="ew", **pad)
        ttk.Label(form, text="Update frequency:").grid(row=2, column=0, sticky="w", **pad)
        self.m_freq_combo = ttk.Combobox(form, textvariable=self.m_frequency,
                                         values=self._frequency_choices(), state="readonly")
        self.m_freq_combo.grid(row=2, column=1, sticky="ew", **pad)
        ttk.Label(form, text="Frequency date:").grid(row=2, column=2, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.m_freq_date).grid(row=2, column=3, sticky="ew", **pad)
        ttk.Checkbutton(form, text="Private / draft", variable=self.m_private).grid(
            row=3, column=0, columnspan=2, sticky="w", **pad)

        ttk.Label(form, text="Description:").grid(row=4, column=0, sticky="nw", **pad)
        self.m_desc = tk.Text(form, height=5, wrap="word", relief="flat",
                              highlightthickness=1, bd=0)
        self.m_desc.grid(row=4, column=1, columnspan=3, sticky="nsew", **pad)
        form.rowconfigure(4, weight=1)

        ttk.Label(form, text="Spatial zones:").grid(row=5, column=0, sticky="w", **pad)
        zrow = ttk.Frame(form)
        zrow.grid(row=5, column=1, columnspan=2, sticky="ew", **pad)
        zrow.columnconfigure(0, weight=1)
        ttk.Entry(zrow, textvariable=self.m_zones).grid(row=0, column=0, sticky="ew")
        ttk.Button(zrow, text="Search zones…", command=self.meta_zone_dialog).grid(
            row=0, column=1, padx=(6, 0))
        ttk.Label(form, text="(comma-separated zone ids, e.g. country:lu, lu:commune:0304)",
                  style="Muted.TLabel").grid(row=5, column=3, sticky="w", **pad)
        ttk.Label(form, text="Granularity:").grid(row=6, column=0, sticky="w", **pad)
        self.m_gran_combo = ttk.Combobox(form, textvariable=self.m_granularity,
                                         values=COMMON_GRANULARITIES)
        self.m_gran_combo.grid(row=6, column=1, sticky="ew", **pad)

        ttk.Label(form, text="Temporal coverage:").grid(row=7, column=0, sticky="w", **pad)
        trow = ttk.Frame(form)
        trow.grid(row=7, column=1, columnspan=3, sticky="ew", **pad)
        ttk.Label(trow, text="start").pack(side="left")
        ttk.Entry(trow, textvariable=self.m_temp_start, width=14).pack(side="left", padx=4)
        ttk.Label(trow, text="end").pack(side="left", padx=(10, 0))
        ttk.Entry(trow, textvariable=self.m_temp_end, width=14).pack(side="left", padx=4)
        ttk.Label(trow, text="(YYYY-MM-DD)", style="Muted.TLabel").pack(side="left", padx=6)

        ttk.Label(form, text="Contact point:").grid(row=8, column=0, sticky="w", **pad)
        crow = ttk.Frame(form)
        crow.grid(row=8, column=1, columnspan=3, sticky="ew", **pad)
        ttk.Label(crow, text="name").pack(side="left")
        ttk.Entry(crow, textvariable=self.m_cp_name, width=24).pack(side="left", padx=4)
        ttk.Label(crow, text="email").pack(side="left", padx=(10, 0))
        ttk.Entry(crow, textvariable=self.m_cp_email, width=28).pack(side="left", padx=4)

        actions = ttk.Frame(tab)
        actions.pack(fill="x", padx=6, pady=4)
        ttk.Button(actions, text="Stage for ticked datasets",
                   style="Add.TButton", command=self.meta_stage).pack(side="left")
        ttk.Button(actions, text="Clear staged metadata",
                   command=self.meta_clear_staged).pack(side="left", padx=6)
        self.meta_summary = ttk.Label(actions, text="No staged metadata changes.",
                                      style="Muted.TLabel")
        self.meta_summary.pack(side="left", padx=10)

        bottom = ttk.LabelFrame(tab, text="C · Upload metadata changes")
        bottom.pack(fill="x", padx=6, pady=(2, 6))
        line = ttk.Frame(bottom)
        line.pack(fill="x", padx=4, pady=4)
        self.btn_meta_upload = ttk.Button(line, text="Upload staged metadata",
                                          style="Accent.TButton", command=self.upload_metadata)
        self.btn_meta_upload.pack(side="right")
        self.meta_progress = ttk.Progressbar(line, length=220, mode="determinate")
        self.meta_progress.pack(side="right", padx=10)
        ttk.Label(line, text="Changes are validated against the API vocabularies "
                             "(licenses, frequencies, zone ids) before they are staged."
                  ).pack(side="left", padx=6)

    def refresh_meta_ds_list(self):
        if not hasattr(self, "m_ds_combo"):
            return
        choices = [f"{self.datasets[i]['title'] or i}  [{i}]" for i in self.order]
        self.m_ds_combo.configure(values=choices)

    def _meta_ds_id_from_combo(self):
        text = self.m_ds.get()
        m = re.search(r"\[([^\]]+)\]\s*$", text)
        return m.group(1) if m else extract_dataset_ref(text)

    def meta_load_selected(self):
        ds_id = self._meta_ds_id_from_combo()
        if not ds_id:
            messagebox.showinfo("No dataset", "Pick a dataset in the list first.")
            return
        client = self.api()

        def work():
            self.set_status(f"Fetching dataset {ds_id}…")
            try:
                ds = client.get_dataset(ds_id)
            except ApiError as exc:
                self.log(f"ERROR fetching {ds_id}: {exc.status} {exc.body[:200]}")
                return

            def apply():
                self.meta_loaded = ds
                self._meta_fill_form(ds)
                self.meta_info.configure(
                    text=f"Loaded “{ds.get('title', '')}” – license={ds.get('license')}, "
                         f"frequency={ds.get('frequency')}, tags={len(normalise_tags(ds.get('tags')))}")
                self.set_status("Dataset loaded into the metadata form.")
            self.ui(apply)

        self.run_in_thread(work)

    def _meta_fill_form(self, ds):
        spatial = ds.get("spatial") or {}
        tc = ds.get("temporal_coverage") or {}
        cp = ds.get("contact_point") or {}
        self.m_title.set(ds.get("title") or "")
        self.m_acronym.set(ds.get("acronym") or "")
        self.m_desc.delete("1.0", "end")
        self.m_desc.insert("1.0", ds.get("description") or "")
        self.m_license.set(self._choice_for_id(self._license_choices(), ds.get("license")))
        self.m_frequency.set(self._choice_for_id(self._frequency_choices(), ds.get("frequency")))
        self.m_freq_date.set((ds.get("frequency_date") or "")[:10])
        self.m_private.set(bool(ds.get("private")))
        self.m_zones.set(", ".join(spatial.get("zones") or []))
        self.m_granularity.set(spatial.get("granularity") or "")
        self.m_temp_start.set((tc.get("start") or "")[:10])
        self.m_temp_end.set((tc.get("end") or "")[:10])
        self.m_cp_name.set(cp.get("name") or "")
        self.m_cp_email.set(cp.get("email") or "")

    @staticmethod
    def _choice_for_id(choices, value):
        """Map an API id ('cc-zero') to its combobox label ('cc-zero – …')."""
        if not value:
            return ""
        for c in choices:
            if c == value or c.startswith(value + " "):
                return c
        return value

    def meta_zone_dialog(self):
        """Zone picker fed by GET /spatial/zones/suggest/ (runs in a thread)."""
        dlg = tk.Toplevel(self)
        dlg.title("Search spatial zones – data.public.lu")
        dlg.geometry("520x360")
        dlg.transient(self)
        var = tk.StringVar()
        entry = ttk.Entry(dlg, textvariable=var)
        entry.pack(fill="x", padx=8, pady=8)
        entry.focus_set()
        lb = tk.Listbox(dlg, exportselection=False)
        lb.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        items = []

        def fetch(_e=None):
            nonlocal items
            q = var.get().strip()
            if len(q) < 2:
                return
            lb.delete(0, "end")
            lb.insert("end", "…")

            def work():
                try:
                    found = self.api().suggest_zones(q)
                except ApiError as exc:
                    found = []
                    self.log(f"Zone suggest failed: {exc}")
                self.ui(lambda: show(found))

            def show(found):
                nonlocal items
                items = found
                lb.delete(0, "end")
                for z in found:
                    lb.insert("end", f"{z.get('id')}  –  {z.get('name')} ({z.get('level')})")

            self.run_in_thread(work) if not self.busy else threading.Thread(
                target=work, daemon=True).start()

        def add(_e=None):
            sel = lb.curselection()
            if not sel or not items:
                return
            zid = items[sel[0]]["id"]
            current = [z.strip() for z in self.m_zones.get().split(",") if z.strip()]
            if zid not in current:
                current.append(zid)
                self.m_zones.set(", ".join(current))
                if not self.m_granularity.get().strip():
                    self.m_granularity.set(items[sel[0]].get("level") or "")
            dlg.destroy()

        entry.bind("<KeyRelease>", fetch)
        lb.bind("<Double-1>", add)
        lb.bind("<Return>", add)
        ttk.Button(dlg, text="Add zone", command=add).pack(pady=(0, 8))

    def _meta_collect_changes(self):
        """Diff the form against the loaded dataset; return the changes dict."""
        loaded = self.meta_loaded or {}
        changes = {}
        if self.m_title.get().strip() != (loaded.get("title") or ""):
            changes["title"] = self.m_title.get().strip()
        if self.m_acronym.get().strip() != (loaded.get("acronym") or ""):
            changes["acronym"] = self.m_acronym.get().strip()
        desc = self.m_desc.get("1.0", "end").strip()
        if desc != (loaded.get("description") or "").strip():
            changes["description"] = desc
        lic = self.m_license.get().split(" ")[0].strip()
        if lic != (loaded.get("license") or ""):
            changes["license"] = lic
        freq = self.m_frequency.get().split(" ")[0].strip()
        if freq != (loaded.get("frequency") or ""):
            changes["frequency"] = freq
        fdate = self.m_freq_date.get().strip()
        if fdate != ((loaded.get("frequency_date") or "")[:10]):
            changes["frequency_date"] = fdate
        if bool(self.m_private.get()) != bool(loaded.get("private")):
            changes["private"] = bool(self.m_private.get())
        spatial = loaded.get("spatial") or {}
        zones = [z.strip() for z in self.m_zones.get().split(",") if z.strip()]
        gran = self.m_granularity.get().strip()
        if zones != list(spatial.get("zones") or []) or gran != (spatial.get("granularity") or ""):
            changes["spatial"] = {"zones": zones, "granularity": gran,
                                  "geom": spatial.get("geom")}
        tc = loaded.get("temporal_coverage") or {}
        start, end = self.m_temp_start.get().strip(), self.m_temp_end.get().strip()
        if start != ((tc.get("start") or "")[:10]) or end != ((tc.get("end") or "")[:10]):
            changes["temporal_coverage"] = {"start": start, "end": end}
        cp = loaded.get("contact_point") or {}
        name, email = self.m_cp_name.get().strip(), self.m_cp_email.get().strip()
        if name != (cp.get("name") or "") or email != (cp.get("email") or ""):
            changes["contact_point"] = {"name": name, "email": email}
        return changes

    def meta_stage(self):
        ids = self.target_ids()
        if not ids:
            messagebox.showinfo("Nothing ticked",
                                "Tick the target datasets in the Keyword editor first.")
            return
        changes = self._meta_collect_changes()
        if not changes:
            messagebox.showinfo("No changes", "The form matches the loaded dataset – nothing to stage.")
            return
        try:
            payload = self.api().build_dataset_payload(changes)
        except (ApiError, ValueError) as exc:
            messagebox.showerror("Validation failed (API vocabularies)", str(exc))
            return
        for ds_id in ids:
            self.meta_staged[ds_id] = payload
        self.refresh_tree()
        self.meta_summary.configure(
            text=f"{len(ids)} dataset(s) staged: {', '.join(sorted(payload))}")
        self.set_status(f"Staged metadata changes ({', '.join(sorted(payload))}) for "
                        f"{len(ids)} dataset(s) – nothing uploaded yet.")

    def meta_clear_staged(self):
        if self.meta_staged and messagebox.askyesno(
                "Clear", "Discard all staged metadata changes?"):
            self.meta_staged.clear()
            self.refresh_tree()
            self.meta_summary.configure(text="No staged metadata changes.")

    def upload_metadata(self):
        if not self.meta_staged:
            messagebox.showinfo("Nothing to upload", "No staged metadata changes.")
            return
        if not self.require_key():
            return
        jobs = {i: dict(p) for i, p in self.meta_staged.items()}
        if not messagebox.askyesno(
                "Confirm upload",
                f"Write metadata changes to {len(jobs)} dataset(s) on data.public.lu?\n\n"
                + "\n".join(f"  {i}: {', '.join(sorted(p))}" for i, p in list(jobs.items())[:10])
                + ("\n  …" if len(jobs) > 10 else "")):
            return
        client = self.api()

        def work():
            ok = failed = 0
            self.ui(lambda: self.meta_progress.configure(maximum=len(jobs), value=0))
            for i, (ds_id, payload) in enumerate(jobs.items(), start=1):
                title = self.datasets.get(ds_id, {}).get("title", ds_id)
                self.set_status(f"Updating {i}/{len(jobs)}: {title}")
                try:
                    client.update_dataset(ds_id, payload)
                    ok += 1
                    self.log(f"OK {ds_id} ({title}): updated {', '.join(sorted(payload))}")
                except ApiError as exc:
                    failed += 1
                    self.log(f"FAILED {ds_id} ({title}): {exc.status} {exc.body[:300]}")
                finally:
                    self.ui(lambda v=i: self.meta_progress.configure(value=v))
                    time.sleep(0.3)
            self.ui(lambda: self.meta_staged.clear())
            summary = f"Metadata upload finished – updated: {ok}, failed: {failed}"
            self.log(summary)
            self.set_status(summary)
            self.ui(self.refresh_tree)

        self.run_in_thread(work)

    # ======================================================== NEW DATASET TAB
    def _build_new_tab(self):
        pad = {"padx": 6, "pady": 3}
        tab = self.tab_new

        form = ttk.LabelFrame(tab, text="A · New dataset  (license / frequency / tags are "
                                        "validated against the data.public.lu API)")
        form.pack(fill="x", padx=6, pady=(8, 4))
        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)

        ttk.Label(form, text="Title *:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.n_title).grid(row=0, column=1, columnspan=3, sticky="ew", **pad)
        ttk.Label(form, text="Acronym:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.n_acronym).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Label(form, text="License:").grid(row=1, column=2, sticky="w", **pad)
        self.n_license_combo = ttk.Combobox(form, textvariable=self.n_license,
                                            values=self._license_choices(), state="readonly")
        self.n_license_combo.grid(row=1, column=3, sticky="ew", **pad)
        ttk.Label(form, text="Frequency:").grid(row=2, column=0, sticky="w", **pad)
        self.n_freq_combo = ttk.Combobox(form, textvariable=self.n_frequency,
                                         values=self._frequency_choices(), state="readonly")
        self.n_freq_combo.grid(row=2, column=1, sticky="ew", **pad)
        ttk.Checkbutton(form, text="Create as private / draft", variable=self.n_private).grid(
            row=2, column=2, columnspan=2, sticky="w", **pad)
        ttk.Label(form, text="Tags:").grid(row=3, column=0, sticky="w", **pad)
        self.n_tags_entry = ttk.Entry(form, textvariable=self.n_tags)
        self.n_tags_entry.grid(row=3, column=1, columnspan=3, sticky="ew", **pad)
        self.n_tags_suggest = SuggestPopup(self, self.n_tags_entry,
                                           lambda q: self.api().suggest_tags(q))
        self.n_tags_entry.bind("<KeyRelease>",
                               lambda _e: self.n_tags_suggest.schedule(self.n_tags.get()))
        ttk.Label(form, text="(comma-separated; autocomplete uses GET /tags/suggest/)",
                  style="Muted.TLabel").grid(row=4, column=1, columnspan=3, sticky="w")
        ttk.Label(form, text="Description:").grid(row=5, column=0, sticky="nw", **pad)
        self.n_desc = tk.Text(form, height=5, wrap="word", relief="flat",
                              highlightthickness=1, bd=0)
        self.n_desc.grid(row=5, column=1, columnspan=3, sticky="nsew", **pad)
        form.rowconfigure(5, weight=1)

        btns = ttk.Frame(form)
        btns.grid(row=6, column=0, columnspan=4, sticky="ew", **pad)
        ttk.Button(btns, text="+  Add to creation queue", style="Add.TButton",
                   command=self.create_add_form).pack(side="left")
        ttk.Button(btns, text="Clear form", command=self.create_clear_form).pack(side="left", padx=6)
        ttk.Button(btns, text="Import Excel / CSV…", command=self.create_import_table).pack(
            side="right")
        ttk.Button(btns, text="Save template…", command=self.create_save_template).pack(
            side="right", padx=6)

        qf = ttk.LabelFrame(tab, text="B · Creation queue  (datasets are created with "
                                      "POST /datasets/ under the organisation above)")
        qf.pack(fill="both", expand=True, padx=6, pady=4)
        qbar = ttk.Frame(qf)
        qbar.pack(fill="x", padx=4, pady=4)
        ttk.Button(qbar, text="Remove selected",
                   command=self.create_remove_selected).pack(side="left")
        ttk.Button(qbar, text="Clear queue", command=self.create_clear_queue).pack(side="left", padx=6)
        self.create_summary = ttk.Label(qbar, text="Queue is empty.")
        self.create_summary.pack(side="left", padx=10)
        self.btn_create = ttk.Button(qbar, text="Create datasets", style="Accent.TButton",
                                     command=self.create_upload)
        self.btn_create.pack(side="right")
        self.create_progress = ttk.Progressbar(qbar, length=200, mode="determinate")
        self.create_progress.pack(side="right", padx=10)

        ccols = ("status", "title", "license", "frequency", "tags", "message")
        self.create_tree = ttk.Treeview(qf, columns=ccols, show="headings", height=8)
        c_base = {"status": 90, "title": 320, "license": 120, "frequency": 110,
                  "tags": 260, "message": 300}
        c_head = {"status": "Status", "title": "Title", "license": "License",
                  "frequency": "Frequency", "tags": "Tags", "message": "Info"}
        for col in ccols:
            self.create_tree.heading(col, text=c_head[col])
            self.create_tree.column(col, width=c_base[col], anchor="w")
        self.col_bases.append((self.create_tree, c_base))
        cvsb = ttk.Scrollbar(qf, orient="vertical", command=self.create_tree.yview)
        self.create_tree.configure(yscrollcommand=cvsb.set)
        cvsb.pack(side="right", fill="y")
        self.create_tree.pack(fill="both", expand=True)
        self.create_tree.bind("<Delete>", lambda _e: self.create_remove_selected())

    def _create_item_from_fields(self, title, description, acronym, license, frequency,
                                 tags_text, private):
        """Validate one new-dataset row against the API and return a queue item."""
        self._uid += 1
        item = {"uid": self._uid, "status": "queued", "message": "",
                "title": clean(title), "description": clean(description),
                "acronym": clean(acronym), "license": clean(license),
                "frequency": clean(frequency), "tags": parse_keywords(tags_text),
                "private": bool(private)}
        errs = []
        if not item["title"]:
            errs.append("title is required")
        client = self.api()
        lic = item["license"].split(" ")[0]
        err = client.validate_license(lic)
        if err:
            errs.append(err)
        else:
            item["license"] = lic
        freq = item["frequency"].split(" ")[0]
        err = client.validate_frequency(freq)
        if err:
            errs.append(err)
        else:
            item["frequency"] = freq
        if errs:
            item["status"] = "invalid"
            item["message"] = "; ".join(errs)
        return item

    def create_add_form(self):
        item = self._create_item_from_fields(
            self.n_title.get(), self.n_desc.get("1.0", "end"),
            self.n_acronym.get(), self.n_license.get(), self.n_frequency.get(),
            self.n_tags.get(), self.n_private.get())
        self.create_queue.append(item)
        self.refresh_create_queue()
        if item["status"] == "invalid":
            messagebox.showwarning("Row added but invalid", item["message"])
        self.create_clear_form()

    def create_clear_form(self):
        self.n_title.set("")
        self.n_acronym.set("")
        self.n_license.set("")
        self.n_frequency.set("")
        self.n_tags.set("")
        self.n_private.set(False)
        self.n_desc.delete("1.0", "end")

    CREATE_COLUMNS = ["dataset_title", "dataset_description", "license", "tags"]
    CREATE_OPTIONAL = ["acronym", "frequency", "private"]

    def create_import_table(self):
        path = filedialog.askopenfilename(
            title="Select input table (columns: dataset_title, dataset_description, "
                  "license, tags, [acronym, frequency, private])",
            filetypes=[("CSV and Excel files", "*.csv *.xlsx *.xls"),
                       ("All files", "*.*")])
        if not path:
            return
        try:
            headers, rows = read_input_table(path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Cannot read table", str(exc))
            return
        missing = [c for c in self.CREATE_COLUMNS if c not in headers]
        if missing:
            messagebox.showerror(
                "Missing columns",
                "The table needs at least:\n\n"
                + "\n".join(f"- {c}" for c in self.CREATE_COLUMNS)
                + "\n\nOptional: " + ", ".join(self.CREATE_OPTIONAL))
            return
        added = invalid = 0
        for r in rows:
            priv = clean(r.get("private")).lower() in ("1", "true", "yes", "oui", "x")
            item = self._create_item_from_fields(
                r.get("dataset_title"), r.get("dataset_description"), r.get("acronym"),
                r.get("license"), r.get("frequency"), r.get("tags"), priv)
            self.create_queue.append(item)
            added += 1
            invalid += item["status"] == "invalid"
        self.refresh_create_queue()
        msg = f"Imported {added} row(s) from {Path(path).name}"
        if invalid:
            msg += f" – {invalid} invalid (see the Info column)"
        self.log(msg)
        self.set_status(msg)

    def create_save_template(self):
        path = filedialog.asksaveasfilename(
            title="Save template", defaultextension=".csv", initialfile="create_datasets_template.csv",
            filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh)
                writer.writerow(self.CREATE_COLUMNS + self.CREATE_OPTIONAL)
                writer.writerow(["My dataset", "Description (markdown)", "cc-zero",
                                 "tag1, tag2", "", "annual", "false"])
        except OSError as exc:
            messagebox.showerror("Cannot save", str(exc))

    def refresh_create_queue(self):
        if not hasattr(self, "create_tree"):
            return
        self.create_tree.delete(*self.create_tree.get_children())
        tags_map = {"queued": "", "invalid": "q_err", "creating": "q_busy",
                    "done": "q_ok", "error": "q_err"}
        for it in self.create_queue:
            self.create_tree.insert(
                "", "end", iid=str(it["uid"]),
                values=(it["status"], it["title"], it["license"], it["frequency"],
                        ", ".join(it["tags"]), it["message"]),
                tags=(tags_map[it["status"]],) if tags_map[it["status"]] else ())
        counts = Counter(it["status"] for it in self.create_queue)
        if not self.create_queue:
            self.create_summary.configure(text="Queue is empty.")
        else:
            self.create_summary.configure(
                text=f"{len(self.create_queue)} row(s): {counts['queued']} ready, "
                     f"{counts['done']} created, {counts['error']} failed, "
                     f"{counts['invalid']} invalid")

    def create_remove_selected(self):
        if self.busy:
            return
        uids = {int(i) for i in self.create_tree.selection()}
        self.create_queue = [it for it in self.create_queue if it["uid"] not in uids]
        self.refresh_create_queue()

    def create_clear_queue(self):
        if self.busy:
            return
        if self.create_queue and messagebox.askyesno(
                "Clear queue", "Remove all rows from the creation queue?\n\n"
                               "(Nothing is deleted on data.public.lu.)"):
            self.create_queue = []
            self.refresh_create_queue()

    def create_upload(self):
        if self.busy:
            messagebox.showinfo("Busy", "Another operation is still running.")
            return
        if not self.require_key():
            return
        todo = [it for it in self.create_queue if it["status"] in ("queued", "error")]
        invalid = [it for it in self.create_queue if it["status"] == "invalid"]
        if not todo:
            messagebox.showinfo("Nothing to create",
                                "The queue has no valid rows."
                                + (f"\n\nFirst problem: {invalid[0]['message']}" if invalid else ""))
            return
        org = self.org_id.get().strip()
        if not org:
            messagebox.showwarning("Organisation ID missing",
                                   "Enter the organisation ID in the connection bar.")
            return
        if not messagebox.askyesno(
                "Confirm creation",
                f"Create {len(todo)} dataset(s) on data.public.lu under organisation {org}?"
                + (f"\n\n{len(invalid)} invalid row(s) will be skipped." if invalid else "")):
            return
        client = self.api()

        def work():
            try:
                me = client.me()
                owner_id = me.get("id")
            except ApiError as exc:
                self.log(f"Could not read the authenticated user: {exc}")
                owner_id = None
            ok = failed = 0
            n = len(todo)
            self.ui(lambda: self.create_progress.configure(maximum=n, value=0))
            for idx, item in enumerate(todo):
                self.set_status(f"Creating {idx + 1}/{n}: {item['title']}")
                self.ui(lambda it=item: self._set_create_state(it, "creating", ""))
                payload = {"title": item["title"], "description": item["description"],
                           "tags": item["tags"], "private": item["private"],
                           "organization": org}
                if item["acronym"]:
                    payload["acronym"] = item["acronym"]
                if item["license"]:
                    payload["license"] = item["license"]
                if item["frequency"]:
                    payload["frequency"] = item["frequency"]
                if owner_id:
                    payload["owner"] = owner_id
                try:
                    result = client.create_dataset(payload)
                    ok += 1
                    new_id = result.get("id") or result.get("slug", "?")
                    self.log(f"OK created “{item['title']}” -> {new_id}")
                    self.ui(lambda it=item, r=result: self._apply_create_result(it, r))
                except ApiError as exc:
                    failed += 1
                    self.log(f"FAILED “{item['title']}”: {exc.status} {exc.body[:300]}")
                    self.ui(lambda it=item, e=exc: self._set_create_state(
                        it, "error", f"HTTP {e.status}: {e.body[:200]}"))
                finally:
                    self.ui(lambda v=idx + 1: self.create_progress.configure(value=v))
                    time.sleep(0.3)
            summary = f"Creation finished – created: {ok}, failed: {failed}"
            self.log(summary)
            self.set_status(summary)

        self.run_in_thread(work)

    def _set_create_state(self, item, status, message):
        item["status"], item["message"] = status, message
        self.refresh_create_queue()

    def _apply_create_result(self, item, result):
        item["status"] = "done"
        item["message"] = f"id {result.get('id') or result.get('slug', '?')}"
        self._store_dataset(result)
        self.refresh_create_queue()
        self.refresh_tree()
        self.rebuild_frequent()

    # ======================================================== FILE UPLOADER TAB
    def _build_upload_tab(self):
        tab = self.tab_up
        pad = {"padx": 6, "pady": 3}

        folder = ttk.Frame(tab)
        folder.pack(fill="x", padx=6, pady=(8, 2))
        folder.columnconfigure(1, weight=1)
        ttk.Label(folder, text="Data folder (file names of imported tables are looked up here):"
                  ).grid(row=0, column=0, sticky="w")
        ttk.Entry(folder, textvariable=self.data_folder).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(folder, text="Browse…", command=self.browse_data_folder).grid(row=0, column=2)

        # bottom block is packed first so it always keeps its space
        bottom = ttk.LabelFrame(tab, text="D · Upload")
        bottom.pack(fill="x", side="bottom", padx=6, pady=(2, 6))
        line = ttk.Frame(bottom)
        line.pack(fill="x", padx=4, pady=4)
        self.queue_summary = ttk.Label(line, text="Queue is empty.")
        self.queue_summary.pack(side="left")
        self.btn_queue_upload = ttk.Button(line, text="Upload queue", style="Accent.TButton",
                                           command=self.upload_queue)
        self.btn_queue_upload.pack(side="right")
        self.up_progress = ttk.Progressbar(line, length=220, mode="determinate")
        self.up_progress.pack(side="right", padx=10)
        ulog_frame = ttk.Frame(bottom)
        ulog_frame.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        self.ulog_box = tk.Text(ulog_frame, height=6, wrap="word", state="disabled",
                                relief="flat", highlightthickness=1, bd=0)
        usb = ttk.Scrollbar(ulog_frame, orient="vertical", command=self.ulog_box.yview)
        self.ulog_box.configure(yscrollcommand=usb.set)
        self.ulog_box.pack(side="left", fill="both", expand=True)
        usb.pack(side="right", fill="y")

        vpane = ttk.PanedWindow(tab, orient="vertical")
        vpane.pack(fill="both", expand=True, padx=6, pady=4)
        top = ttk.PanedWindow(vpane, orient="horizontal")
        vpane.add(top, weight=3)

        # --- A: dataset picker ---------------------------------------------
        left = ttk.LabelFrame(top, text="A · Pick dataset(s)  (highlight one or more)")
        top.add(left, weight=3)
        bar = ttk.Frame(left)
        bar.pack(fill="x", padx=4, pady=4)
        ttk.Label(bar, text="Filter:").pack(side="left")
        ttk.Entry(bar, textvariable=self.up_filter, width=26).pack(side="left", padx=4)
        ttk.Button(bar, text="Select all shown",
                   command=lambda: self.up_tree.selection_set(self.up_tree.get_children())
                   ).pack(side="left", padx=4)
        self.up_count = ttk.Label(bar, text="", style="Muted.TLabel")
        self.up_count.pack(side="right")
        self.up_tree = ttk.Treeview(left, columns=("title", "id", "res"), show="headings",
                                    selectmode="extended", height=8)
        up_base = {"title": 330, "id": 190, "res": 70}
        for col, text in (("title", "Title"), ("id", "ID"), ("res", "Files")):
            self.up_tree.heading(col, text=text)
            self.up_tree.column(col, width=up_base[col], anchor="w")
        uvsb = ttk.Scrollbar(left, orient="vertical", command=self.up_tree.yview)
        self.up_tree.configure(yscrollcommand=uvsb.set)
        uvsb.pack(side="right", fill="y")
        self.up_tree.pack(fill="both", expand=True)
        self.col_bases.append((self.up_tree, up_base))
        self.up_tree.bind("<<TreeviewSelect>>", lambda _e: self.on_up_select())

        # --- B: add a file / link ------------------------------------------
        right = ttk.LabelFrame(top, text="B · Add a file or link to the queue")
        top.add(right, weight=3)
        right.columnconfigure(1, weight=1)
        right.rowconfigure(7, weight=1)
        self.up_sel_label = ttk.Label(right, text="", font=self.bold_font)
        self.up_sel_label.grid(row=0, column=0, columnspan=2, sticky="w", **pad)
        ops = ttk.Frame(right)
        ops.grid(row=1, column=0, columnspan=2, sticky="w", **pad)
        ttk.Radiobutton(ops, text="Upload a file", value="file_upload", variable=self.f_op,
                        command=self.on_op_changed).pack(side="left")
        ttk.Radiobutton(ops, text="Add a link (URL)", value="add_link", variable=self.f_op,
                        command=self.on_op_changed).pack(side="left", padx=14)

        ttk.Label(right, text="File path:").grid(row=2, column=0, sticky="w", **pad)
        fp = ttk.Frame(right)
        fp.grid(row=2, column=1, sticky="ew", **pad)
        fp.columnconfigure(0, weight=1)
        self.f_path_entry = ttk.Entry(fp, textvariable=self.f_path)
        self.f_path_entry.grid(row=0, column=0, sticky="ew")
        self.f_path_entry.bind("<FocusOut>", lambda _e: self.autofill_from_path())
        self.f_path_entry.bind("<Return>", lambda _e: self.autofill_from_path())
        self.btn_browse_file = ttk.Button(fp, text="Browse…", command=self.browse_upload_file)
        self.btn_browse_file.grid(row=0, column=1, padx=(6, 0))

        ttk.Label(right, text="URL:").grid(row=3, column=0, sticky="w", **pad)
        self.f_url_entry = ttk.Entry(right, textvariable=self.f_url)
        self.f_url_entry.grid(row=3, column=1, sticky="ew", **pad)

        ttk.Label(right, text="Type:").grid(row=4, column=0, sticky="w", **pad)
        self.f_type_combo = ttk.Combobox(right, textvariable=self.f_type,
                                         values=self._type_choices(), state="readonly")
        self.f_type_combo.grid(row=4, column=1, sticky="ew", **pad)
        if not self.f_type.get():
            self.f_type.set(self._type_choices()[0])

        ttk.Label(right, text="Format:").grid(row=5, column=0, sticky="w", **pad)
        self.f_format_combo = ttk.Combobox(right, textvariable=self.f_format,
                                           values=list(SUPPORTED_FORMATS), state="readonly")
        self.f_format_combo.grid(row=5, column=1, sticky="ew", **pad)
        self.f_format_combo.bind("<<ComboboxSelected>>",
                                 lambda _e: setattr(self, "_auto_format", False))

        ttk.Label(right, text="Title:").grid(row=6, column=0, sticky="w", **pad)
        self.f_title_entry = ttk.Entry(right, textvariable=self.f_title)
        self.f_title_entry.grid(row=6, column=1, sticky="ew", **pad)
        self.f_title_entry.bind("<KeyRelease>", self._on_title_key)

        ttk.Label(right, text="Description:").grid(row=7, column=0, sticky="nw", **pad)
        self.f_desc = tk.Text(right, height=4, wrap="word", relief="flat",
                              highlightthickness=1, bd=0)
        self.f_desc.grid(row=7, column=1, sticky="nsew", **pad)

        btns = ttk.Frame(right)
        btns.grid(row=8, column=0, columnspan=2, sticky="ew", **pad)
        self.btn_add_queue = ttk.Button(btns, text="+  Add to queue", style="Add.TButton",
                                        command=self.add_to_queue)
        self.btn_add_queue.pack(side="left")
        ttk.Button(btns, text="Clear form", command=self.clear_form).pack(side="left", padx=8)
        self.edit_label = ttk.Label(right, text="", style="Muted.TLabel")
        self.edit_label.grid(row=9, column=0, columnspan=2, sticky="w", **pad)

        # --- C: queue ------------------------------------------------------
        qf = ttk.LabelFrame(vpane, text="C · Upload queue  (double-click a row to edit it)")
        vpane.add(qf, weight=3)
        qbar = ttk.Frame(qf)
        qbar.pack(fill="x", padx=4, pady=4)
        ttk.Button(qbar, text="Import table (CSV / Excel)…", command=self.import_table
                   ).pack(side="left")
        ttk.Button(qbar, text="Save template…", command=self.save_template
                   ).pack(side="left", padx=6)
        ttk.Button(qbar, text="Clear queue", command=self.clear_queue).pack(side="right")
        ttk.Button(qbar, text="Remove finished", command=self.remove_finished).pack(side="right", padx=6)
        ttk.Button(qbar, text="Remove selected", command=self.remove_selected_queue
                   ).pack(side="right")
        qcols = ("status", "dataset", "operation", "target", "type", "format", "title", "message")
        self.queue_tree = ttk.Treeview(qf, columns=qcols, show="headings",
                                       selectmode="extended", height=6)
        q_base = {"status": 100, "dataset": 220, "operation": 70, "target": 330,
                  "type": 100, "format": 70, "title": 170, "message": 260}
        q_head = {"status": "Status", "dataset": "Dataset", "operation": "Action",
                  "target": "File / URL", "type": "Type", "format": "Format",
                  "title": "Title", "message": "Info"}
        for col in qcols:
            self.queue_tree.heading(col, text=q_head[col])
            self.queue_tree.column(col, width=q_base[col], anchor="w")
        qvsb = ttk.Scrollbar(qf, orient="vertical", command=self.queue_tree.yview)
        qhsb = ttk.Scrollbar(qf, orient="horizontal", command=self.queue_tree.xview)
        self.queue_tree.configure(yscrollcommand=qvsb.set, xscrollcommand=qhsb.set)
        qhsb.pack(side="bottom", fill="x")
        qvsb.pack(side="right", fill="y")
        self.queue_tree.pack(fill="both", expand=True)
        self.col_bases.append((self.queue_tree, q_base))
        self.queue_tree.bind("<Double-1>", self.on_queue_double_click)
        self.queue_tree.bind("<Delete>", lambda _e: self.remove_selected_queue())

        self.on_op_changed()
        self.on_up_select()

    # ------------------------------------------------------------- helpers
    def ulog(self, message):
        def _write():
            self.ulog_box.configure(state="normal")
            self.ulog_box.insert("end", message + "\n")
            self.ulog_box.see("end")
            self.ulog_box.configure(state="disabled")
        self.ui(_write)

    def browse_data_folder(self):
        folder = filedialog.askdirectory(title="Select data folder")
        if folder:
            self.data_folder.set(os.path.normpath(folder))
            self.save_config()

    def refresh_up_tree(self):
        if not hasattr(self, "up_tree"):
            return
        selected = set(self.up_tree.selection())
        self.up_tree.delete(*self.up_tree.get_children())
        needle = self.up_filter.get().strip().casefold()
        shown = 0
        for ds_id in self.order:
            ds = self.datasets[ds_id]
            if needle and needle not in f"{ds['title']} {ds_id}".casefold():
                continue
            self.up_tree.insert("", "end", iid=ds_id,
                                values=(ds["title"], ds_id, ds.get("n_resources", "")))
            shown += 1
        keep = [i for i in selected if self.up_tree.exists(i)]
        if keep:
            self.up_tree.selection_set(keep)
        self.up_count.configure(text=f"{shown} shown · {len(self.order)} loaded")
        self.on_up_select()

    def up_selected_ids(self):
        return [i for i in self.up_tree.selection() if i in self.datasets]

    def on_up_select(self):
        ids = self.up_selected_ids()
        if not ids:
            text = "No dataset selected – pick one in list A"
        elif len(ids) == 1:
            ds = self.datasets[ids[0]]
            text = f"Dataset: {ds['title'] or ids[0]}"
        else:
            text = f"{len(ids)} datasets selected – the entry is added to each"
        self.up_sel_label.configure(text=text)

    # ---------------------------------------------------------------- form
    def on_op_changed(self):
        file_mode = self.f_op.get() == "file_upload"
        self.f_path_entry.configure(state="normal" if file_mode else "disabled")
        self.btn_browse_file.configure(state="normal" if file_mode else "disabled")
        self.f_url_entry.configure(state="disabled" if file_mode else "normal")
        self.f_type_combo.configure(state="readonly")
        values = self._type_choices()
        self.f_type_combo.configure(values=values)
        if file_mode:
            self.f_format_combo.configure(state="readonly")
            if self.f_type.get().split(" ")[0] not in {v.split(" ")[0] for v in values}:
                self.f_type.set(values[0] if values else "")
        else:
            # links: type is selected manually (default "other");
            # the format is locked to "URL" (the platform's link format "url")
            self.f_format_combo.configure(state="disabled")
            self.f_type.set(next((v for v in values if v.split(" ")[0] == LINK_DEFAULT_TYPE),
                                 values[0] if values else ""))
            self.f_format.set("URL")

    def _on_title_key(self, event):
        if event.keysym not in ("Tab", "ISO_Left_Tab", "Shift_L", "Shift_R"):
            self._auto_title = False

    def browse_upload_file(self):
        path = filedialog.askopenfilename(title="Select the file to upload")
        if path:
            self.f_path.set(os.path.normpath(path))
            self.autofill_from_path()

    def autofill_from_path(self):
        raw = self.f_path.get().strip().strip('"')  # tolerate "Copy as path"
        if raw != self.f_path.get():
            self.f_path.set(raw)
        if not raw:
            return
        fp = Path(raw)
        if self._auto_format or not self.f_format.get():
            fmt, _mime = self.api().format_for_file(raw)
            self.f_format.set(fmt)
            self._auto_format = True
        if (self._auto_title or not self.f_title.get().strip()) and fp.stem:
            self.f_title.set(fp.stem)
            self._auto_title = True

    def clear_form(self):
        self.f_op.set("file_upload")
        for var in (self.f_path, self.f_url, self.f_format, self.f_title):
            var.set("")
        if self.f_type_combo.cget("values"):
            self.f_type.set(self.f_type_combo.cget("values")[0])
        self.f_desc.delete("1.0", "end")
        self._auto_title = self._auto_format = True
        self.edit_uid = None
        self.btn_add_queue.configure(text="+  Add to queue")
        self.edit_label.configure(text="")
        self.on_op_changed()

    def collect_form(self):
        op = self.f_op.get()
        item = {"operation": op, "file_path": "", "url": "", "type": "", "format": "",
                "title": self.f_title.get().strip(),
                "description": self.f_desc.get("1.0", "end").strip()}
        if op == "file_upload":
            item["file_path"] = self.f_path.get().strip().strip('"')
            item["type"] = self.f_type.get().split(" ")[0]
            item["format"] = self.f_format.get().strip().upper()
        else:
            item["url"] = self.f_url.get().strip()
            item["type"] = self.f_type.get().split(" ")[0] or LINK_DEFAULT_TYPE
            item["format"] = "URL"  # locked for links
        return item

    # --------------------------------------------------------------- queue
    def _new_item(self, ds_id, base):
        self._uid += 1
        item = dict(base)
        item.update({"uid": self._uid, "dataset_id": ds_id,
                     "dataset_title": self.datasets.get(ds_id, {}).get("title", ""),
                     "status": "queued", "message": ""})
        return item

    def _validate_op(self, item):
        """Return an error message, or '' if the queue item is valid.
        Uses the API vocabularies: resource types, allowed extensions, formats."""
        if not clean(item.get("dataset_id")):
            return "dataset_id is missing"
        op = clean(item.get("operation"))
        client = self.api()
        if op == "file_upload":
            path = clean(item.get("file_path"))
            if not path:
                return "file_path is missing"
            fp = Path(path)
            if not fp.exists():
                return f"File not found: {fp}"
            if not fp.is_file():
                return f"Not a file: {fp}"
            err = client.validate_resource_type(item.get("type"))
            if err:
                return err
            fmt = clean(item.get("format")).upper()
            if fmt not in SUPPORTED_FORMATS:
                return (f"Unsupported format '{fmt}' (allowed: "
                        f"{', '.join(SUPPORTED_FORMATS)})")
            ext_err = client.validate_extension(path)
            if ext_err:
                return ext_err
        elif op == "add_link":
            if not clean(item.get("url")).startswith(("http://", "https://")):
                return "URL is missing or invalid (must start with http:// or https://)"
            rtype = clean(item.get("type")) or LINK_DEFAULT_TYPE
            known = set(self.vocab["types"])
            if rtype not in known:
                return f"Invalid type '{rtype}' (allowed: {', '.join(sorted(known))})"
            fmt = clean(item.get("format")).upper() or "URL"
            if fmt != "URL":
                return "Links always use the format 'URL' (url) – it cannot be changed"
        else:
            return f"Invalid operation '{op}' (use file_upload or add_link)"
        return ""

    def _check_item(self, item):
        err = self._validate_op(item)
        if err:
            item["status"], item["message"] = "invalid", err
            return
        item["status"], item["message"] = "queued", ""
        if item["operation"] == "file_upload":
            item["type"] = normalise_resource_type(item["type"], self.vocab["types"])
            item["format"] = clean(item["format"]).upper()
            size = os.path.getsize(item["file_path"])
            item["message"] = f"{human_size(size)} · {max(1, math.ceil(size / CHUNK_SIZE))} part(s)"
        else:
            item["type"] = normalise_resource_type(
                clean(item.get("type")) or LINK_DEFAULT_TYPE, self.vocab["types"])
            item["format"] = "URL"  # locked for links

    def add_to_queue(self):
        base = self.collect_form()
        if self.edit_uid is not None:  # saving an edited row
            item = next((it for it in self.queue if it["uid"] == self.edit_uid), None)
            if item:
                item.update(base)
                self._check_item(item)
                if item["status"] == "invalid":
                    messagebox.showwarning("Row saved but invalid", item["message"])
            self.clear_form()
            self.refresh_queue()
            return
        ids = self.up_selected_ids()
        if not ids:
            messagebox.showinfo("No dataset", "Select one or more datasets in list A first.")
            return
        probe = dict(base, dataset_id=ids[0])
        err = self._validate_op(probe)
        if err:
            messagebox.showwarning("Check the form", err)
            return
        for ds_id in ids:
            item = self._new_item(ds_id, base)
            self._check_item(item)
            self.queue.append(item)
        self.refresh_queue()
        self.set_status(f"Added to the queue for {len(ids)} dataset(s). "
                        f"Nothing uploaded yet – press \"Upload queue\".")
        self.clear_form()

    def on_queue_double_click(self, event):
        row = self.queue_tree.identify_row(event.y)
        item = next((it for it in self.queue if str(it["uid"]) == row), None)
        if not item or item["status"] in ("done", "uploading"):
            return
        self.edit_uid = item["uid"]
        self.f_op.set(item["operation"])
        self.on_op_changed()  # sets the mode defaults before the row values are loaded
        self.f_path.set(item["file_path"])
        self.f_url.set(item["url"])
        values = self.f_type_combo.cget("values") or []
        self.f_type.set(next((d for d in values if d.split(" ")[0] == item["type"]),
                             values[0] if values else item["type"]))
        self.f_format.set(item["format"])
        self.f_title.set(item["title"])
        self.f_desc.delete("1.0", "end")
        self.f_desc.insert("1.0", item["description"])
        self._auto_title = self._auto_format = False
        self.btn_add_queue.configure(text="Save changes to row")
        self.edit_label.configure(
            text=f"Editing a queue row (dataset {item['dataset_title'] or item['dataset_id']}). "
                 f"\"Clear form\" cancels.")

    def refresh_queue(self):
        selected = set(self.queue_tree.selection())
        self.queue_tree.delete(*self.queue_tree.get_children())
        tags = {"done": "q_ok", "error": "q_err", "invalid": "q_err", "uploading": "q_busy"}
        for it in self.queue:
            is_file = it["operation"] == "file_upload"
            self.queue_tree.insert(
                "", "end", iid=str(it["uid"]),
                values=(it["status"],
                        it["dataset_title"] or it["dataset_id"],
                        "file" if is_file else "link",
                        it["file_path"] if is_file else it["url"],
                        it["type"], it["format"],
                        it["title"], it["message"]),
                tags=(tags[it["status"]],) if it["status"] in tags else ())
        keep = [i for i in selected if self.queue_tree.exists(i)]
        if keep:
            self.queue_tree.selection_set(keep)
        counts = Counter(it["status"] for it in self.queue)
        if not self.queue:
            self.queue_summary.configure(text="Queue is empty.")
        else:
            self.queue_summary.configure(
                text=f"{len(self.queue)} row(s): {counts['queued']} ready, "
                     f"{counts['done']} done, {counts['error']} failed, "
                     f"{counts['invalid']} invalid")

    def _queue_guard(self):
        if self.busy:
            messagebox.showinfo("Busy", "Wait until the running upload has finished.")
            return False
        return True

    def remove_selected_queue(self):
        if not self._queue_guard():
            return
        uids = {int(i) for i in self.queue_tree.selection()}
        self.queue = [it for it in self.queue if it["uid"] not in uids]
        self.refresh_queue()

    def remove_finished(self):
        if self._queue_guard():
            self.queue = [it for it in self.queue if it["status"] != "done"]
            self.refresh_queue()

    def clear_queue(self):
        if self._queue_guard() and self.queue and messagebox.askyesno(
                "Clear queue", "Remove all rows from the upload queue?\n\n"
                               "(Nothing is deleted on data.public.lu.)"):
            self.queue = []
            self.refresh_queue()

    # --------------------------------------------------- table import / export
    def import_table(self):
        path = filedialog.askopenfilename(
            title="Select input table",
            filetypes=[("CSV and Excel files", "*.csv *.xlsx *.xls"),
                       ("All files", "*.*")])
        if not path:
            return
        try:
            headers, rows = read_input_table(path)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Cannot read table", str(exc))
            return
        required = ["dataset_id", "operation_type"]
        missing = [c for c in required if c not in headers]
        if missing:
            messagebox.showerror(
                "Missing columns",
                "The table needs at least:\n\n" + "\n".join(f"- {c}" for c in missing)
                + "\n\nExpected columns: dataset_id, operation_type, file_path, url, "
                  "type, format, title, description")
            return
        folder = self.data_folder.get().strip()
        added = invalid = 0
        for r in rows:
            op = clean(r.get("operation_type"))
            if op == "file_upload":
                rtype, rfmt = clean(r.get("type")), clean(r.get("format")).upper()
            else:  # add_link: type defaults to "other", format is locked to "URL"
                rtype = clean(r.get("type")) or LINK_DEFAULT_TYPE
                rfmt = "URL"
            base = {
                "operation": op,
                "file_path": (resolve_table_path(r.get("file_path"), folder)
                              if op == "file_upload" else clean(r.get("file_path"))),
                "url": clean(r.get("url")),
                "type": rtype,
                "format": rfmt,
                "title": clean(r.get("title")),
                "description": clean(r.get("description")),
            }
            item = self._new_item(clean(r.get("dataset_id")), base)
            self._check_item(item)
            self.queue.append(item)
            added += 1
            invalid += item["status"] == "invalid"
        self.refresh_queue()
        msg = f"Imported {added} row(s) from {Path(path).name}"
        if invalid:
            msg += f" – {invalid} invalid (see the Info column; double-click a row to fix it)"
        self.ulog(msg)
        self.set_status(msg)

    def save_template(self):
        path = filedialog.asksaveasfilename(
            title="Save template", defaultextension=".csv", initialfile="upload_template.csv",
            filetypes=[("CSV", "*.csv")])
        if not path:
            return
        columns = ["dataset_id", "operation_type", "file_path", "url",
                   "type", "format", "title", "description"]
        examples = [
            ["<dataset id>", "file_upload", "my_data.csv", "", "main", "CSV",
             "My data (2026)", "Short description"],
            ["<dataset id>", "add_link", "", "https://example.org/page", "other", "URL",
             "Project website", "Link to the project"],
        ]
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh)
                writer.writerow(columns)
                writer.writerows(examples)
        except OSError as exc:
            messagebox.showerror("Cannot save", str(exc))

    # -------------------------------------------------------------- upload
    def upload_queue(self):
        if self.busy:
            messagebox.showinfo("Busy", "Another operation is still running.")
            return
        if not self.require_key():
            return
        todo = [it for it in self.queue if it["status"] in ("queued", "error", "invalid")]
        for it in todo:  # re-check: files may have changed since they were queued
            self._check_item(it)
        self.refresh_queue()
        items = [it for it in todo if it["status"] == "queued"]
        invalid = [it for it in todo if it["status"] == "invalid"]
        if not items:
            messagebox.showinfo("Nothing to upload",
                                "The queue has no valid rows to upload."
                                + (f"\n\nFirst problem: {invalid[0]['message']}" if invalid else ""))
            return
        files = [it for it in items if it["operation"] == "file_upload"]
        total = sum(os.path.getsize(it["file_path"]) for it in files)
        msg = (f"Upload to data.public.lu?\n\n"
               f"  {len(files)} file(s), {human_size(total)}\n"
               f"  {len(items) - len(files)} link(s)\n"
               f"  {len({it['dataset_id'] for it in items})} dataset(s)")
        if invalid:
            msg += f"\n\n{len(invalid)} invalid row(s) will be skipped."
        if not messagebox.askyesno("Confirm upload", msg):
            return
        client = self.api()
        n = len(items)
        state = {"idx": 0}
        self.up_progress.configure(value=0)

        def cb(current, total_parts, message):
            frac = (state["idx"] + (current / total_parts if total_parts else 1)) / n
            self.ui(lambda f=frac: self.up_progress.configure(value=min(f, 1) * 100))
            self.ulog(message)

        def work():
            report, ok, failed = [], 0, 0
            for idx, item in enumerate(items):
                state["idx"] = idx
                self.ui(lambda it=item: self._set_item_state(it, "uploading", ""))
                self.set_status(f"Uploading {idx + 1}/{n}…")
                self.ulog(f"[{idx + 1}/{n}] {item['operation']} -> dataset {item['dataset_id']}")
                try:
                    if item["operation"] == "file_upload":
                        resource_id, _data = client.upload_file(
                            item["dataset_id"], item["file_path"], on_progress=cb)
                        client.set_resource_metadata(
                            item["dataset_id"], resource_id, res_type=item["type"],
                            fmt=item["format"], title=item["title"],
                            description=item["description"])
                        result = {"status": "success", "resource_id": resource_id}
                    else:
                        res = client.add_link(item["dataset_id"], item["url"],
                                              title=item["title"],
                                              description=item["description"],
                                              res_type=item.get("type") or LINK_DEFAULT_TYPE,
                                              fmt=item.get("format") or "URL")
                        result = {"status": "success", "resource_id": res.get("id")}
                except ApiError as exc:
                    result = {"status": "error", "error": f"HTTP {exc.status}: {exc.body[:400]}"}
                except Exception as exc:  # noqa: BLE001
                    result = {"status": "error", "error": str(exc)}
                self.ui(lambda it=item, res=result: self._apply_result(it, res))
                if result.get("status") == "success":
                    ok += 1
                    self.ulog(f"    OK – resource {result.get('resource_id', '')}")
                else:
                    failed += 1
                    self.ulog(f"    FAILED – {str(result.get('error', ''))[:400]}")
                report.append({
                    "dataset_id": item["dataset_id"], "operation": item["operation"],
                    "status": result.get("status"), "resource_id": result.get("resource_id", ""),
                    "error": result.get("error", ""),
                    "file_or_url": item["file_path"] or item["url"], "title": item["title"]})
                self.ui(lambda v=(idx + 1) / n * 100: self.up_progress.configure(value=v))
            report_path = self.write_report(report)
            summary = f"Upload finished – succeeded: {ok}, failed: {failed}"
            self.ulog(summary + (f"\nReport: {report_path}" if report_path else ""))
            self.set_status(summary)
            self.ui(lambda: messagebox.showinfo(
                "Upload finished",
                summary + (f"\n\nReport:\n{report_path}" if report_path else "")))

        self.run_in_thread(work)

    def _set_item_state(self, item, status, message):
        item["status"], item["message"] = status, message
        self.refresh_queue()

    def _apply_result(self, item, result):
        if result.get("status") == "success":
            item["status"] = "done"
            item["message"] = f"resource {result.get('resource_id', '')}"
            ds = self.datasets.get(item["dataset_id"])
            if ds and isinstance(ds.get("n_resources"), int):
                ds["n_resources"] += 1
        else:
            item["status"] = "error"
            item["message"] = str(result.get("error", "")).replace("\n", " ")[:300]
        self.refresh_queue()
        self.refresh_up_tree()

    def write_report(self, rows):
        folder = self.data_folder.get().strip()
        base = Path(folder) if folder and os.path.isdir(folder) else Path.home()
        path = base / f"output_report_{datetime.now():%Y%m%d_%H%M%S}.csv"
        fields = ["dataset_id", "operation", "status", "resource_id", "error",
                  "file_or_url", "title"]
        try:
            with path.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            return str(path)
        except OSError as exc:
            self.ulog(f"Could not write report: {exc}")
            return ""


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s: %(message)s")
    KeywordManager().mainloop()
