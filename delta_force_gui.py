#!/usr/bin/env python3
"""
Delta Force Profit Tracker — desktop GUI

    pip install requests Pillow pypresence
    pip install playwright && playwright install chromium   # for browser login
    python delta_force_gui.py

Pillow is optional — without it, operator avatars stay blank.
Playwright is optional — without it, the "Log In (browser)" button errors.
pypresence is optional — without it, the Discord RPC toggle is disabled.

Layout/theme constants and settings persistence live in
delta_force_theme.py; the gradient background, Card, sidebar NavItem, and
a couple of small tk helpers live in delta_force_widgets.py. This file is
just the app itself — the sections, the data plumbing, and the workers.
"""

import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import ttk, messagebox

import delta_force_core as core
import delta_force_native_login_ui as native_ui
import delta_force_community as comm
import delta_force_overlay as overlay_mod
import delta_force_thirdparty as thirdparty_mod
import delta_force_alerts as alerts_mod
import delta_force_startup as startup_mod
import delta_force_singleton as singleton
import delta_force_theme as _theme_module
import delta_force_updater as updater_mod
import delta_force_legal as legal_mod
from delta_force_paths import APP_DATA_DIR, migrate_legacy_file, resource_path
from delta_force_version import APP_VERSION, CHANGELOG, version_tuple
from delta_force_theme import (
    OUTER_PAD_X, COL_GAP, SIDEBAR_W,
    RAIL_W, RAIL_INNER_W, SIDEBAR_INNER_W, AUTO_REFRESH_OPTIONS,
    DEFAULT_AUTO_REFRESH_MINUTES, DEFAULT_SETTINGS,
    load_settings as _load_settings, save_settings as _save_settings,
    safe_int as _safe_int,
)
from delta_force_widgets import (
    _Debouncer, make_sortable, round_rect, GradientFrame, Card, NavItem,
    ToggleSwitch, InfoIcon, icon_badge, status_pill, bind_mousewheel_to_canvas,
    install_mousewheel_routing,
)
import delta_force_themes as themes_mod
import delta_force_accounts as accounts_mod
import delta_force_httplog as httplog
import delta_force_ping as _ping_mod
from delta_force_gui_gamedata import GameDataMixin
THEMES, DEFAULT_THEME = themes_mod.THEMES, themes_mod.DEFAULT_THEME

try:
    from PIL import Image, ImageDraw, ImageTk
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

# Old avatar cache was per-file (many small PNGs), not one migratable
# file, so it isn't worth carrying over — it repopulates itself on next
# fetch either way. Just point it at the stable location going forward.
AVATAR_DIR = APP_DATA_DIR / "avatars"
AVATAR_DIR.mkdir(exist_ok=True)


# =====================================================================
# Main app
# =====================================================================
# Pages that depend on a server-side feature. The server decides who may use
# each one (admin page -> Features); a page here shows a "locked" panel when
# the signed-in account, or a signed-out visitor, can't use its feature.
TAB_FEATURES = {"lookup": "player_lookup", "alerts": "price_alerts",
                "community": "community", "leaderboard": "player_lookup",
                "market": "player_lookup", "weapons": "player_lookup"}
# Admin page -> Features has a "page_<key>" switch for every page (except
# Settings). Off = the page disappears from the menu for everyone. Pages that
# need the gateway start hidden until the app has read the switch, so a build
# never shows an unfinished page by accident.
PAGE_DEFAULT_VISIBLE = {"overview": True, "profile": True, "maps": True, "operators": True,
                        "matches": True, "reds": True, "doors": True, "fishing": True,
                        "community": True, "lookup": True, "alerts": True,
                        "leaderboard": False, "market": False, "weapons": False}
PAGE_TITLES = {"lookup": "Player Lookup", "alerts": "Price Alerts",
               "community": "Community", "leaderboard": "Leaderboard",
               "market": "Market", "weapons": "Weapon Codes"}


class TrackerApp(GameDataMixin):
    # (key, label, icon_key) — icon_key is drawn by delta_force_widgets's
    # _draw_nav_icon, not rendered as a font glyph. See that module's
    # docstring for why.
    NAV_ITEMS = [
        ("overview",  "Overview",  "overview"),
        ("profile",   "Profile",   "profile"),
        ("maps",      "Maps",      "maps"),
        ("operators", "Operators", "profile"),
        ("matches",   "Matches",   "matches"),
        ("reds",      "Reds",      "reds"),
        ("doors",     "Door Codes", "doorcode"),
        ("fishing",   "Fishing",   "fishing"),
        ("community", "Community", "community"),
        ("lookup",    "Player Lookup", "lookup"),
        ("leaderboard", "Leaderboard", "community"),
        ("market",    "Market",    "reds"),
        ("weapons",   "Weapon Codes", "doorcode"),
        ("alerts",    "Price Alerts", "notifications"),
        ("settings",  "Settings",  "settings"),
    ]

    def __init__(self, root):
        self.root = root
        self.root.title(f"Delta Force Profit Tracker v{APP_VERSION}")
        self.root.geometry("1280x820")
        self.root.minsize(1080, 720)
        self._set_window_icon()

        self.msg_queue = queue.Queue()
        self.rows = []
        self.summaries = {}
        self.profile_data = None
        # deltaforceapi.com data for the LINKED user specifically (not
        # Player Lookup's arbitrary-search results) - warmed up once per
        # session as soon as a nickname is known, since that service
        # queues first-time analysis rather than answering instantly
        # (confirmed directly: a player who's never been looked up
        # before doesn't get stats back right away). Warming up early,
        # well before anyone checks the Profile tab, is what makes this
        # reliable for the app's own user even though the same lookup
        # for an unfamiliar teammate/opponent genuinely can't be.
        self._thirdparty_profile_data = None
        self._thirdparty_warmup_started = False
        self._thirdparty_warmup_responded = False
        self._thirdparty_warmup_inflight = False
        self._thirdparty_warmup_attempts = 0     # failed tries so far this backoff
        self._thirdparty_retry_after = None      # pending root.after id, if any
        # Price Alerts: the saved watchlist, plus transient UI/poll state.
        # Loaded here (not in the section builder) because the poll loop
        # runs whether or not that page has ever been opened.
        self._price_alerts = alerts_mod.load_alerts()
        self._alert_selected_item = None     # item dict picked from search results
        self._alert_selected_price = None    # its price_info, once fetched
        self._alert_search_results = {}      # tree iid -> item dict
        self._alert_poll_running = False
        self._alert_poll_after = None
        self._alert_toasts = []              # live toast windows, for stacking
        self.match_busy = False
        self.profile_busy = False
        self.quick_busy = False
        self._login_busy = False
        self._rebuilding = False

        self.active_section = "overview"

        self.matches_page = 0
        self.matches_page_size = 100
        self.matches_sort_key = "date"
        self.matches_sort_reverse = True
        self.operators_sort_key = "net"
        self.operators_sort_reverse = True
        self._highlight_operator = None
        self.maps_sort_key = "net"
        self.maps_sort_reverse = True
        self._highlight_map = None
        self._best_map_name = None
        self._best_op_name = None

        self._avatar_bytes = {}
        self._avatar_cache = {}
        self._avatar_pending = set()
        self._last_avatar_count = -1

        self._item_icon_cache = {}
        self._item_icon_pending = set()
        self._high_value_items = []   # last fetched, from core.recent_high_value_items
        self._weekly_highlights = None  # last fetched, from core.weekly_highlights
        # Door Codes page (never cached on disk: stale codes mislead).
        self._door_codes = []
        self._door_codes_ts = None
        self._door_codes_busy = False
        self._door_codes_error = ""
        # Reds page (collection comes from the cache so it shows offline).
        self._reds = core.reds_collection()
        self._reds_busy = False
        self._reds_error = ""
        self._reds_sort = "value"
        self._reds_icon_labels = {}
        self._reds_search_after = None
        # Fishing page (collection comes from the cache so it shows offline).
        self._fishing = core.parse_fishing(core.load_cache().get("fishing"))
        self._fishing_busy = False
        self._fishing_error = ""
        self._fish_sort = "count"
        self._fish_icon_labels = {}
        self._fish_search_after = None

        self._detail_fetching = set()
        self._detail_windows = {}
        self._player_profile_windows = {}
        self._backfill_stop = False
        self._backfill_active = False

        # --- Community leaderboard state ---
        self._community_busy = False       # link/sync in flight
        self._community_leaderboard = []   # last fetched leaderboard rows
        self._community_status = None      # last fetch_my_status() result
        self.community_period = "all"      # "all" | "daily" - which board is showing
        self._community_meta = {}          # period/day/resets_at from the server
        self._last_auto_sync = datetime.min
        self._staged_update = None          # (version, staged_path) once downloaded+verified
        self._match_history_notice_checked = False
        self._update_download_busy = False
        self.community_sort_key = "net"
        self.community_sort_reverse = True

        # --- Auto-refresh state ---
        self._auto_refresh_after_id = None
        self._last_refresh_ts = None       # datetime of last successful refresh
        self._last_refresh_new = 0         # matches added by last refresh
        self._status_reset_after_id = None

        # --- Load settings (theme + everything else) ---
        self.settings = _load_settings()
        self.theme_name = themes_mod.resolve_theme_name(
            self.settings.get("theme", DEFAULT_THEME))
        self.colors = THEMES[self.theme_name]

        # --- Session tracking ---
        # A manually-started/ended window of matches, independent of
        # calendar-day boundaries - see core.session_stats(). Restored
        # from settings so it survives an app restart mid-session.
        self.session_start = None
        if self.settings.get("session_active") and self.settings.get("session_start"):
            try:
                self.session_start = datetime.fromisoformat(
                    self.settings["session_start"])
            except (ValueError, TypeError):
                self.session_start = None

        self.search_var = tk.StringVar()
        self._search_debouncer = _Debouncer(
            self.root, 150, self._on_search_changed)
        self.search_var.trace_add(
            "write", lambda *_: self._search_debouncer.trigger())

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        install_mousewheel_routing(self.root)

        # --- Overlay / global hotkey / system tray ---
        # Built unconditionally (cheap - no thread starts until enabled),
        # so Settings can flip these on/off without re-creating anything.
        self.overlay = overlay_mod.OverlayWindow(self.root, self.colors)
        self.hotkey_listener = overlay_mod.HotkeyListener(
            on_trigger=lambda: self.root.after(0, self._toggle_overlay))
        self.search_overlay = overlay_mod.SearchOverlayWindow(self.root, self.colors)
        self.search_hotkey_listener = overlay_mod.HotkeyListener(
            on_trigger=lambda: self.root.after(0, self._toggle_search_overlay),
            hotkey_id=overlay_mod._SEARCH_HOTKEY_ID)
        self.tray_icon = overlay_mod.TrayIcon(
            self.root,
            icon_path=str(resource_path("app_icon.ico")),
            on_show=self._restore_from_tray,
            on_toggle_overlay=self._toggle_overlay,
            on_exit=self._exit_app,
        )
        self._tray_active = False
        self.root.bind("<Unmap>", self._on_window_minimized)
        if self.settings.get("overlay_enabled"):
            self._start_hotkey_listener()
        if self.settings.get("search_overlay_enabled"):
            self._start_search_hotkey_listener()

        self._setup_accounts()
        self._build_layout()
        self._load_cached_data(initial=True)
        self.root.after(100, self._poll_queue)
        self.root.after(350, lambda: self.start_profile_fetch(silent=True))
        self.root.after(400, lambda: self.start_asset_calendar_fetch(silent=True))
        self.root.after(450, lambda: self.start_weekly_report_fetch(silent=True))
        self.root.after(700, self._start_update_check)
        self.root.after(1500, self._accounts_tick)
        self.root.after(2500, self._community_startup_check)
        self.root.after(500, self._reconcile_startup_state)
        self.root.after(1000, self._repair_startup_entry)
        self.root.after(200, self._poll_avatars)
        self.root.after(300, self._startup_gate)
        self.root.after(900, self._restore_rpc_state)
        # Kick off the auto-refresh loop after the initial fetch settles.
        self.root.after(1500, self._schedule_next_auto_refresh)
        self.root.after(60000, self._session_tick)
        # First price-alert check shortly after startup, once the initial
        # fetches have settled; the poll then reschedules itself.
        self.root.after(8000, self._run_price_alert_poll)
        self.root.after(2000, self._post_update_housekeeping)

        # --run-at-boot launched with --minimized: apply after the window
        # has fully constructed (deferred via after(), not done inline
        # here) rather than skip building it - the window still needs to
        # exist normally for iconify()/withdraw() to have anything to
        # act on, and for the tray icon path to have a real window behind it.
        if "--minimized" in sys.argv:
            self.root.after(150, self._apply_startup_minimized)

    def _apply_startup_minimized(self):
        if self.settings.get("minimize_to_tray") and overlay_mod.TrayIcon.available():
            self._hide_to_tray()
        else:
            self.root.iconify()

    # ------------------------------------------------------------------
    # ttk style
    # ------------------------------------------------------------------
    def _apply_theme_styles(self):
        c = self.colors
        self.root.configure(bg=c["BG_BOTTOM"])

        self.root.option_add("*TCombobox*Listbox.background", c["SURFACE"])
        self.root.option_add("*TCombobox*Listbox.foreground", c["FG"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", c["SELECT_BG"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", c["SELECT_FG"])
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))
        # The dropdown's popup list is a plain tk.Listbox under the hood -
        # ttk styling never touches it, only the option_add calls above
        # do. Its OWN defaults (a sunken relief plus a 1-2px focus-ring
        # border in a light system color on many Windows installs) were
        # never overridden, which is exactly what shows up as small
        # bright corner artifacts against a dark theme - the relief
        # bevel and the unstyled highlight ring meeting at each corner.
        self.root.option_add("*TCombobox*Listbox.relief", "flat")
        self.root.option_add("*TCombobox*Listbox.highlightThickness", 0)
        self.root.option_add("*TCombobox*Listbox.highlightBackground", c["BORDER_SOFT"])
        self.root.option_add("*TCombobox*Listbox.highlightColor", c["BORDER_SOFT"])
        self.root.option_add("*TCombobox*Listbox.borderWidth", 0)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".",
                        background=c["BG_BOTTOM"], foreground=c["FG"],
                        fieldbackground=c["SURFACE"], bordercolor=c["BORDER"],
                        lightcolor=c["BG_BOTTOM"], darkcolor=c["BG_BOTTOM"],
                        focuscolor=c["ACCENT"], font=("Segoe UI", 10))
        style.configure("TFrame", background=c["BG_BOTTOM"])
        style.configure("TLabel", background=c["BG_BOTTOM"], foreground=c["FG"])

        style.configure("TScrollbar",
                        background=c["SURFACE_ALT"], troughcolor=c["SURFACE"],
                        bordercolor=c["SURFACE"], arrowcolor=c["SURFACE"],
                        gripcount=0, relief="flat", borderwidth=0,
                        width=10)
        style.map("TScrollbar",
                  background=[("active", c["ACCENT"]), ("pressed", c["ACCENT"])])
        # Flat, modern scrollbar: trough + thumb only, no up/down arrow
        # buttons at the ends. ttk's clam theme draws those by default,
        # which reads as a dated Windows-95-era control next to
        # everything else in this app; most modern apps (browsers,
        # editors) use exactly this thinner arrow-less style instead.
        for orientation in ("Vertical", "Horizontal"):
            style.layout(f"{orientation}.TScrollbar", [
                (f"{orientation}.Scrollbar.trough", {
                    "sticky": "ns" if orientation == "Vertical" else "ew",
                    "children": [
                        (f"{orientation}.Scrollbar.thumb", {
                            "expand": "1",
                            "sticky": "nswe",
                        }),
                    ],
                }),
            ])

        style.configure("TProgressbar",
                        background=c["ACCENT"], troughcolor=c["SURFACE_ALT"],
                        bordercolor=c["SURFACE_ALT"],
                        lightcolor=c["ACCENT"], darkcolor=c["ACCENT"],
                        thickness=3)

        style.configure("Treeview",
                        background=c["SURFACE"], fieldbackground=c["SURFACE"],
                        foreground=c["FG"], rowheight=36,
                        bordercolor=c["SURFACE"], borderwidth=0, relief="flat",
                        font=("Segoe UI", 10))
        style.map("Treeview",
                  background=[("selected", c["SELECT_BG"])],
                  foreground=[("selected", c["SELECT_FG"])])
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])

        style.configure("Treeview.Heading",
                        background=c["SURFACE"], foreground=c["FG_MUTED"],
                        relief="flat", borderwidth=0, padding=(10, 12),
                        font=("Segoe UI", 9, "bold"))
        style.map("Treeview.Heading",
                  background=[("active", c["SURFACE"])],
                  foreground=[("active", c["FG_DIM"])])

        style.configure("TCombobox",
                        fieldbackground=c["SURFACE_ALT"], background=c["SURFACE_ALT"],
                        foreground=c["FG"], bordercolor=c["BORDER_SOFT"],
                        arrowcolor=c["FG_DIM"], padding=6, relief="flat")
        style.map("TCombobox",
                  fieldbackground=[("readonly", c["SURFACE_ALT"])],
                  foreground=[("readonly", c["FG"])],
                  arrowcolor=[("active", c["ACCENT"])],
                  bordercolor=[("focus", c["BORDER"])])

    def _change_theme(self, name: str):
        if name not in THEMES or name == self.theme_name:
            return
        self.theme_name = name
        self.colors = THEMES[name]
        _save_settings({"theme": name})
        # The overlays build their windows each time they open, from this.
        self.overlay._colors = self.colors
        self.search_overlay._colors = self.colors
        self._rebuild_ui()

    def _rebuild_ui(self):
        debug_on = self.debug_var.get()
        self._rebuilding = True
        for child in self.root.winfo_children():
            child.destroy()
        self._build_layout()
        if debug_on:
            self.debug_frame.pack(side="bottom", fill="x")
        self._update_busy_state()
        self._rebuilding = False

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def _set_window_icon(self):
        """Sets the actual running window's taskbar/title-bar icon.

        This is a separate thing from the .exe file's icon (which
        delta_force.spec's EXE(icon=...) already sets - that's what
        Explorer shows for the file itself, and what a shortcut displays
        before the app is running). Tkinter windows carry their own icon
        independent of that, set via the Win32 WM_SETICON message under
        the hood - without calling this, Tk falls back to a generic
        default icon in the taskbar and title bar even though the .exe
        itself has the right one. Never allowed to crash the app over a
        cosmetic detail: every platform/failure path here just leaves
        the default Tk icon in place.
        """
        try:
            icon_path = resource_path("app_icon.ico")
            if not icon_path.exists():
                return
            if sys.platform.startswith("win"):
                # .ico is native on Windows; iconbitmap(default=...) sets
                # it for this window AND every Toplevel opened from it
                # (match detail popups, etc.), not just the main window.
                self.root.iconbitmap(default=str(icon_path))
            elif HAVE_PIL:
                # X11 (Linux) and Aqua (macOS) Tk don't understand .ico -
                # iconphoto wants a real image, so decode a frame from it
                # with Pillow instead. Keep a reference on self: PhotoImage
                # is garbage-collected (and the icon silently vanishes)
                # the moment nothing holds onto it.
                img = Image.open(icon_path)
                self._window_icon_photo = ImageTk.PhotoImage(img)
                self.root.iconphoto(True, self._window_icon_photo)
        except Exception:
            pass

    def _build_layout(self):
        self._apply_theme_styles()
        c = self.colors

        self.bg = GradientFrame(self.root, c["BG_TOP"], c["BG_BOTTOM"])
        self.bg.pack(fill="both", expand=True)
        self.bg.body.pack(fill="both", expand=True)
        root_body = self.bg.body
        root_body.configure(bg=c["BG_TOP"])

        self.header_banner = themes_mod.HeaderBanner(
            root_body, c, self.theme_name, on_select=self._change_theme,
            pad_x=OUTER_PAD_X,
            custom_path=self.settings.get("banner_image") or None)
        self.header_banner.pack(side="top", fill="x")

        body = tk.Frame(root_body, bg=c["BG_TOP"])
        body.pack(side="top", fill="both", expand=True,
                  padx=OUTER_PAD_X, pady=(20, 20))

        self.sidebar = Card(body, c, padding=(0, 0), radius=16, shadow=True)
        self.sidebar.configure(width=SIDEBAR_W)
        self.sidebar.pack(side="left", fill="y", padx=(0, COL_GAP))
        self.sidebar.pack_propagate(False)
        self._build_sidebar(self.sidebar.body)

        self.rail = Card(body, c, padding=(22, 18), radius=16, shadow=True)
        self.rail.configure(width=RAIL_W)
        self.rail.pack(side="right", fill="y", padx=(COL_GAP, 0))
        self.rail.pack_propagate(False)
        self._build_rail(self.rail.body)

        self.content = tk.Frame(body, bg=c["BG_TOP"])
        self.content.pack(side="left", fill="both", expand=True)

        status = tk.Frame(root_body, bg=c["BG_TOP"], height=36)
        status.pack(side="bottom", fill="x", padx=OUTER_PAD_X, pady=(0, 16))
        status.pack_propagate(False)
        self.status_label = tk.Label(status, text="Ready.", bg=c["BG_TOP"],
                                     fg=c["FG_MUTED"], font=("Segoe UI", 9))
        self.status_label.pack(side="left", pady=8)
        self.progress = ttk.Progressbar(status, mode="indeterminate", length=120)
        self.progress.pack(side="right", pady=14)

        self.debug_frame = tk.Frame(root_body, bg=c["BG_BOTTOM"])
        self.debug_text = tk.Text(self.debug_frame, height=8,
                                   bg=c["SURFACE"], fg=c["FG_DIM"],
                                   insertbackground=c["FG"],
                                   selectbackground=c["SELECT_BG"],
                                   selectforeground=c["SELECT_FG"],
                                   highlightbackground=c["BORDER"],
                                   highlightcolor=c["ACCENT"],
                                   highlightthickness=1, bd=0,
                                   font=("Consolas", 9), state="disabled")
        self.debug_text.pack(fill="both", expand=True,
                             padx=OUTER_PAD_X, pady=(0, 10))

        self._section_frames = {}
        self._build_overview_section()
        self._build_profile_section()
        self._build_maps_section()
        self._build_operators_section()
        self._build_locked_section()
        self._build_matches_section()
        self._build_reds_section()
        self._build_doors_section()
        self._build_fishing_section()
        self._build_community_section()
        self._build_lookup_section()
        self._build_leaderboard_section()
        self._build_market_section()
        self._build_weapons_section()
        self._build_alerts_section()
        self._build_settings_section()
        self._apply_page_visibility()
        self._show_section(self.active_section)

    # ------------------------------------------------------------------
    # Sidebar
    # ------------------------------------------------------------------
    def _build_sidebar(self, parent):
        c = self.colors

        brand = tk.Frame(parent, bg=c["SURFACE"])
        brand.pack(fill="x", padx=22, pady=(26, 20))
        self._sb_brand = brand
        self._sb_tight = 0
        self._sb_saved = {}
        tk.Label(brand, text="◈", bg=c["SURFACE"], fg=c["ACCENT"],
                 font=("Segoe UI", 18)).pack(side="left")
        tk.Label(brand, text="  DF Tracker", bg=c["SURFACE"], fg=c["FG"],
                 font=("Segoe UI Semibold", 13)).pack(side="left")

        self._sb_divider = tk.Frame(parent, bg=c["BORDER_SOFT"], height=1)
        self._sb_divider.pack(fill="x", padx=22, pady=(0, 18))

        tk.Label(parent, text="MENU", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(
            fill="x", padx=22, pady=(0, 8))

        self._nav_items = {}
        nav_box = tk.Frame(parent, bg=c["SURFACE"])
        nav_box.pack(fill="x", padx=10)
        for key, label, icon_key in self.NAV_ITEMS:
            item = NavItem(nav_box, c, icon_key, label,
                           command=lambda k=key: self._show_section(k))
            item.pack(fill="x", pady=3)
            self._nav_items[key] = item

        footer = tk.Frame(parent, bg=c["SURFACE"])
        footer.pack(side="bottom", fill="x", padx=22, pady=22)

        tk.Frame(footer, bg=c["BORDER_SOFT"], height=1).pack(fill="x", pady=(0, 14))

        nick_row = tk.Frame(footer, bg=c["SURFACE"])
        nick_row.pack(fill="x")
        self.sidebar_status_dot = tk.Canvas(
            nick_row, width=8, height=8, bg=c["SURFACE"],
            highlightthickness=0, bd=0)
        self.sidebar_status_dot.pack(side="left", padx=(0, 7))
        self._sidebar_dot_id = self.sidebar_status_dot.create_oval(
            0, 0, 8, 8, fill=c["FG_MUTED"], outline="")
        self.sidebar_nick = tk.Label(nick_row, text="—", bg=c["SURFACE"],
                                     fg=c["FG"],
                                     font=("Segoe UI Semibold", 11),
                                     anchor="w")
        self.sidebar_nick.pack(side="left", fill="x", expand=True)
        self.sidebar_rank = tk.Label(footer, text="No profile", bg=c["SURFACE"],
                                     fg=c["FG_MUTED"],
                                     font=("Segoe UI", 9), anchor="w")
        self.sidebar_rank.pack(fill="x", pady=(4, 0))
        self.sidebar_creds = tk.Label(footer, text="", bg=c["SURFACE"],
                                      fg=c["FG_MUTED"],
                                      font=("Segoe UI", 8), anchor="w",
                                      wraplength=SIDEBAR_INNER_W, justify="left")
        self.sidebar_creds.pack(fill="x", pady=(8, 0))

        self._sb_version = tk.Label(footer, text=f"v{APP_VERSION}", bg=c["SURFACE"],
                                    fg=c["FG_MUTED"], font=("Segoe UI", 8),
                                    anchor="w")
        self._sb_version.pack(fill="x", pady=(4, 0))

        self._sb_parent = parent
        self.sidebar.bind("<Configure>",
                          lambda e: self.root.after_idle(self._fit_sidebar))
        self.root.after_idle(self._fit_sidebar)

    def _apply_sidebar_density(self):
        lvl = self._sb_tight
        for item in self._nav_items.values():
            item.configure(height=(46, 40, 34, 28)[lvl])
            if item.winfo_manager() == "pack":        # a hidden page stays hidden
                item.pack_configure(pady=(3, 2, 1, 0)[lvl])
        self._sb_brand.pack_configure(pady=[(26, 20), (16, 10), (10, 6), (8, 4)][lvl])
        self._sb_divider.pack_configure(pady=[(0, 18), (0, 10), (0, 6), (0, 4)][lvl])
        if lvl >= 2:
            self._sb_version.pack_forget()
        else:
            self._sb_version.pack(fill="x", pady=(4, 0))

    def _fit_sidebar(self):
        """Keep every menu entry visible on a short window by tightening
        spacing, and relax again when there's room."""
        parent = getattr(self, "_sb_parent", None)
        try:
            if parent is None or not parent.winfo_exists():
                return
            parent.update_idletasks()
            avail, need = parent.winfo_height(), parent.winfo_reqheight()
        except tk.TclError:
            return
        if avail < 50:
            return
        if need > avail and self._sb_tight < 3:
            self._sb_tight += 1
            self._apply_sidebar_density()
            parent.update_idletasks()
            self._sb_saved[self._sb_tight] = max(0, need - parent.winfo_reqheight())
            self.root.after_idle(self._fit_sidebar)
        elif (self._sb_tight > 0 and
              avail >= need + self._sb_saved.get(self._sb_tight, 9999) + 4):
            self._sb_tight -= 1
            self._apply_sidebar_density()
            self.root.after_idle(self._fit_sidebar)

    def _page_enabled(self, key):
        if key not in PAGE_DEFAULT_VISIBLE:
            return True                                # Settings is always there
        return self.accounts.flag(f"page_{key}", PAGE_DEFAULT_VISIBLE[key])

    def _apply_page_visibility(self):
        """Show or hide menu entries to match the admin page's switches."""
        want = [k for k, _l, _i in self.NAV_ITEMS if self._page_enabled(k)]
        have = [k for k, it in self._nav_items.items() if it.winfo_manager() == "pack"]
        if want != have:
            pad = (3, 2, 1, 0)[getattr(self, "_sb_tight", 0)]
            for k, it in self._nav_items.items():
                it.pack_forget()
            for k, _l, _i in self.NAV_ITEMS:
                if k in want:
                    self._nav_items[k].pack(fill="x", pady=pad)
            self.root.after_idle(self._fit_sidebar)
        if getattr(self, "active_section", None) and self.active_section not in want:
            self._show_section(want[0] if want else "settings")

    def _show_section(self, key: str):
        if not self._page_enabled(key):                 # e.g. a page switched off since last visit
            key = next((k for k, _l, _i in self.NAV_ITEMS if self._page_enabled(k)), "settings")
        self.active_section = key
        for k, item in self._nav_items.items():
            item.set_active(k == key)

        feature = TAB_FEATURES.get(key)
        decision = self.accounts.can(feature) if feature else None
        locked = decision is not None and not decision.allowed
        target = "_locked" if locked else key
        for k, frame in self._section_frames.items():
            if k == target:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()

        if locked:
            self._render_locked(key, decision)
            return
        self._rerender_section(key)

    # ------------------------------------------------------------------
    # Right rail
    # ------------------------------------------------------------------
    def _build_rail(self, parent):
        c = self.colors
        # No scrolling: the rail is laid out compactly so everything fits,
        # and _fit_rail() tightens spacing further on a short window.
        inner = tk.Frame(parent, bg=c["SURFACE"])
        inner.pack(fill="both", expand=True)
        self._rail_inner = inner
        self._rail_tight = 0
        self._rail_saved = {}
        self._rail_rows_frames = []
        self._rail_buttons = []

        self._rail_title = tk.Label(
            inner, text="Quick Stats", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 14), anchor="w")
        self._rail_title.pack(fill="x", pady=(0, 10))

        self.rail_rows = {}
        rail_explanations = {
            "best_map": "Ranked by total net income across every match "
                        "played on that map - not the average per match, "
                        "and not win rate.",
            "best_op": "Ranked by total net income across every match "
                       "played with that operator - not the average per "
                       "match, and not win rate. Click to see every "
                       "operator.",
        }

        # Short stats: label on the left, value on the right.
        for key, label in [
            ("matches", "MATCHES"),
            ("wl", "WINS / LOSSES"),
            ("winrate", "WIN RATE"),
            ("avg", "AVG PER MATCH"),
        ]:
            row = tk.Frame(inner, bg=c["SURFACE"])
            row.pack(fill="x", pady=4)
            tk.Label(row, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9, "bold"), anchor="w").pack(side="left")
            val = tk.Label(row, text="—", bg=c["SURFACE"], fg=c["FG"],
                           font=("Segoe UI Semibold", 12), anchor="e")
            val.pack(side="right")
            self.rail_rows[key] = val
            self._rail_rows_frames.append(row)

        tk.Frame(inner, bg=c["BORDER_SOFT"], height=1).pack(
            fill="x", pady=(8, 6))

        # Longer values (name + amount): stacked.
        for key, label in [("best_map", "BEST MAP"), ("best_op", "BEST OPERATOR")]:
            row = tk.Frame(inner, bg=c["SURFACE"])
            row.pack(fill="x", pady=5)
            header = tk.Frame(row, bg=c["SURFACE"])
            header.pack(fill="x")
            tk.Label(header, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9, "bold"), anchor="w").pack(side="left")
            self._info_icon(header, rail_explanations[key]).pack(
                side="left", padx=(5, 0))
            val = tk.Label(row, text="—", bg=c["SURFACE"], fg=c["FG"],
                           font=("Segoe UI Semibold", 12), anchor="w",
                           justify="left", wraplength=RAIL_INNER_W)
            val.pack(fill="x", pady=(3, 0))
            self.rail_rows[key] = val
            self._rail_rows_frames.append(row)

        self.rail_rows["best_map"].configure(cursor="hand2")
        self.rail_rows["best_map"].bind("<Button-1>", lambda e: self._jump_to_map())
        self.rail_rows["best_op"].configure(cursor="hand2")
        self.rail_rows["best_op"].bind("<Button-1>", lambda e: self._jump_to_operator())

        actions = tk.Frame(inner, bg=c["SURFACE"])
        actions.pack(fill="x", pady=(10, 0))
        tk.Frame(actions, bg=c["BORDER_SOFT"], height=1).pack(fill="x", pady=(0, 10))

        # Only the actions you'll reach for constantly live here; slower or
        # rarer ones are in Settings.
        def rail_btn(text, command, primary=False, last=False):
            b = self._pill_button(actions, text, command, primary=primary,
                                  height=36)
            b.pack(fill="x", pady=(3, 0) if last else 3)
            self._rail_buttons.append(b)
            return b

        self.login_btn = rail_btn("Log In (browser)", self.start_browser_login,
                                  primary=True)
        self.native_login_btn = rail_btn("Log In (email)", self.start_native_login)
        self.quick_btn = rail_btn("Refresh Today", self.start_quick_refresh)
        self.refresh_btn = rail_btn("Sync New Matches",
                                    lambda: self.start_fetch(False), last=True)

        self._rail_hint = tk.Label(
            actions,
            text="Refresh Today checks recent matches. Sync also catches older ones.",
            bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 8),
            anchor="w", justify="left", wraplength=RAIL_INNER_W)
        self._rail_hint.pack(fill="x", pady=(6, 0))

        settings = _load_settings()
        self.rpc_var = tk.BooleanVar(value=settings.get("discord_rpc", False))
        # The panel follows what the person last chose (it used to start from a
        # variable that was never saved, and the admin switch re-opened it every launch).
        self.debug_var = tk.BooleanVar(value=bool(settings.get("show_debug_log", False)))
        core.set_debug(self.debug_var.get())

        self._apply_email_login_visibility()
        self.rail.bind("<Configure>",
                       lambda e: self.root.after_idle(self._fit_rail))
        self.root.after_idle(self._fit_rail)

    def _apply_rail_density(self):
        level = self._rail_tight
        for row in self._rail_rows_frames:
            row.pack_configure(pady=(2 if level >= 2 else 4))
        for b in self._rail_buttons:
            if b.winfo_manager() == "pack":          # skip a hidden button (pack_configure would re-show it)
                b.pack_configure(pady=(1 if level >= 2 else 3))
        if level >= 1:
            self._rail_hint.pack_forget()
        else:
            self._rail_hint.pack(fill="x", pady=(6, 0))
        self._rail_title.pack_configure(pady=(0, 4 if level >= 2 else 10))

    def _fit_rail(self):
        """Keep the whole rail visible without a scrollbar: on a short
        window, drop the hint line first, then tighten spacing; relax again
        when the window grows."""
        inner = getattr(self, "_rail_inner", None)
        try:
            if inner is None or not inner.winfo_exists():
                return
            inner.update_idletasks()
            avail, need = inner.winfo_height(), inner.winfo_reqheight()
        except tk.TclError:
            return
        if avail < 50:
            return
        if need > avail and self._rail_tight < 2:
            self._rail_tight += 1
            self._apply_rail_density()
            inner.update_idletasks()
            self._rail_saved[self._rail_tight] = max(
                0, need - inner.winfo_reqheight())
            self.root.after_idle(self._fit_rail)
        elif (self._rail_tight > 0 and
              avail >= need + self._rail_saved.get(self._rail_tight, 9999) + 4):
            self._rail_tight -= 1
            self._apply_rail_density()
            self.root.after_idle(self._fit_rail)    # keep relaxing if there's room

    def _toggle_row(self, parent, text, variable, command, *,
                    font_size=10, fg=None, wraplength=None,
                    pack_opts=None):
        """A ToggleSwitch + Label pair, replacing the old
        tk.Checkbutton(text=..., variable=..., command=...) pattern used
        throughout Settings/Community - same reading order (switch
        first, then text) and the same variable/command wiring, just the
        pill-style switch instead of a native checkbox glyph. Returns
        (row_frame, switch) - callers that need to disable/enable the
        switch later (see the auto-download toggle in Settings) use
        switch.set_state("disabled"/"normal"), not switch.configure().
        """
        c = self.colors
        row = tk.Frame(parent, bg=c["SURFACE"])
        switch = ToggleSwitch(row, c, variable, command=command)
        switch.pack(side="left", padx=(0, 10))
        label = tk.Label(row, text=text, bg=c["SURFACE"], fg=fg or c["FG"],
                         font=("Segoe UI", font_size), anchor="w",
                         justify="left")
        if wraplength:
            label.configure(wraplength=wraplength)
        label.pack(side="left", fill="x" if wraplength else "none")
        row.pack(**(pack_opts or {"anchor": "w"}))
        return row, switch

    def _info_icon(self, parent, explanation: str):
        """The handful of researched, genuinely-non-obvious explanations
        this app attaches an InfoIcon to - not sprinkled everywhere,
        only where a label alone doesn't tell you what the number really
        means. Kept in one place so the wording stays consistent if a
        stat is explained in more than one spot."""
        return InfoIcon(parent, self.colors, explanation)

    def _pill_button(self, parent, text, command, primary=False, height=None):
        """Rounded gradient button (flat if Pillow is unavailable)."""
        return themes_mod.GradientButton(parent, text, command, self.colors,
                                         primary=primary, height=height)

    def _update_rail(self):
        ov = core.overview(self.rows)
        c = self.colors
        self.rail_rows["matches"].configure(text=str(ov["matches"]))
        self.rail_rows["wl"].configure(text=f"{ov['wins']} / {ov['losses']}")
        self.rail_rows["winrate"].configure(text=f"{ov['win_rate']:.1f}%")

        avg = (ov["all_time"] / ov["matches"]) if ov["matches"] else 0
        self.rail_rows["avg"].configure(text=core.fmt_money(avg))

        map_groups, op_groups = {}, {}
        for r in self.rows:
            map_groups[r["map_name"]] = map_groups.get(r["map_name"], 0) + r["net_income"]
            op_groups[r["operator_name"]] = op_groups.get(r["operator_name"], 0) + r["net_income"]

        if map_groups:
            name, val = max(map_groups.items(), key=lambda kv: kv[1])
            self._best_map_name = name
            self.rail_rows["best_map"].configure(
                text=f"{name}\n{core.fmt_money(val)}  ›",
                fg=c["POSITIVE"] if val >= 0 else c["NEGATIVE"])
        else:
            self._best_map_name = None
            self.rail_rows["best_map"].configure(text="—", fg=c["FG"])

        if op_groups:
            name, val = max(op_groups.items(), key=lambda kv: kv[1])
            self._best_op_name = name
            self.rail_rows["best_op"].configure(
                text=f"{name}\n{core.fmt_money(val)}  ›",
                fg=c["POSITIVE"] if val >= 0 else c["NEGATIVE"])
        else:
            self._best_op_name = None
            self.rail_rows["best_op"].configure(text="—", fg=c["FG"])

    def _jump_to_map(self):
        if not self._best_map_name:
            return
        self._highlight_map = self._best_map_name
        self._show_section("maps")

    def _jump_to_operator(self):
        if not self._best_op_name:
            return
        self._highlight_operator = self._best_op_name
        self._show_section("operators")

    # ------------------------------------------------------------------
    # First-run login prompt
    # ------------------------------------------------------------------
    def _maybe_prompt_login(self):
        # Loads the saved capture from disk first - without this, the
        # in-memory credential blocks are still empty this early in
        # startup (the calls that actually populate them, e.g.
        # start_profile_fetch, are scheduled a little later), so this
        # was checking nothing and prompting to log in on every single
        # launch regardless of what was actually saved.
        core.refresh_credentials_from_browser()
        if core.have_credentials("matchlist"):
            return

        # Only TELL the user how to log in. Launching the browser login from here
        # meant people never got to see the email option, so nothing opens by itself.
        hint = self._login_options_text()
        messagebox.showinfo(
            "Welcome to DF Tracker",
            f"Log in to load your stats.\n\n{hint} to sign in with your "
            "Delta Force account. You can do this any time.",
            parent=self.root,
        )
        self.set_status(f"Not logged in. {hint} when you're ready.")

    def _login_options_text(self):
        """Describes the login buttons that are really on screen. The server's
        email-login switch may not have been fetched yet on a first launch, so
        in that case don't guess which buttons exist."""
        try:
            if self._email_login_allowed():
                return 'Click "Log In (email)" or "Log In (browser)" on the right'
            if not getattr(self.accounts, "_flags_at", 0):
                return "Use the Log In button on the right"
        except Exception:
            return "Use the Log In button on the right"
        return 'Click "Log In (browser)" on the right'

    # ------------------------------------------------------------------
    # Sections
    # ------------------------------------------------------------------
    def _section_heading(self, parent, title, subtitle=""):
        c = self.colors
        box = tk.Frame(parent, bg=c["BG_TOP"])
        box.pack(fill="x", pady=(0, 22))
        tk.Label(box, text=title, bg=c["BG_TOP"], fg=c["FG"],
                 font=("Segoe UI Semibold", 22), anchor="w").pack(fill="x")
        if subtitle:
            sub = tk.Label(box, text=subtitle, bg=c["BG_TOP"], fg=c["FG_MUTED"],
                           font=("Segoe UI", 10), anchor="w", justify="left")
            sub.pack(fill="x", pady=(6, 0))
            # Dynamic, not a fixed number: every other subtitle here has
            # been short enough that this never mattered before, but
            # Player Lookup's is long enough to actually overflow rather
            # than wrap without it - same fix as every other label in
            # this app that's ever hit this.
            sub.bind("<Configure>",
                    lambda e: e.widget.configure(wraplength=e.width))

    def _build_overview_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["overview"] = frame

        self._section_heading(frame, "Overview",
                              "Your profit across every window that matters.")

        # Scrollable, same pattern as Settings/Profile/Maps/Matches/rail:
        # the Daily/Weekly/Monthly tables use expand=True and happily
        # claim the whole window on a typical screen, which left no room
        # for anything packed after them (originally nothing was; the
        # Recent High-Value Items card below is) - without this, that
        # content would just render off the bottom of the window with no
        # way to reach it. The canvas-width binding (not used by Settings'
        # version of this pattern) keeps `inner` exactly as wide as the
        # visible canvas, which the stat-card grid's equal-column
        # stretching below depends on.
        scroll_holder = tk.Frame(frame, bg=c["BG_TOP"])
        scroll_holder.pack(fill="both", expand=True)

        canvas = tk.Canvas(scroll_holder, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(scroll_holder, orient="vertical",
                               command=canvas.yview)
        inner = tk.Frame(canvas, bg=c["BG_TOP"])
        inner_win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                  lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                   lambda e: canvas.itemconfig(inner_win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        bind_mousewheel_to_canvas(canvas)

        grid = tk.Frame(inner, bg=c["BG_TOP"])
        grid.pack(fill="x", padx=(0, 6))

        self.stat_labels = {}
        self.stat_unit_labels = {}
        for i, (key, title) in enumerate([
            ("today", "TODAY"), ("week", "WEEK"),
            ("month", "MONTH"), ("all_time", "ALL-TIME"),
        ]):
            # Padding (16 vs the old 22) and a slightly smaller number
            # (20pt vs 22pt) aren't just cosmetic — at 4 equal columns in
            # this rail width, the old sizing left ~95px of usable text
            # width per card, which silently clipped a 6-digit number
            # ("-4,352" -> "-4,35") and even "THIS WEEK" itself. Shorter
            # labels ("WEEK" not "THIS WEEK") fix the label; the tighter
            # padding/font fix the number.
            card = Card(grid, c, padding=(16, 18), radius=14)
            card.grid(row=0, column=i, padx=(0 if i == 0 else 12, 0),
                      sticky="nsew")
            tk.Label(card.body, text=title, bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                     anchor="w").pack(fill="x")
            # The number and its unit are separate labels at different
            # sizes, not one string — "-1,234,567 credits" at the big
            # font would silently get clipped by the card's fixed width
            # (Label doesn't wrap or ellipsize when its geometry-manager
            # cell is narrower than the text; it just cuts it off).
            val = tk.Label(card.body, text="—", bg=c["SURFACE"], fg=c["FG"],
                           font=("Segoe UI Semibold", 20), anchor="w")
            val.pack(fill="x", pady=(8, 0))
            unit = tk.Label(card.body, text=core.CURRENCY_LABEL, bg=c["SURFACE"],
                            fg=c["FG_MUTED"], font=("Segoe UI", 9), anchor="w")
            unit.pack(fill="x")
            self.stat_labels[key] = val
            self.stat_unit_labels[key] = unit

            if key == "all_time":
                self.all_time_note = tk.Label(
                    card.body, text="", bg=c["SURFACE"],
                    fg=c["FG_MUTED"], font=("Segoe UI", 8),
                    anchor="w", justify="left")
                self.all_time_note.pack(fill="x", pady=(3, 0))
                # Wrap to whatever width this label actually ends up
                # with (card width varies with the window), instead of
                # a guessed static wraplength that clips on a narrower
                # window or wraps needlessly on a wider one.
                self.all_time_note.bind(
                    "<Configure>",
                    lambda e: e.widget.configure(wraplength=e.width))
            grid.columnconfigure(i, weight=1)

        self.record_label = tk.Label(inner, text="No data loaded yet.",
                                     bg=c["BG_TOP"], fg=c["FG_DIM"],
                                     font=("Segoe UI", 10), anchor="w")
        self.record_label.pack(fill="x", pady=(22, 24), padx=(0, 6))

        tables = tk.Frame(inner, bg=c["BG_TOP"])
        tables.pack(fill="both", expand=True, padx=(0, 6))

        self.summary_trees = {}
        for i, (key, title, kind) in enumerate([
            ("daily", "Daily", "date"),
            ("weekly", "Weekly", "week"),
            ("monthly", "Monthly", "month"),
        ]):
            col = tk.Frame(tables, bg=c["BG_TOP"])
            col.grid(row=0, column=i, sticky="nsew",
                     padx=(0 if i == 0 else 14, 0))
            # uniform=, not just weight=1: weight alone only distributes
            # *extra* space beyond each column's own natural minimum,
            # and Daily's tree (which sits next to the sparkline canvas)
            # was reporting a much larger natural width than Weekly/
            # Monthly's - confirmed by measuring actual rendered widths
            # (343px vs ~130px) during testing, which is exactly the
            # clipping the user reported. uniform forces all three
            # columns to the same actual width regardless of what their
            # content asks for.
            tables.columnconfigure(i, weight=1, uniform="overview_period_cols")
            tables.rowconfigure(0, weight=1)

            tk.Label(col, text=title, bg=c["BG_TOP"], fg=c["FG_DIM"],
                     font=("Segoe UI Semibold", 11), anchor="w").pack(
                fill="x", pady=(0, 10))

            if key == "daily":
                self.spark_canvas = tk.Canvas(
                    col, bg=c["BG_TOP"], height=88,
                    highlightthickness=0, bd=0)
                self.spark_canvas.pack(fill="x", pady=(0, 10))
                self.spark_canvas.bind(
                    "<Configure>",
                    lambda e: self._render_sparkline(
                        getattr(self, "summaries", {}).get("daily", [])))
            else:
                tk.Frame(col, bg=c["BG_TOP"], height=88).pack(
                    fill="x", pady=(0, 10))

            card = Card(col, c, padding=(4, 4), radius=12, shadow=False)
            card.pack(fill="both", expand=True)

            # Just Period + Net, not the fuller Matches/W-L breakdown -
            # three of these sit side by side, so each only ever gets a
            # narrow slice of the page (confirmed by measuring actual
            # rendered widths during testing: ~190-210px each). Four
            # columns doesn't fit that regardless of how fairly the
            # space is divided; two comfortably does, and the detailed
            # per-match breakdown this drops already lives on the
            # Matches tab, not lost information.
            tree = ttk.Treeview(card.body,
                                columns=("period", "net"),
                                show="headings")
            tree.heading("period", text="Period", anchor="w")
            tree.heading("net", text="Net", anchor="e")
            tree.column("period", width=104, anchor="w")
            tree.column("net", width=88, anchor="e")

            if key == "daily":
                # Daily genuinely can outgrow any fixed height for an
                # active player, so it keeps its scrollbar and Tk's
                # default row count.
                tree.pack(fill="both", expand=True, side="left")
                scroll = ttk.Scrollbar(card.body, orient="vertical",
                                       command=tree.yview)
                tree.configure(yscrollcommand=scroll.set)
                scroll.pack(side="right", fill="y")
            else:
                # Weekly/monthly are bounded by the API's own retention
                # window (a rolling quarter's worth of weeks, and even
                # fewer months) - there's essentially never enough real
                # data here to need scrolling, so _refresh_overview()
                # sizes this tree's height to match its actual row count
                # each refresh instead of leaving a mostly-empty
                # scrollbar sitting next to a handful of rows.
                tree.pack(fill="both", expand=True)

            self.summary_trees[key] = (tree, kind)

        # ---- Session ----
        tk.Label(inner, text="Session", bg=c["BG_TOP"], fg=c["FG"],
                 font=("Segoe UI Semibold", 14), anchor="w").pack(
            fill="x", pady=(24, 10), padx=(0, 6))

        session_card = Card(inner, c, padding=(22, 18), radius=14)
        # Matches HVI/Weekly Highlights' own (0, 24) below - these three
        # cards previously disagreed with each other (6px here vs 24px
        # there), giving Overview an uneven rhythm where one gap was
        # nearly half the others on the same page.
        session_card.pack(fill="x", pady=(0, 24), padx=(0, 6))

        # Two mutually-exclusive panels, same pattern as Community's
        # linked/not-linked - toggled by _refresh_session_card() rather
        # than rebuilt each time.
        self._session_inactive = tk.Frame(session_card.body, bg=c["SURFACE"])
        session_intro = tk.Label(
            self._session_inactive,
            text="Track a play session on its own, separate from calendar days.",
            bg=c["SURFACE"], fg=c["FG_DIM"], font=("Segoe UI", 10),
            anchor="w", justify="left")
        session_intro.pack(fill="x", pady=(0, 12))
        # Dynamic, not a hardcoded wraplength=NNN: this label's actual
        # rendered width depends on the window size and how much the
        # Card/padding/scrollbar eat into it, which doesn't reliably
        # match any single guessed number - a wraplength wider than the
        # real width doesn't re-wrap shorter, it clips text off outright
        # (same fix already used for the ALL-TIME card's subtitle).
        session_intro.bind(
            "<Configure>", lambda e: e.widget.configure(wraplength=e.width))
        self.start_session_btn = self._pill_button(
            self._session_inactive, "Start Session",
            self._start_session, primary=True)
        self.start_session_btn.pack(anchor="w")

        self._session_active_panel = tk.Frame(session_card.body, bg=c["SURFACE"])
        self.session_started_label = tk.Label(
            self._session_active_panel, text="", bg=c["SURFACE"],
            fg=c["FG_MUTED"], font=("Segoe UI", 9), anchor="w")
        self.session_started_label.pack(fill="x")

        session_stats_row = tk.Frame(self._session_active_panel, bg=c["SURFACE"])
        session_stats_row.pack(fill="x", pady=(10, 0))

        session_net_col = tk.Frame(session_stats_row, bg=c["SURFACE"])
        session_net_col.pack(side="left", padx=(0, 32))
        tk.Label(session_net_col, text="NET", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        self.session_net_label = tk.Label(
            session_net_col, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 16), anchor="w")
        self.session_net_label.pack(fill="x")

        session_best_col = tk.Frame(session_stats_row, bg=c["SURFACE"])
        session_best_col.pack(side="left")
        tk.Label(session_best_col, text="BEST RAID", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(fill="x")
        self.session_best_label = tk.Label(
            session_best_col, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 16), anchor="w")
        self.session_best_label.pack(fill="x")

        self.session_matches_label = tk.Label(
            self._session_active_panel, text="", bg=c["SURFACE"],
            fg=c["FG_MUTED"], font=("Segoe UI", 9), anchor="w")
        self.session_matches_label.pack(fill="x", pady=(10, 12))

        session_buttons = tk.Frame(self._session_active_panel, bg=c["SURFACE"])
        session_buttons.pack(anchor="w")

        self.copy_session_btn = self._pill_button(
            session_buttons, "Copy Summary",
            self._copy_session_summary, primary=False)
        self.copy_session_btn.pack(side="left", padx=(0, 8))

        self.end_session_btn = self._pill_button(
            session_buttons, "End Session",
            self._end_session, primary=False)
        self.end_session_btn.pack(side="left")

        self._refresh_session_card()

        # ---- Recent High-Value Items ----
        hvi_head = tk.Frame(inner, bg=c["BG_TOP"])
        hvi_head.pack(fill="x", pady=(24, 10), padx=(0, 6))
        tk.Label(hvi_head, text="Recent High-Value Items", bg=c["BG_TOP"],
                 fg=c["FG"], font=("Segoe UI Semibold", 14),
                 anchor="w").pack(side="left")
        self.hvi_updated_label = tk.Label(
            hvi_head, text="", bg=c["BG_TOP"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="e")
        self.hvi_updated_label.pack(side="right")

        hvi_card = Card(inner, c, padding=(16, 12), radius=14, shadow=False)
        hvi_card.pack(fill="x", pady=(0, 24), padx=(0, 6))

        self.hvi_list_frame = tk.Frame(hvi_card.body, bg=c["SURFACE"])
        self.hvi_list_frame.pack(fill="both", expand=True)
        self._render_high_value_items()

        # ---- Weekly Highlights ----
        wh_head = tk.Frame(inner, bg=c["BG_TOP"])
        wh_head.pack(fill="x", pady=(24, 10), padx=(0, 6))
        tk.Label(wh_head, text="Weekly Highlights", bg=c["BG_TOP"], fg=c["FG"],
                 font=("Segoe UI Semibold", 14), anchor="w").pack(side="left")
        self.wh_updated_label = tk.Label(
            wh_head, text="", bg=c["BG_TOP"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="e")
        self.wh_updated_label.pack(side="right")

        wh_card = Card(inner, c, padding=(22, 18), radius=14, shadow=False)
        wh_card.pack(fill="x", pady=(0, 24), padx=(0, 6))

        # Empty-state label and the real content are mutually exclusive,
        # same pattern as the Session card's two panels - toggled by
        # _render_weekly_highlights() rather than rebuilt each time.
        self.wh_empty_label = tk.Label(
            wh_card.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="w", justify="left", wraplength=700)

        self.wh_content = tk.Frame(wh_card.body, bg=c["SURFACE"])

        stats_row = tk.Frame(self.wh_content, bg=c["SURFACE"])
        stats_row.pack(fill="x")

        evac_col = tk.Frame(stats_row, bg=c["SURFACE"])
        evac_col.pack(side="left", padx=(0, 32))
        tk.Label(evac_col, text="EVAC RATE", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        self.wh_evac_label = tk.Label(
            evac_col, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 16), anchor="w")
        self.wh_evac_label.pack(fill="x")

        kd_col = tk.Frame(stats_row, bg=c["SURFACE"])
        kd_col.pack(side="left")
        tk.Label(kd_col, text="K/D RATIO", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        self.wh_kd_label = tk.Label(
            kd_col, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 16), anchor="w")
        self.wh_kd_label.pack(fill="x")

        tk.Frame(self.wh_content, bg=c["BORDER_SOFT"], height=1).pack(
            fill="x", pady=(14, 14))

        friends_row = tk.Frame(self.wh_content, bg=c["SURFACE"])
        friends_row.pack(fill="x")

        best_col = tk.Frame(friends_row, bg=c["SURFACE"])
        best_col.pack(side="left", fill="x", expand=True)
        best_head = tk.Frame(best_col, bg=c["SURFACE"])
        best_head.pack(fill="x")
        tk.Label(best_head, text="BEST SQUAD-MATE THIS WEEK", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(side="left")
        self._info_icon(best_head,
            "Value you extracted in the matches you won together this week.").pack(side="left", padx=(5, 0))
        self.wh_best_friend_label = tk.Label(
            best_col, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 12), anchor="w")
        self.wh_best_friend_label.pack(fill="x")
        self.wh_best_friend_sub_label = tk.Label(
            best_col, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 8), anchor="w")
        self.wh_best_friend_sub_label.pack(fill="x")

        worst_col = tk.Frame(friends_row, bg=c["SURFACE"])
        worst_col.pack(side="left", fill="x", expand=True)
        worst_head = tk.Frame(worst_col, bg=c["SURFACE"])
        worst_head.pack(fill="x")
        tk.Label(worst_head, text="WORST SQUAD-MATE THIS WEEK", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(side="left")
        self._info_icon(worst_head,
            "Value you lost in the matches you lost together this week.").pack(side="left", padx=(5, 0))
        self.wh_worst_friend_label = tk.Label(
            worst_col, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 12), anchor="w")
        self.wh_worst_friend_label.pack(fill="x")
        self.wh_worst_friend_sub_label = tk.Label(
            worst_col, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 8), anchor="w")
        self.wh_worst_friend_sub_label.pack(fill="x")

        tk.Frame(self.wh_content, bg=c["BORDER_SOFT"], height=1).pack(
            fill="x", pady=(14, 14))

        tk.Label(self.wh_content, text="7-DAY NET WORTH", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(fill="x")
        self.weekly_trend_canvas = tk.Canvas(
            self.wh_content, bg=c["SURFACE"], height=64,
            highlightthickness=0, bd=0)
        self.weekly_trend_canvas.pack(fill="x", pady=(4, 0))
        self.weekly_trend_canvas.bind(
            "<Configure>", lambda e: self._render_weekly_trend_chart())

        tk.Frame(self.wh_content, bg=c["BORDER_SOFT"], height=1).pack(
            fill="x", pady=(14, 14))

        tk.Label(self.wh_content, text="MOST VALUABLE THIS WEEK", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(fill="x")
        self.wh_top_items_row = tk.Frame(self.wh_content, bg=c["SURFACE"])
        self.wh_top_items_row.pack(fill="x", pady=(6, 0))

        tk.Frame(self.wh_content, bg=c["BORDER_SOFT"], height=1).pack(
            fill="x", pady=(14, 14))

        tk.Label(self.wh_content, text="BEST RAID THIS WEEK", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(fill="x")
        self.wh_highlight_value_label = tk.Label(
            self.wh_content, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 14), anchor="w")
        self.wh_highlight_value_label.pack(fill="x", pady=(2, 6))
        self.wh_highlight_items_row = tk.Frame(self.wh_content, bg=c["SURFACE"])
        self.wh_highlight_items_row.pack(fill="x")

        self._render_weekly_highlights()

    def _render_weekly_highlights(self):
        """Repaints the Weekly Highlights card from self._weekly_highlights
        (core.weekly_highlights() output). Toggles between the empty-state
        label and the real content Frame rather than destroying/rebuilding
        widgets, so the canvas-based trend chart doesn't need to be
        recreated (and re-bound) on every refresh."""
        if not hasattr(self, "wh_content"):
            return
        c = self.colors
        wh = self._weekly_highlights

        if hasattr(self, "wh_updated_label"):
            ts = core.load_cache().get("weekly_report_updated_at", "")
            rel = core.format_relative_time(ts)
            self.wh_updated_label.configure(text=f"Updated {rel}" if rel else "")

        if not wh:
            self.wh_content.pack_forget()
            # have_credentials() is True as soon as ANY endpoint's been
            # captured (see core._resolve_credentials) - the "log in"
            # case below is now genuinely "never logged in at all", not
            # "missed a specific tab".
            msg = ("No weekly report data yet - click \"Refresh Weekly "
                   "Report\" in Settings." if core.have_credentials("weeklyreport")
                   else "Not logged in yet. " + self._login_options_text() + ".")
            self.wh_empty_label.configure(text=msg)
            self.wh_empty_label.pack(fill="x")
            return
        self.wh_empty_label.pack_forget()
        self.wh_content.pack(fill="x")

        evac = wh.get("evac_rate")
        self.wh_evac_label.configure(
            text=f"{evac * 100:.0f}%" if evac is not None else "—")

        kd = wh.get("kd_rate")
        self.wh_kd_label.configure(text=f"{kd:.2f}" if kd is not None else "—")

        def _set_friend(label, sub_label, friend, outcome_word):
            if friend:
                label.configure(text=friend["name"], fg=c["FG"])
                sub_label.configure(
                    text=f"{friend['matches']} {outcome_word} together · "
                         f"{core.fmt_money(friend['value'])}")
            else:
                label.configure(text="No data this week", fg=c["FG_MUTED"])
                sub_label.configure(text="")

        # "wins"/"losses", not a generic "matches" count that could mix
        # both - confirmed against the real game UI's own framing
        # ("Victory: 35 matches" for a Best Friend, "Narrow Defeat: 20
        # matches" for a Best Frenemy), which the API's match_num field
        # for each one lines up with exactly.
        _set_friend(self.wh_best_friend_label, self.wh_best_friend_sub_label,
                   wh.get("best_friend"), "wins")
        _set_friend(self.wh_worst_friend_label, self.wh_worst_friend_sub_label,
                   wh.get("worst_friend"), "losses")

        self._render_weekly_trend_chart()
        self._render_item_strip(self.wh_top_items_row, wh.get("top_items") or [])
        hv = wh.get("highlight_value", 0)
        self.wh_highlight_value_label.configure(
            text=core.fmt_money(hv) if hv else "No raid highlighted this week")
        self._render_item_strip(self.wh_highlight_items_row, wh.get("highlight_items") or [])

    def _render_item_strip(self, container, items):
        """Up to 3 items side by side with icon + name only (no per-item
        value - unlike Recent High-Value Items, these lists are bare item
        IDs with no per-extraction value or count attached). Shared by
        Weekly Highlights' "Most Valuable This Week" and "Best Raid This
        Week" sections."""
        c = self.colors
        for w in container.winfo_children():
            w.destroy()
        if not items:
            tk.Label(container, text="—", bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9), anchor="w").pack(anchor="w")
            return
        for it in items:
            col = tk.Frame(container, bg=c["SURFACE"])
            col.pack(side="left", padx=(0, 18))
            icon_label = tk.Label(col, bg=c["SURFACE"])
            icon_label.pack()
            photo = self._item_icon_cache.get(it["item_id"])
            if photo:
                icon_label.configure(image=photo)
                icon_label.image = photo
            else:
                icon_label.configure(width=6, height=2)
                self._queue_item_icon(it["item_id"], it["image_url"])
            tk.Label(col, text=it["name"], bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI", 9), anchor="w", wraplength=110,
                     justify="left").pack()

    def _render_weekly_trend_chart(self):
        """7-day total stash value trend, from core.weekly_highlights()'s
        'trend' list. Min/max-scaled, unlike the Daily card's zero-
        baseline bar chart - these are large, always-positive wealth
        totals with small day-to-day variation, so a zero baseline would
        make every bar look nearly full; scaling to the week's own
        min/max actually shows the shape of the trend."""
        cvs = getattr(self, "weekly_trend_canvas", None)
        if cvs is None:
            return
        try:
            cvs.delete("all")
        except tk.TclError:
            return

        c = self.colors
        w = cvs.winfo_width()
        h = cvs.winfo_height()
        if w <= 4 or h <= 4:
            return

        trend = (self._weekly_highlights or {}).get("trend") or []
        if not trend:
            cvs.create_text(w / 2, h / 2, text="No data yet",
                            fill=c["FG_MUTED"], font=("Segoe UI", 9))
            return

        values = [p["value"] for p in trend]
        n = len(values)
        vmin, vmax = min(values), max(values)
        span = (vmax - vmin) or 1.0

        # Cap the plotted width and center it, rather than stretching to
        # fill the card's full width - on a wide window this card can be
        # 800px+, and letting 7 bars spread across all of that just
        # makes them thin, far apart, and hard to read as a shape (the
        # actual complaint this fixes). A fixed cap keeps the chart's
        # proportions - and the Low/High labels' legibility - consistent
        # regardless of how wide the surrounding window is.
        MAX_PLOT_W = 420
        plot_w = min(w - 12, MAX_PLOT_W)
        pad_l = (w - plot_w) / 2
        pad_top, pad_bottom = 20, 6
        plot_top = pad_top
        plot_bottom = h - pad_bottom
        plot_h = plot_bottom - plot_top

        def y_for(v):
            return plot_bottom - ((v - vmin) / span) * plot_h

        slot_w = plot_w / n
        bar_w = max(4.0, min(slot_w * 0.55, 20))

        for i, v in enumerate(values):
            cx = pad_l + slot_w * (i + 0.5)
            y = y_for(v)
            is_today = (i == n - 1)
            color = c["ACCENT"] if is_today else c["POSITIVE"]
            top = min(y, plot_bottom - 1.5)  # a flat/all-equal week still shows a sliver
            round_rect(cvs, cx - bar_w / 2, top, cx + bar_w / 2, plot_bottom,
                      min(3, bar_w / 2), fill=color, outline="")

        cvs.create_line(pad_l, plot_bottom, pad_l + plot_w, plot_bottom,
                        fill=c["BORDER_SOFT"])
        # Bumped from 7pt to 9pt, and anchored to the plot area's own
        # edges (not the full canvas) so they stay close to the bars
        # they describe instead of drifting into empty margin on a wide
        # card.
        cvs.create_text(pad_l, 2, text=f"Low {core.fmt_money(vmin)}",
                        fill=c["FG_MUTED"], font=("Segoe UI", 9), anchor="nw")
        cvs.create_text(pad_l + plot_w, 2, text=f"High {core.fmt_money(vmax)}",
                        fill=c["FG_MUTED"], font=("Segoe UI", 9), anchor="ne")

    def _render_high_value_items(self):
        """Repaints the Recent High-Value Items card from
        self._high_value_items (core.recent_high_value_items() output).
        Rebuilds the row widgets from scratch each call - the list is
        short (top ~12 items) so this is cheap, and it keeps this in
        sync with icons arriving asynchronously without separate
        per-row update plumbing."""
        if not hasattr(self, "hvi_list_frame"):
            return
        c = self.colors
        for w in self.hvi_list_frame.winfo_children():
            w.destroy()

        if hasattr(self, "hvi_updated_label"):
            ts = core.load_cache().get("asset_calendar_updated_at", "")
            rel = core.format_relative_time(ts)
            self.hvi_updated_label.configure(text=f"Updated {rel}" if rel else "")

        items = self._high_value_items
        if not items:
            msg = ("No high-value items captured yet." if core.have_credentials("assetcalendar")
                   else "Not logged in yet. " + self._login_options_text() + ".")
            tk.Label(self.hvi_list_frame, text=msg, bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 9), anchor="w",
                     justify="left", wraplength=760).pack(fill="x")
            return

        grade_colors = {"6": c["ACCENT"], "5": c["POSITIVE"]}

        for i, it in enumerate(items):
            row = tk.Frame(self.hvi_list_frame, bg=c["SURFACE"])
            row.pack(fill="x", pady=(0 if i == 0 else 8, 0))
            if i > 0:
                tk.Frame(self.hvi_list_frame, bg=c["BORDER_SOFT"],
                        height=1).pack(fill="x", pady=(8, 0), before=row)

            icon_label = tk.Label(row, bg=c["SURFACE"])
            icon_label.pack(side="left", padx=(0, 12), pady=4)
            photo = self._item_icon_cache.get(it["item_id"])
            if photo:
                icon_label.configure(image=photo)
                icon_label.image = photo
            else:
                icon_label.configure(width=6, height=2)
                self._queue_item_icon(it["item_id"], it["image_url"])

            val_label = tk.Label(row, text=core.fmt_money(it["total_value"]),
                                 bg=c["SURFACE"], fg=c["POSITIVE"],
                                 font=("Segoe UI Semibold", 11), anchor="e")
            val_label.pack(side="right")

            name_col = tk.Frame(row, bg=c["SURFACE"])
            name_col.pack(side="left", fill="both", expand=True)
            name_text = it["name"] + (f"  ×{it['count']}" if it["count"] > 1 else "")
            tk.Label(name_col, text=name_text, bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI", 10), anchor="w").pack(fill="x", anchor="w")
            grade = it.get("grade")
            if grade:
                tk.Label(name_col, text=f"Grade {grade}", bg=c["SURFACE"],
                         fg=grade_colors.get(str(grade), c["FG_MUTED"]),
                         font=("Segoe UI", 8), anchor="w").pack(fill="x", anchor="w")

    # ------------------------------------------------------------------
    # Session tracking
    # ------------------------------------------------------------------
    def _session_tick(self):
        # Keeps the "Xh Ym ago" elapsed display current even if no new
        # match data comes in for a while - purely cosmetic (doesn't
        # touch stats), so only bother repainting when a session is
        # actually active and someone's looking at the Overview tab.
        if self.session_start is not None and self.active_section == "overview":
            self._refresh_session_card()
        self.root.after(60000, self._session_tick)

    def _start_session(self):
        self.session_start = datetime.now()
        _save_settings({
            "session_active": True,
            "session_start": self.session_start.isoformat(),
        })
        self._refresh_session_card()
        self._refresh_overlay_if_visible()
        self.set_status("Session started.")

    def _end_session(self):
        self.session_start = None
        _save_settings({"session_active": False, "session_start": None})
        self._refresh_session_card()
        self._refresh_overlay_if_visible()
        self.set_status("Session ended.")

    def _copy_session_summary(self):
        """Formats the CURRENT session's stats fresh (not whatever was
        last rendered on the card, which could be up to a minute stale
        thanks to _session_tick's update interval) and copies them as
        plain text, for pasting into Discord or wherever - the app
        already has a social angle (community leaderboard, best/worst
        squad-mate this week), so sharing a quick result is a natural
        fit rather than a stretch."""
        if self.session_start is None:
            return
        stats = core.session_stats(self.rows, self.session_start)
        started_str = self.session_start.strftime("%I:%M %p").lstrip("0")
        elapsed = datetime.now() - self.session_start
        hours, rem = divmod(int(elapsed.total_seconds()), 3600)
        minutes = rem // 60

        lines = [
            "Delta Force session summary",
            f"Started {started_str} ({hours}h {minutes}m)",
            f"Net: {core.fmt_money(stats['net_income'])}",
        ]
        best = stats["best_match"]
        if best:
            lines.append(f"Best raid: {core.fmt_money(best['net_income'])} "
                         f"· {best['map_name']}")
        lines.append(f"{stats['matches']} matches — "
                     f"{stats['wins']}W-{stats['losses']}L "
                     f"({stats['win_rate']:.1f}% win rate)")
        text = "\n".join(lines)

        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            # Tk defers clipboard ownership until the next idle cycle;
            # without this, quitting or losing focus right after copying
            # can drop the clipboard contents before another app reads
            # them.
            self.root.update_idletasks()
            self._show_toast("Copied", "Session summary copied to clipboard.")
        except tk.TclError:
            self.set_status("Couldn't copy to clipboard.")

    def _refresh_session_card(self):
        if not hasattr(self, "_session_inactive"):
            return
        c = self.colors

        if self.session_start is None:
            self._session_active_panel.pack_forget()
            self._session_inactive.pack(fill="x")
            return
        self._session_inactive.pack_forget()
        self._session_active_panel.pack(fill="x")

        started = self.session_start
        elapsed = datetime.now() - started
        hours, rem = divmod(int(elapsed.total_seconds()), 3600)
        minutes = rem // 60
        # %-I (no leading zero on the hour) is a glibc/BSD strftime
        # extension - it doesn't exist on Windows' C runtime and raises
        # exactly "ValueError: Invalid format string" there. %I always
        # gives a leading zero instead (01-12); .lstrip("0") drops it -
        # safe here specifically because %I never produces "00" the way
        # %H can, so there's nothing else a leading-zero-strip could
        # accidentally eat.
        started_str = started.strftime("%I:%M %p").lstrip("0")
        self.session_started_label.configure(
            text=f"Started {started_str} ({hours}h {minutes}m ago)")

        stats = core.session_stats(self.rows, self.session_start)
        net = stats["net_income"]
        self.session_net_label.configure(
            text=core.fmt_money(net),
            fg=c["POSITIVE"] if net >= 0 else c["NEGATIVE"])

        best = stats["best_match"]
        if best:
            self.session_best_label.configure(
                text=f"{core.fmt_money(best['net_income'])} · {best['map_name']}",
                fg=c["POSITIVE"] if best["net_income"] >= 0 else c["NEGATIVE"])
        else:
            # "0 Alloy", not a bare dash - matches NET's zero-state
            # instead of looking like the field is broken/empty, and the
            # matches line below makes clear this is "started, nothing
            # played yet" rather than actually having no data.
            self.session_best_label.configure(text="0 Alloy", fg=c["FG"])

        if stats["matches"] == 0:
            self.session_matches_label.configure(
                text="Tracking started. Stats appear after your next match.")
        else:
            self.session_matches_label.configure(
                text=f"{stats['matches']} matches — "
                     f"{stats['wins']}W-{stats['losses']}L "
                     f"({stats['win_rate']:.1f}% win rate)")

    def _build_profile_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["profile"] = frame

        self._section_heading(frame, "Profile",
                              "Pulled live from GetMyData — same numbers the game shows.")

        scroll_holder = tk.Frame(frame, bg=c["BG_TOP"])
        scroll_holder.pack(fill="both", expand=True)

        canvas = tk.Canvas(scroll_holder, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(scroll_holder, orient="vertical", command=canvas.yview)
        self.profile_inner = tk.Frame(canvas, bg=c["BG_TOP"])
        self.profile_inner.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        profile_inner_win = canvas.create_window(
            (0, 0), window=self.profile_inner, anchor="nw")
        # Missing until now, unlike every section built after this one
        # (Settings, Player Lookup): without this, the inner frame never
        # tracks the canvas's actual width, so it sits at whatever width
        # its own content happens to request and everything inside stays
        # that narrow regardless of how wide the window is - confirmed
        # directly from a wide-monitor screenshot showing the whole
        # Profile tab pinned to a narrow column with a large unused gap
        # next to it.
        canvas.bind("<Configure>",
                   lambda e: canvas.itemconfig(profile_inner_win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        # Pack the scrollbar before the canvas: with only the canvas
        # using expand=True, packing it first claims the *entire*
        # remaining cavity immediately, leaving the scrollbar a 0-width
        # sliver (present, but invisible and useless). Scrollbar-first
        # gives it its real width, and the canvas still expands to fill
        # whatever's left.
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        bind_mousewheel_to_canvas(canvas)

    def _build_maps_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["maps"] = frame

        self._section_heading(frame, "Maps",
                              "Where your profit comes from. Click a column to sort.")

        card = Card(frame, c, padding=(4, 4), radius=14, shadow=False)
        card.pack(fill="both", expand=True)

        map_columns = [
            ("map", "Map"), ("matches", "Matches"),
            ("wl", "W-L"), ("net", "Net Income"),
        ]

        self.maps_tree = ttk.Treeview(
            card.body, columns=tuple(cid for cid, _ in map_columns),
            show="headings")

        for col, _ in map_columns:
            anchor = "e" if col == "net" else (
                "center" if col in ("matches", "wl") else "w")
            self.maps_tree.heading(col, text="", anchor=anchor)
            self.maps_tree.column(col, anchor=anchor)
        self.maps_tree.column("map", width=280, anchor="w")
        self.maps_tree.column("matches", width=100, anchor="center")
        self.maps_tree.column("wl", width=100, anchor="center")
        self.maps_tree.column("net", width=180, anchor="e")

        make_sortable(self.maps_tree, map_columns, self._on_maps_sort,
                      initial_col=self.maps_sort_key,
                      initial_reverse=self.maps_sort_reverse)

        self.maps_tree.pack(fill="both", expand=True, side="left")
        scroll = ttk.Scrollbar(card.body, orient="vertical",
                                command=self.maps_tree.yview)
        self.maps_tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")

    def _build_operators_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["operators"] = frame

        self._section_heading(
            frame, "Operators",
            "What each operator has earned you, in Alloy. Click a column "
            "to sort, double-click a row to see its matches.")

        self.operators_summary = tk.Label(
            frame, text="", bg=c["BG_TOP"], fg=c["FG_MUTED"],
            font=("Segoe UI", 10), anchor="w")
        self.operators_summary.pack(fill="x", pady=(0, 10))

        card = Card(frame, c, padding=(4, 4), radius=14, shadow=False)
        card.pack(fill="both", expand=True)

        op_columns = [
            ("operator", "Operator"), ("matches", "Matches"), ("wl", "W-L"),
            ("winrate", "Win rate"), ("net", "Net Income"),
            ("avg", "Avg / Match"),
        ]
        self.operators_tree = ttk.Treeview(
            card.body, columns=tuple(cid for cid, _ in op_columns),
            show="headings")
        for col, _ in op_columns:
            anchor = "w" if col == "operator" else (
                "e" if col in ("net", "avg") else "center")
            self.operators_tree.heading(col, text="", anchor=anchor)
            self.operators_tree.column(col, anchor=anchor)
        self.operators_tree.column("operator", width=120, minwidth=100,
                                   anchor="w", stretch=True)
        self.operators_tree.column("matches", width=76, minwidth=70,
                                   anchor="center", stretch=False)
        self.operators_tree.column("wl", width=70, minwidth=64,
                                   anchor="center", stretch=False)
        self.operators_tree.column("winrate", width=80, minwidth=72,
                                   anchor="center", stretch=False)
        self.operators_tree.column("net", width=112, minwidth=100,
                                   anchor="e", stretch=False)
        self.operators_tree.column("avg", width=104, minwidth=96,
                                   anchor="e", stretch=False)

        make_sortable(self.operators_tree, op_columns, self._on_operators_sort,
                      initial_col=self.operators_sort_key,
                      initial_reverse=self.operators_sort_reverse)

        self.operators_tree.pack(fill="both", expand=True, side="left")
        scroll = ttk.Scrollbar(card.body, orient="vertical",
                               command=self.operators_tree.yview)
        self.operators_tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.operators_tree.bind("<Double-1>", self._on_operator_double_click)
        self.operators_tree.bind("<Configure>", self._fit_operator_columns)

    def _fit_operator_columns(self, event):
        """Show every column when there's room; on a narrow window drop the
        least important ones (average, then win rate) rather than clipping."""
        w = event.width
        if w >= 560:
            cols = ("operator", "matches", "wl", "winrate", "net", "avg")
        elif w >= 460:
            cols = ("operator", "matches", "wl", "winrate", "net")
        else:
            cols = ("operator", "matches", "wl", "net")
        tree = self.operators_tree
        if tuple(tree["displaycolumns"]) != cols:
            tree["displaycolumns"] = cols

    def _refresh_operators(self):
        tree = self.operators_tree
        tree.delete(*tree.get_children())
        groups = {}
        for r in self.rows:
            g = groups.setdefault(r.get("operator_name") or "Unknown",
                                  {"matches": 0, "wins": 0, "losses": 0,
                                   "net": 0})
            g["matches"] += 1
            g["net"] += r["net_income"]
            if r["result"] == "win":
                g["wins"] += 1
            elif r["result"] == "loss":
                g["losses"] += 1

        def rate(g):
            played = g["wins"] + g["losses"]
            return g["wins"] / played if played else 0.0

        def sort_val(item):
            name, g = item
            key = self.operators_sort_key
            if key == "operator":
                return name.lower()
            if key == "matches":
                return g["matches"]
            if key == "wl":
                return g["wins"] - g["losses"]
            if key == "winrate":
                return rate(g)
            if key == "avg":
                return g["net"] / g["matches"]
            return g["net"]

        ordered = sorted(groups.items(), key=sort_val,
                         reverse=self.operators_sort_reverse)

        def amount(n):                    # the summary line says "credits"
            return core.fmt_money(n).replace(" Alloy", "")

        if groups:
            total = sum(g["net"] for g in groups.values())
            count = len(groups)
            self.operators_summary.configure(
                text=f"{count} operator{'s' if count != 1 else ''}, "
                     f"{core.fmt_money(total)} total")
        else:
            self.operators_summary.configure(text="No matches yet.")

        highlight = self._highlight_operator
        self._highlight_operator = None
        seen_iid = None
        for i, (name, g) in enumerate(ordered):
            tags = ["even" if i % 2 == 0 else "odd",
                    "pos" if g["net"] >= 0 else "neg"]
            is_target = bool(highlight and name == highlight)
            if is_target:
                tags.append("highlight")
            iid = tree.insert("", "end", values=(
                name, g["matches"], f"{g['wins']}-{g['losses']}",
                f"{rate(g) * 100:.0f}%", amount(g["net"]),
                amount(g["net"] / g["matches"])), tags=tuple(tags))
            if is_target:
                seen_iid = iid

        tree.tag_configure("even", background=self.colors["SURFACE"])
        tree.tag_configure("odd", background=self.colors["SURFACE_ALT"])
        tree.tag_configure("pos", foreground=self.colors["POSITIVE"])
        tree.tag_configure("neg", foreground=self.colors["NEGATIVE"])
        tree.tag_configure("highlight",
                           background=self.colors["ACCENT_SOFT"],
                           foreground=self.colors["ACCENT_HI"])
        if seen_iid is not None:
            tree.see(seen_iid)

    def _on_operators_sort(self, col, reverse):
        self.operators_sort_key = col
        self.operators_sort_reverse = reverse
        self._refresh_operators()

    def _on_operator_double_click(self, event):
        row = self.operators_tree.identify_row(event.y)
        if not row:
            return
        self.search_var.set(self.operators_tree.item(row, "values")[0])
        self._show_section("matches")

    def _build_matches_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["matches"] = frame

        head_row = tk.Frame(frame, bg=c["BG_TOP"])
        head_row.pack(fill="x")
        self._section_heading(head_row, "Matches",
                              "Double-click a row for the squad breakdown. Click a column to "
                              "sort.")

        search_card = Card(frame, c, padding=(16, 10), radius=12, shadow=False)
        search_card.pack(fill="x", pady=(0, 18))
        tk.Label(search_card.body, text="⌕", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 13)).pack(side="left", padx=(0, 10))
        self.search_entry = tk.Entry(
            search_card.body, textvariable=self.search_var, bd=0,
            bg=c["SURFACE"], fg=c["FG"], insertbackground=c["FG"],
            font=("Segoe UI", 10), highlightthickness=0)
        self.search_entry.pack(side="left", fill="x", expand=True)

        card = Card(frame, c, padding=(4, 4), radius=14, shadow=False)
        card.pack(fill="both", expand=True)

        match_columns = [
            ("date", "Date / Time"), ("result", "Result"),
            ("kills", "Kills"), ("map", "Map"),
            ("operator", "Operator"), ("rank", "Rank"),
            ("net", "Net Income"),
        ]
        widths = {"date": 160, "result": 80, "kills": 90, "map": 220,
                  "operator": 130, "rank": 120, "net": 160}
        anchors = {"date": "w", "result": "center", "kills": "center",
                   "map": "w", "operator": "w", "rank": "w", "net": "e"}

        self.matches_tree = ttk.Treeview(
            card.body, columns=tuple(cid for cid, _ in match_columns),
            show="tree headings")
        self.matches_tree.heading("#0", text="", anchor="center")
        self.matches_tree.column("#0", width=44, minwidth=44, stretch=False,
                                  anchor="center")

        for col, _ in match_columns:
            self.matches_tree.heading(col, text="", anchor=anchors[col])
            self.matches_tree.column(col, width=widths[col], anchor=anchors[col])

        make_sortable(self.matches_tree, match_columns, self._on_matches_sort,
                      initial_col=self.matches_sort_key,
                      initial_reverse=self.matches_sort_reverse)

        self.matches_tree.pack(fill="both", expand=True, side="left")
        scroll = ttk.Scrollbar(card.body, orient="vertical",
                                command=self.matches_tree.yview)
        self.matches_tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")

        self.matches_tree.bind("<Double-1>", self._on_match_double_click)

        pager = tk.Frame(frame, bg=c["BG_TOP"])
        pager.pack(fill="x", pady=(12, 0))

        self.prev_btn = tk.Label(pager, text="◀ Prev", bg=c["SURFACE_ALT"],
                                 fg=c["FG"], font=("Segoe UI Semibold", 9),
                                 padx=14, pady=6, cursor="hand2")
        self.prev_btn.pack(side="left")
        self.prev_btn.bind("<Button-1>", lambda e: self._matches_page(-1))

        self.page_label = tk.Label(pager, text="Page 1 of 1",
                                   bg=c["BG_TOP"], fg=c["FG_DIM"],
                                   font=("Segoe UI", 10))
        self.page_label.pack(side="left", padx=16)

        self.next_btn = tk.Label(pager, text="Next ▶", bg=c["SURFACE_ALT"],
                                 fg=c["FG"], font=("Segoe UI Semibold", 9),
                                 padx=14, pady=6, cursor="hand2")
        self.next_btn.pack(side="left")
        self.next_btn.bind("<Button-1>", lambda e: self._matches_page(+1))

        tk.Label(pager, text="Per page:", bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9)).pack(side="right", padx=(0, 6))
        self.page_size_var = tk.StringVar(value=str(self.matches_page_size))
        size_combo = ttk.Combobox(pager, textvariable=self.page_size_var,
                                  values=("50", "100", "250", "All"),
                                  state="readonly", width=6)
        size_combo.bind("<<ComboboxSelected>>",
                        lambda e: self._on_page_size_changed())
        size_combo.pack(side="right")

        self.match_count_label = tk.Label(pager, text="", bg=c["BG_TOP"],
                                          fg=c["FG_MUTED"],
                                          font=("Segoe UI", 9))
        self.match_count_label.pack(side="right", padx=(0, 16))

        self.prev_btn._enabled = False
        self.next_btn._enabled = False

    # ------------------------------------------------------------------
    # Community section
    # ------------------------------------------------------------------
    def _build_community_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["community"] = frame

        self._section_heading(
            frame, "Community",
            "See how your stats stack up against other opted-in players.")

        # Scrollable, matching every other section: the leaderboard table
        # below has its own expand=True and native Treeview scrolling,
        # but without this outer wrapper the status card + leaderboard
        # together could still overflow a shorter window with nothing
        # able to reach the bottom - the same failure mode the Overview
        # tab had before it got this same fix.
        scroll_holder = tk.Frame(frame, bg=c["BG_TOP"])
        scroll_holder.pack(fill="both", expand=True)

        canvas = tk.Canvas(scroll_holder, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(scroll_holder, orient="vertical",
                               command=canvas.yview)
        inner = tk.Frame(canvas, bg=c["BG_TOP"])
        inner_win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                  lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                   lambda e: canvas.itemconfig(inner_win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        bind_mousewheel_to_canvas(canvas)

        # ---- Account status card ----
        status_card = Card(inner, c, padding=(22, 18), radius=14)
        status_card.pack(fill="x", pady=(0, 16))

        # Two mutually-exclusive panels (not linked / linked), toggled by
        # _refresh_community_status_ui() rather than rebuilt each time.
        self._community_not_linked = tk.Frame(status_card.body, bg=c["SURFACE"])
        _join_label = tk.Label(
            self._community_not_linked,
            text="Join with your Delta Force login. Only your Overview totals "
                 "are shared, under your in-game nickname.",
            bg=c["SURFACE"], fg=c["FG_DIM"], font=("Segoe UI", 10),
            anchor="w", justify="left", wraplength=700)
        _join_label.pack(fill="x", pady=(0, 12))
        # Force this label's wrapped layout to fully resolve before the
        # canvas-based button below is created - packing them back to
        # back without a settle point occasionally produced visibly
        # corrupted (chunks-of-text-dropped) wrapped text under the
        # X11/Xvfb environment used to test this build; harmless either
        # way, so leaving it in as cheap insurance.
        self.root.update_idletasks()
        self.community_link_btn = self._pill_button(
            self._community_not_linked, "Join Leaderboard",
            self.start_community_join, primary=True)
        self.community_link_btn.pack(anchor="w")

        self._community_linked = tk.Frame(status_card.body, bg=c["SURFACE"])
        name_row = tk.Frame(self._community_linked, bg=c["SURFACE"])
        name_row.pack(fill="x")
        self.community_name_label = tk.Label(
            name_row, text="—", bg=c["SURFACE"], fg=c["FG"],
            font=("Segoe UI Semibold", 13), anchor="w")
        self.community_name_label.pack(side="left")
        # Static, not dynamically updated: this pill only ever renders
        # while _community_linked itself is showing, which only happens
        # when the person IS linked - "Linked" is the only value it
        # could show here, so it doesn't need rebuilding on state change
        # the way community_name_label's text does.
        status_pill(name_row, c, "Linked", "good").pack(
            side="left", padx=(8, 0))

        opt_row = tk.Frame(self._community_linked, bg=c["SURFACE"])
        opt_row.pack(fill="x", pady=(10, 0))
        self.community_optin_var = tk.BooleanVar(value=False)
        self._toggle_row(opt_row, "Show my stats and recent matches on the "
                         "public leaderboard", self.community_optin_var,
                         self._on_community_optin_toggle,
                         pack_opts={"side": "left"})

        auto_row = tk.Frame(self._community_linked, bg=c["SURFACE"])
        auto_row.pack(fill="x", pady=(4, 0))
        self.community_autosync_var = tk.BooleanVar(
            value=self.settings.get("community_auto_sync", True))
        self._toggle_row(auto_row, "Keep my stats updated after each refresh", self.community_autosync_var,
                         self._on_community_autosync_toggle,
                         pack_opts={"side": "left"})

        btn_row = tk.Frame(self._community_linked, bg=c["SURFACE"])
        btn_row.pack(fill="x", pady=(14, 0))
        self.community_sync_btn = self._pill_button(
            btn_row, "Sync My Stats Now", self.start_community_sync,
            primary=True)
        self.community_sync_btn.pack(side="left", padx=(0, 8))
        self.community_unlink_btn = self._pill_button(
            btn_row, "Leave Leaderboard", self.start_community_unlink,
            primary=False)
        self.community_unlink_btn.pack(side="left")

        self.community_status_label = tk.Label(
            status_card.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="w", wraplength=740, justify="left")
        # Not packed here - _refresh_community_status_ui() (called at the
        # end of this method) owns packing order for the whole card, so
        # this label always ends up below whichever content frame is
        # showing instead of racing it.

        # ---- Leaderboard ----
        board_head = tk.Frame(inner, bg=c["BG_TOP"])
        board_head.pack(fill="x", pady=(0, 10))
        self.community_board_title = tk.Label(
            board_head, text="Leaderboard", bg=c["BG_TOP"], fg=c["FG"],
            font=("Segoe UI Semibold", 14))
        self.community_board_title.pack(side="left")
        self.community_refresh_btn = self._pill_button(
            board_head, "Refresh", self.start_community_leaderboard_fetch,
            primary=False)
        self.community_refresh_btn.pack(side="right")
        self.community_period_var = tk.StringVar(value="All-Time")
        period_combo = ttk.Combobox(
            board_head, textvariable=self.community_period_var,
            values=["All-Time", "Today"], state="readonly", width=9)
        period_combo.pack(side="right", padx=(0, 10))
        period_combo.bind("<<ComboboxSelected>>",
                          lambda e: self._on_community_period_change())
        self.community_period_note = tk.Label(
            inner, text="", bg=c["BG_TOP"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="w", justify="left")
        self.community_period_note.bind(
            "<Configure>", lambda e: e.widget.configure(wraplength=e.width))

        board_card = Card(inner, c, padding=(4, 4), radius=14, shadow=False)
        board_card.pack(fill="both", expand=True)
        self.community_board_card = board_card  # the daily note packs just above it

        columns = [
            ("rank", "#"), ("player", "Player"), ("net", "Net Income"),
            ("matches", "Matches"), ("wl", "W-L"), ("winrate", "Win Rate"),
            ("map", "Best Map"), ("operator", "Best Operator"),
        ]
        # These add up to ~600px: the space the table actually gets at
        # normal window sizes (the previous set added up to ~750px, so
        # headers and the "credits" suffix were being cut off). stretch=True
        # below lets them grow into a wider window instead.
        widths = {"rank": 28, "player": 96, "net": 104, "matches": 66,
                  "wl": 46, "winrate": 66, "map": 84, "operator": 100}
        anchors = {"rank": "center", "player": "w", "net": "e",
                   "matches": "center", "wl": "center", "winrate": "center",
                   "map": "w", "operator": "w"}

        self.community_tree = ttk.Treeview(
            board_card.body, columns=tuple(cid for cid, _ in columns),
            show="headings")
        for cid, _ in columns:
            self.community_tree.heading(cid, text="", anchor=anchors[cid])
            self.community_tree.column(cid, width=widths[cid],
                                       anchor=anchors[cid], stretch=True)
        make_sortable(self.community_tree, columns, self._on_community_sort,
                      initial_col="net", initial_reverse=True)
        self.community_tree.pack(fill="both", expand=True, side="left")
        self.community_tree.bind("<Double-1>", self._on_community_row_double_click)
        # Every other clickable thing in the app sets this (buttons, rail
        # rows) - the leaderboard didn't, from before double-click did
        # anything here. Hovering over a specific ROW rather than the
        # whole tree, so it doesn't fire over empty space below the rows.
        self.community_tree.bind(
            "<Motion>",
            lambda e: self.community_tree.configure(
                cursor="hand2" if self.community_tree.identify_row(e.y) else "arrow"))

        board_scroll = ttk.Scrollbar(board_card.body, orient="vertical",
                                     command=self.community_tree.yview)
        self.community_tree.configure(yscrollcommand=board_scroll.set)
        board_scroll.pack(side="right", fill="y")

        self._refresh_community_status_ui()

    def _refresh_community_status_ui(self):
        if not hasattr(self, "_community_not_linked"):
            return

        # Always start from a clean slate and re-pack in the right order -
        # otherwise re-showing a frame after pack_forget() appends it to
        # the END of the pack order, landing it below (or above) widgets
        # it shouldn't, depending on what else got (re)packed since.
        self._community_not_linked.pack_forget()
        self._community_linked.pack_forget()
        self.community_status_label.pack_forget()

        if not comm.SERVER_URL:
            self.community_link_btn.set_state("disabled")
            self.community_status_label.configure(
                text="Community features aren't available in this version.")
            self.community_status_label.pack(fill="x")
            return

        if comm.is_linked():
            self._community_linked.pack(fill="x")
            account = comm.load_account() or {}
            self.community_name_label.configure(
                text=f"Linked as {account.get('display_name', 'Player')}")
            status = self._community_status or {}
            self.community_optin_var.set(bool(status.get("opted_in", False)))
        else:
            self.community_link_btn.set_state(
                "disabled" if self._community_busy else "normal")
            self._community_not_linked.pack(fill="x")

        self.community_status_label.configure(text="")
        self.community_status_label.pack(fill="x", pady=(12, 0))

    def _on_community_sort(self, col, reverse):
        self.community_sort_key = col
        self.community_sort_reverse = reverse
        self._render_community_leaderboard()

    # ------------------------------------------------------------------
    # Player profile viewer (double-click a leaderboard row)
    # ------------------------------------------------------------------
    def _on_community_row_double_click(self, event):
        iid = self.community_tree.identify_row(event.y)
        if not iid or not iid.startswith("pid"):
            return  # a row with no player_id (shouldn't happen for a real server reply)
        try:
            player_id = int(iid[3:])
        except ValueError:
            return
        self._open_player_profile(player_id)

    def _open_player_profile(self, player_id: int):
        """A read-only window showing another opted-in player's synced
        match history. Deliberately simpler than _open_match_detail's
        rich per-match view (squad list, kill breakdown, etc.) - we only
        ever have the narrow set of fields the server accepts for
        someone else's matches (see server/app.py's MatchRow), not the
        full raw match data we have for our own."""
        if player_id in self._player_profile_windows:
            try:
                self._player_profile_windows[player_id].lift()
                return
            except tk.TclError:
                pass

        c = self.colors
        win = tk.Toplevel(self.root)
        win.title("Player Profile")
        win.configure(bg=c["BG_TOP"])
        win.geometry("760x620")
        win.minsize(560, 400)
        self._player_profile_windows[player_id] = win
        win.protocol("WM_DELETE_WINDOW", lambda: (
            self._player_profile_windows.pop(player_id, None), win.destroy()))

        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - 760) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - 620) // 2)
        win.geometry(f"760x620+{x}+{y}")

        loading = tk.Label(win, text="Loading match history...", bg=c["BG_TOP"],
                           fg=c["FG_MUTED"], font=("Segoe UI", 11))
        loading.pack(pady=48)

        def worker():
            name, matches = comm.fetch_player_matches(player_id)
            self.msg_queue.put(("player_matches_done", (player_id, name, matches)))
        threading.Thread(target=worker, daemon=True).start()

    def _populate_player_profile(self, win, player_id: int, name, matches: list):
        c = self.colors
        for w in win.winfo_children():
            w.destroy()

        if name is None:
            win.title("Player Profile")
            tk.Label(win, text="Couldn't load this player.", bg=c["BG_TOP"],
                     fg=c["NEGATIVE"], font=("Segoe UI", 11)).pack(pady=48)
            tk.Label(win, text="They may have left the leaderboard, or the server is "
                               "unreachable.",
                     bg=c["BG_TOP"], fg=c["FG_MUTED"], font=("Segoe UI", 9)
                     ).pack()
            return

        win.title(f"{name} — Player Profile")

        header = tk.Frame(win, bg=c["BG_TOP"], padx=20, pady=16)
        header.pack(fill="x")
        tk.Label(header, text=name, bg=c["BG_TOP"], fg=c["FG"],
                 font=("Segoe UI Semibold", 16), anchor="w").pack(fill="x")

        net_total = sum(m.get("net_income", 0) for m in matches)
        wins = sum(1 for m in matches if m.get("result") == "win")
        losses = sum(1 for m in matches if m.get("result") == "loss")
        summary = (f"{len(matches)} matches shown (most recent, up to 200) — "
                  f"net {core.fmt_money(net_total)} — {wins}W-{losses}L")
        tk.Label(header, text=summary, bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(4, 0))

        if not matches:
            tk.Label(win, text="No synced matches yet.", bg=c["BG_TOP"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 10)).pack(pady=32)
            return

        body = tk.Frame(win, bg=c["BG_TOP"], padx=20, pady=16)
        body.pack(fill="both", expand=True)

        columns = [("date", "Date"), ("map", "Map"), ("operator", "Operator"),
                  ("result", "Result"), ("net", "Net Income")]
        widths = {"date": 150, "map": 180, "operator": 130, "result": 80, "net": 140}
        anchors = {"date": "w", "map": "w", "operator": "w",
                  "result": "center", "net": "e"}

        tree = ttk.Treeview(body, columns=tuple(cid for cid, _ in columns),
                            show="headings")
        for cid, label in columns:
            tree.heading(cid, text=label, anchor=anchors[cid])
            tree.column(cid, width=widths[cid], anchor=anchors[cid], stretch=True)
        tree.pack(fill="both", expand=True, side="left")
        scroll = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")

        for i, m in enumerate(matches):
            date_str = m.get("match_time", "")
            try:
                date_str = (datetime.fromisoformat(date_str)
                           .strftime("%b %d, %I:%M %p").replace(" 0", " "))
            except (ValueError, TypeError):
                pass  # keep the raw string rather than show nothing
            net = m.get("net_income", 0)
            stripe = "even" if i % 2 == 0 else "odd"
            tree.insert("", "end", values=(
                date_str, m.get("map_name") or "—", m.get("operator_name") or "—",
                (m.get("result") or "?").upper(),
                f"{'+' if net >= 0 else ''}{net:,}",
            ), tags=(stripe, "pos" if net >= 0 else "neg"))

        # Same tag names/colors as the Matches tab, for the same reason
        # that tab uses them: a quick color scan matters more here than
        # column alignment, since this is someone glancing through
        # another player's history, not studying their own.
        tree.tag_configure("even", background=c["SURFACE"])
        tree.tag_configure("odd", background=c["SURFACE_ALT"])
        tree.tag_configure("pos", foreground=c["POSITIVE"])
        tree.tag_configure("neg", foreground=c["NEGATIVE"])

    def _render_community_leaderboard(self):
        if not hasattr(self, "community_tree"):
            return
        tree = self.community_tree
        for iid in tree.get_children():
            tree.delete(iid)

        def row_net(p):
            # Daily rows carry net_income; all-time rows net_income_all_time.
            return p.get("net_income", p.get("net_income_all_time", 0))

        daily = self.community_period == "daily"
        self.community_board_title.configure(
            text="Today's Leaderboard" if daily else "Leaderboard")
        if daily:
            meta = self._community_meta or {}
            resets_at = meta.get("resets_at")
            left = self._format_time_until(resets_at)
            when = self._format_local_clock(resets_at)
            note = "Ranked on today's matches only - one shared day for everyone."
            if when:
                note += f" Resets at {when} your time" + (f" (in {left})." if left else ".")
            personal = self._daily_status_line(self._community_leaderboard, meta)
            if personal:
                note += "\n" + personal
            self.community_period_note.configure(text=note)
            self.community_period_note.pack(fill="x", pady=(0, 8),
                                            before=self.community_board_card)
        else:
            self.community_period_note.pack_forget()

        key_fns = {
            "player": lambda p: (p.get("display_name") or "").lower(),
            "net": row_net,
            "matches": lambda p: p.get("matches", 0),
            "wl": lambda p: p.get("wins", 0) - p.get("losses", 0),
            "winrate": lambda p: p.get("win_rate", 0),
            "map": lambda p: (p.get("best_map") or "").lower(),
            "operator": lambda p: (p.get("best_operator") or "").lower(),
        }
        keyfn = key_fns.get(self.community_sort_key, key_fns["net"])
        rows = sorted(self._community_leaderboard, key=keyfn,
                      reverse=self.community_sort_reverse)

        for i, p in enumerate(rows, start=1):
            pid = p.get("player_id")
            # "pidN" rather than the bare id: Treeview iids are also
            # matched against tag/selector strings elsewhere, and keeping
            # this namespaced avoids ever colliding with some other
            # feature's own iid scheme on the same tree in the future.
            iid = f"pid{pid}" if pid is not None else f"row{i}"
            tree.insert("", "end", iid=iid, values=(
                i,
                p.get("display_name") or "—",
                f"{int(row_net(p)):,}",  # bare number: "credits" on every row just clipped
                p.get("matches", 0),
                f"{p.get('wins', 0)}-{p.get('losses', 0)}",
                f"{p.get('win_rate', 0):.1f}%",
                p.get("best_map") or "—",
                p.get("best_operator") or "—",
            ))

    # ------------------------------------------------------------------
    # Player Lookup section (deltaforceapi.com - third-party, kept
    # visually and architecturally separate from the official-API data
    # everywhere else in this app)
    # ------------------------------------------------------------------
    def _build_lookup_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["lookup"] = frame

        self._section_heading(
            frame, "Player Lookup",
            "Look up any player's combat stats and stash value by name or "
            "in-game ID. Works for teammates, opponents, or yourself.")

        scroll_holder = tk.Frame(frame, bg=c["BG_TOP"])
        scroll_holder.pack(fill="both", expand=True)
        canvas = tk.Canvas(scroll_holder, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(scroll_holder, orient="vertical",
                               command=canvas.yview)
        inner = tk.Frame(canvas, bg=c["BG_TOP"])
        inner_win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                  lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                   lambda e: canvas.itemconfig(inner_win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        bind_mousewheel_to_canvas(canvas)

        # ---- search bar (same visual pattern as the Matches tab's own) ----
        search_card = Card(inner, c, padding=(16, 10), radius=12, shadow=False)
        search_card.pack(fill="x", pady=(0, 6), padx=(0, 6))
        tk.Label(search_card.body, text="⌕", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 13)).pack(side="left", padx=(0, 10))
        self.lookup_search_var = tk.StringVar()
        self.lookup_entry = tk.Entry(
            search_card.body, textvariable=self.lookup_search_var, bd=0,
            bg=c["SURFACE"], fg=c["FG"], insertbackground=c["FG"],
            font=("Segoe UI", 10), highlightthickness=0)
        self.lookup_entry.pack(side="left", fill="x", expand=True)
        self.lookup_entry.bind("<Return>", lambda e: self._start_player_search())
        self.lookup_search_btn = self._pill_button(
            search_card.body, "Search", self._start_player_search, primary=True)
        self.lookup_search_btn.pack(side="left", padx=(10, 0))

        # ---- recent searches (clickable, re-uses the client's own cache
        # so re-clicking one is instant - no new request) ----
        self.lookup_recent_row = tk.Frame(inner, bg=c["BG_TOP"])
        self.lookup_recent_row.pack(fill="x", pady=(0, 18), padx=(0, 6))
        self._lookup_recent_names = []  # most-recent-first, deduped

        # ---- results: one Frame holding whichever state is current
        # (empty/loading/not-found/not-configured/a real result), rebuilt
        # from scratch on every render - this card's whole content
        # differs enough per state (field count, layout) that patching
        # specific widgets in place would be more code than it's worth
        # for something that only re-renders on an explicit search. ----
        self.lookup_results_card = Card(inner, c, padding=(22, 18), radius=14)
        self.lookup_results_card.pack(fill="x", padx=(0, 6))
        self._render_lookup_empty("Search a name or in-game ID above to see their stats.")

    def _render_lookup_empty(self, message: str, is_error: bool = False):
        c = self.colors
        for w in self.lookup_results_card.body.winfo_children():
            w.destroy()
        tk.Label(self.lookup_results_card.body, text=message,
                 bg=c["SURFACE"], fg=c["NEGATIVE"] if is_error else c["FG_MUTED"],
                 font=("Segoe UI", 10), anchor="w", justify="left",
                 wraplength=700).pack(fill="x")

    def _render_lookup_recent(self):
        c = self.colors
        for w in self.lookup_recent_row.winfo_children():
            w.destroy()
        if not self._lookup_recent_names:
            return
        tk.Label(self.lookup_recent_row, text="Recent:", bg=c["BG_TOP"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 9)).pack(side="left",
                                                               padx=(0, 8))
        for name in self._lookup_recent_names[:6]:
            btn = self._pill_button(
                self.lookup_recent_row, name,
                lambda n=name: self._start_player_search(n), primary=False)
            btn.pack(side="left", padx=(0, 6))

    def _start_player_search(self, name: str = None):
        name = (name if name is not None else self.lookup_search_var.get()).strip()
        if not name:
            return
        if not thirdparty_mod.player_lookup_configured():
            self._render_lookup_empty(
                "Player Lookup isn't available in this version.",
                is_error=True)
            return
        self.lookup_search_var.set(name)
        self.lookup_search_btn.set_state("disabled")
        self._render_lookup_empty(f"Searching for \"{name}\"...")
        threading.Thread(target=self._player_search_worker,
                         args=(name,), daemon=True).start()

    def _player_search_worker(self, name: str):
        result = thirdparty_mod.search_player(name)
        self.msg_queue.put(("player_search_done", (name, result)))

    # Seconds to wait before each automatic retry after a warm-up comes
    # back with nothing. Spread out on purpose: the common cause is this
    # service's own queue still processing a player it hasn't seen
    # before ("a few minutes"), so hammering it every few seconds would
    # just be rude and wouldn't help. After the last one it stops until
    # the person asks again via Refresh Profile.
    _THIRDPARTY_RETRY_DELAYS = (20, 45, 90, 180, 300)

    def _thirdparty_has_data(self) -> bool:
        r = self._thirdparty_profile_data
        return bool(r and (r.get("stats") or r.get("stash")))

    def _linked_nickname(self):
        return ((self.profile_data or {}).get("player_info") or {}).get("nickname")

    def _maybe_start_thirdparty_warmup(self, manual: bool = False):
        """Starts fetching the linked user's extended stats.

        Automatic (manual=False): fires once per session, as soon as the
        nickname is known (from cache at startup, or a first-ever profile
        fetch). Not repeated on every profile refresh - the point is an
        early warm-up of this service's analysis queue.

        manual=True is the profile-refresh path: if extended stats
        still haven't loaded, try again now and restart the retry
        backoff. This exists because the card used to tell people to
        "try refreshing the profile" while refreshing did nothing at all
        - the one-shot flag blocked it, so a single failed or still-
        queued first request left the card stuck until the app was
        restarted. If stats are already loaded there's nothing to
        recover, so it does nothing (no extra requests on every refresh).
        """
        if not thirdparty_mod.player_lookup_configured():
            return
        nickname = self._linked_nickname()
        if not nickname or self._thirdparty_warmup_inflight:
            return
        if manual:
            if self._thirdparty_has_data():
                return
            self._thirdparty_warmup_attempts = 0
        elif self._thirdparty_warmup_started:
            return
        elif not thirdparty_mod.auto_warmup_allowed():
            return          # PLAYERAPI_AUTO_WARMUP = False: only on Refresh Profile
        self._thirdparty_warmup_started = True
        self._begin_thirdparty_fetch(nickname)

    def _begin_thirdparty_fetch(self, nickname: str):
        self._cancel_thirdparty_retry()
        self._thirdparty_warmup_inflight = True
        threading.Thread(target=self._thirdparty_warmup_worker,
                         args=(nickname,), daemon=True).start()

    def _thirdparty_warmup_worker(self, nickname: str):
        result = thirdparty_mod.search_player(nickname)
        self.msg_queue.put(("thirdparty_profile_done", result))

    def _cancel_thirdparty_retry(self):
        if self._thirdparty_retry_after is not None:
            try:
                self.root.after_cancel(self._thirdparty_retry_after)
            except Exception:
                pass
            self._thirdparty_retry_after = None

    def _schedule_thirdparty_retry(self):
        if self._thirdparty_warmup_attempts >= len(self._THIRDPARTY_RETRY_DELAYS):
            return    # gave up for now; Refresh Profile starts it over
        delay = self._THIRDPARTY_RETRY_DELAYS[self._thirdparty_warmup_attempts]
        self._thirdparty_warmup_attempts += 1
        self._cancel_thirdparty_retry()
        self._thirdparty_retry_after = self.root.after(
            int(delay * 1000), self._retry_thirdparty_fetch)

    def _retry_thirdparty_fetch(self):
        self._thirdparty_retry_after = None
        nickname = self._linked_nickname()
        if (self._thirdparty_has_data() or self._thirdparty_warmup_inflight
                or not nickname or not thirdparty_mod.player_lookup_configured()):
            return
        self._begin_thirdparty_fetch(nickname)

    def _on_thirdparty_profile_done(self, result):
        self._thirdparty_warmup_inflight = False
        self._thirdparty_warmup_responded = True
        if result and (result.get("stats") or result.get("stash")):
            self._thirdparty_profile_data = result
            self._thirdparty_warmup_attempts = 0
        elif not self._thirdparty_has_data():
            # Nothing to show yet: remember what came back (None, or a
            # player that was found but has no stats yet) and try again
            # later.
            self._thirdparty_profile_data = result
            if thirdparty_mod.retry_worthwhile():
                self._schedule_thirdparty_retry()
        # else: a refresh came back empty while good data is already on
        # screen - keep showing the good data, don't wipe it.
        if self.active_section == "profile":
            self._render_profile()

    def _build_thirdparty_stats_body(self, parent, result):
        """Every deltaforceapi.com stat, grouped into labeled sections -
        shared by the Player Lookup page and the Profile tab's Extended
        Stats card, both of which show the exact same full breakdown
        (only the overlay's condensed view stays deliberately short, see
        its own show_result). Grouping these rather than one flat 38-cell
        grid is what keeps "all the stats" actually readable - mirrors
        the sectioning the official-API profile cards already use
        elsewhere in this app (PLAYER/RANK/COMBAT/ECONOMY/TEAM), down to
        reusing its own "(Low/Med/High Tier)" style for the per-
        difficulty breakdown rather than inventing a different format
        for the same kind of data.
        """
        c = self.colors
        stats = result.get("stats") or {}
        stash = result.get("stash") or {}

        def section(title, cells):
            if not cells:
                return
            tk.Label(parent, text=title, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8, "bold"), anchor="w").pack(
                fill="x", pady=(14, 8))
            grid = tk.Frame(parent, bg=c["SURFACE"])
            grid.pack(fill="x")
            for i, (label, value) in enumerate(cells):
                col = tk.Frame(grid, bg=c["SURFACE"])
                col.grid(row=i // 3, column=i % 3, sticky="w",
                        padx=(0, 28), pady=(0, 10))
                tk.Label(col, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                         font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
                tk.Label(col, text=value, bg=c["SURFACE"], fg=c["FG"],
                         font=("Segoe UI Semibold", 13), anchor="w").pack(fill="x")

        if not stats and not stash:
            return False

        if stats:
            # Deliberately NOT every field search_player() returns - the
            # official-API profile cards above already show Total
            # Matches, Play Time, Current Rank Score, Kills, K/D by
            # tier, Hit Rate, Headshot Rate, Revives, and all three
            # extraction-value figures, each from a different snapshot
            # than this third-party source's, so the same concept shown
            # twice with two slightly different numbers read as
            # confusing duplicates rather than useful detail (confirmed
            # directly from a real screenshot: e.g. K/D by tier appeared
            # identically in both places). Every field kept here is
            # something the official cards genuinely don't show at all.
            section("MATCHES", [
                ("EXTRACTED", f"{stats['matches_extracted']:,}"),
                ("LOST", f"{stats['matches_lost']:,}"),
                ("QUIT", f"{stats['matches_quit']:,}"),
                ("EXTRACTION RATE", f"{stats['extraction_rate'] * 100:.0f}%"),
            ])
            section("COMBAT", [
                ("K/D RATIO", f"{stats['kd_ratio']:.2f}"),
                ("TOTAL DEATHS", f"{stats['total_deaths']:,}"),
                ("KILLS (LOW TIER)", f"{stats['kills_easy']:,}"),
                ("KILLS (MED TIER)", f"{stats['kills_medium']:,}"),
                ("KILLS (HIGH TIER)", f"{stats['kills_hard']:,}"),
                ("DEATHS (LOW TIER)", f"{stats['deaths_easy']:,}"),
                ("DEATHS (MED TIER)", f"{stats['deaths_medium']:,}"),
                ("DEATHS (HIGH TIER)", f"{stats['deaths_hard']:,}"),
            ])
            section("ACCURACY", [
                ("BULLETS DISCHARGED", f"{stats['bullets_discharged']:,}"),
                ("BULLETS HIT", f"{stats['bullets_hit']:,}"),
                ("BULLETS MISSED", f"{stats['bullets_missed']:,}"),
                ("BULLETS PER KNOCK", f"{stats['bullets_per_knock']:.1f}"),
                ("HIT BULLETS PER KNOCK", f"{stats['bullets_hit_per_knock']:.1f}"),
            ])
            section("KNOCKS", [
                ("KNOCKED", f"{stats['knocked_count']:,}"),
                ("HEADSHOT KNOCKS", f"{stats['knocked_headshots']:,}"),
            ])
            section("TEAM PLAY", [
                ("PICKUPS", f"{stats['pickups']:,}"),
            ])
            section("SCORES", [
                ("COMBAT", f"{stats['score_combat']:,}"),
                ("SURVIVAL", f"{stats['score_survival']:,}"),
                ("CO-OP", f"{stats['score_coop']:,}"),
                ("SEARCH", f"{stats['score_search']:,}"),
                ("WEALTH", f"{stats['score_wealth']:,}"),
            ])

        if stash:
            tk.Label(parent, text="STASH VALUE", bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                     anchor="w").pack(fill="x", pady=(14, 8))
            stash_grid = tk.Frame(parent, bg=c["SURFACE"])
            stash_grid.pack(fill="x")
            for i, (label, key) in enumerate([("Liquid", "liquid"), ("Fixed", "fixed"),
                                              ("Collection", "collection"), ("Net", "net")]):
                col = tk.Frame(stash_grid, bg=c["SURFACE"])
                col.grid(row=i // 2, column=i % 2, sticky="w",
                        padx=(0, 40), pady=(0, 8))
                tk.Label(col, text=label.upper(), bg=c["SURFACE"],
                         fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                         anchor="w").pack(fill="x")
                tk.Label(col, text=core.fmt_money(stash.get(key, 0)),
                         bg=c["SURFACE"],
                         fg=c["ACCENT"] if key == "net" else c["FG"],
                         font=("Segoe UI Semibold", 12), anchor="w").pack(fill="x")
        return True

    @staticmethod
    def _format_play_time(seconds: int) -> str:
        seconds = int(seconds or 0)
        hours, rem = divmod(seconds, 3600)
        minutes = rem // 60
        return f"{hours}h {minutes}m"

    def _render_lookup_result(self, searched_name: str, result):
        c = self.colors
        self.lookup_search_btn.set_state("normal")

        if result is None:
            self._render_lookup_empty(
                thirdparty_mod.failure_message(searched_name), is_error=True)
            return

        if searched_name.lower() in [n.lower() for n in self._lookup_recent_names]:
            self._lookup_recent_names = [n for n in self._lookup_recent_names
                                         if n.lower() != searched_name.lower()]
        self._lookup_recent_names.insert(0, result["name"])
        self._render_lookup_recent()

        body = self.lookup_results_card.body
        for w in body.winfo_children():
            w.destroy()

        header = tk.Frame(body, bg=c["SURFACE"])
        header.pack(fill="x")
        tk.Label(header, text=result["name"], bg=c["SURFACE"], fg=c["FG"],
                 font=("Segoe UI Semibold", 16), anchor="w").pack(side="left")
        sub_bits = [f"Ops Lv.{result['level_operations']}",
                   f"Warfare Lv.{result['level_warfare']}"]
        tk.Label(header, text="  ·  ".join(sub_bits), bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 9)).pack(
            side="left", padx=(10, 0))

        tk.Frame(body, bg=c["BORDER_SOFT"], height=1).pack(
            fill="x", pady=(14, 14))

        if result.get("_partial_note"):
            tk.Label(body, text=result["_partial_note"], bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 9), anchor="w",
                     justify="left", wraplength=700).pack(fill="x", pady=(0, 10))
        has_data = self._build_thirdparty_stats_body(body, result)
        if has_data:
            self._build_lookup_extras(body, result)
        if not has_data:
            tk.Label(body, text=result.get("_no_stats_note") or
                                "No stats yet for this player. Try again shortly.",
                     bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 9),
                     anchor="w", justify="left", wraplength=700).pack(
                fill="x", pady=(0, 14))

    # ------------------------------------------------------------------
    # Price Alerts (deltaforceapi.com item search + auction prices)
    # ------------------------------------------------------------------
    ALERT_POLL_SECONDS = 60

    def _build_alerts_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["alerts"] = frame
        # A theme change rebuilds every widget, so anything pointing at
        # the old ones has to be dropped.
        self._alert_selected_item = None
        self._alert_selected_price = None
        self._alert_search_results = {}
        self._alert_search_seq = 0

        self._section_heading(
            frame, "Price Alerts",
            "Pick an item and a price. You'll be notified when its auction "
            "price drops to it. Prices can trail the live auction slightly.")

        scroll_holder = tk.Frame(frame, bg=c["BG_TOP"])
        scroll_holder.pack(fill="both", expand=True)
        canvas = tk.Canvas(scroll_holder, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(scroll_holder, orient="vertical",
                               command=canvas.yview)
        inner = tk.Frame(canvas, bg=c["BG_TOP"])
        inner_win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfig(inner_win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        bind_mousewheel_to_canvas(canvas)

        # ---- 1. search ----
        search_card = Card(inner, c, padding=(16, 10), radius=12, shadow=False)
        search_card.pack(fill="x", pady=(0, 10), padx=(0, 6))
        tk.Label(search_card.body, text="⌕", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 13)).pack(side="left", padx=(0, 10))
        self.alert_search_var = tk.StringVar()
        self.alert_search_entry = tk.Entry(
            search_card.body, textvariable=self.alert_search_var, bd=0,
            bg=c["SURFACE"], fg=c["FG"], insertbackground=c["FG"],
            font=("Segoe UI", 10), highlightthickness=0)
        self.alert_search_entry.pack(side="left", fill="x", expand=True)
        self.alert_search_entry.bind(
            "<Return>", lambda e: self._start_alert_item_search())
        self.alert_search_btn = self._pill_button(
            search_card.body, "Find Item", self._start_alert_item_search,
            primary=True)
        self.alert_search_btn.pack(side="left", padx=(10, 0))

        # ---- 2. results ----
        self.alert_results_card = Card(inner, c, padding=(22, 16), radius=14)
        self.alert_results_card.pack(fill="x", pady=(0, 10), padx=(0, 6))
        if thirdparty_mod.is_configured():
            self._render_alert_results_message(
                "Search for an item above. A partial name works, e.g. \"Reactor "
                "Master\".")
        else:
            self._render_alert_results_message(
                "Price Alerts aren't available in this version.")

        # ---- 3. set the alert ----
        form = Card(inner, c, padding=(22, 16), radius=14)
        form.pack(fill="x", pady=(0, 10), padx=(0, 6))
        tk.Label(form.body, text="SET AN ALERT", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(fill="x")
        self.alert_item_label = tk.Label(
            form.body, text="No item selected - find one above and click it.",
            bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI Semibold", 12),
            anchor="w", justify="left", wraplength=640)
        self.alert_item_label.pack(fill="x", pady=(8, 2))
        self.alert_price_label = tk.Label(
            form.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="w")
        self.alert_price_label.pack(fill="x")

        target_row = tk.Frame(form.body, bg=c["SURFACE"])
        target_row.pack(fill="x", pady=(14, 0))
        tk.Label(target_row, text="Notify me when it drops to", bg=c["SURFACE"],
                 fg=c["FG_DIM"], font=("Segoe UI", 10)).pack(side="left",
                                                              padx=(0, 12))
        entry_wrap = tk.Frame(target_row, bg=c["SURFACE_ALT"])
        entry_wrap.pack(side="left")
        self.alert_target_var = tk.StringVar()
        self.alert_target_entry = tk.Entry(
            entry_wrap, textvariable=self.alert_target_var, bd=0, width=16,
            bg=c["SURFACE_ALT"], fg=c["FG"], insertbackground=c["FG"],
            font=("Segoe UI", 11), highlightthickness=0)
        self.alert_target_entry.pack(padx=10, pady=7)
        self.alert_target_entry.bind(
            "<Return>", lambda e: self._add_price_alert())
        tk.Label(target_row, text="Alloy or less", bg=c["SURFACE"],
                 fg=c["FG_DIM"], font=("Segoe UI", 10)).pack(side="left",
                                                              padx=(10, 12))
        self._pill_button(target_row, "Add Alert", self._add_price_alert,
                          primary=True).pack(side="left")
        tk.Label(form.body,
                 text="Enter an amount like 5,000,000, 5m, or 750k.", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8), anchor="w").pack(fill="x", pady=(8, 0))
        self.alert_form_status = tk.Label(
            form.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="w", justify="left", wraplength=640)
        self.alert_form_status.pack(fill="x", pady=(6, 0))

        # ---- 4. watchlist ----
        sound_row = tk.Frame(inner, bg=c["BG_TOP"])
        sound_row.pack(fill="x", pady=(0, 10), padx=(0, 6))
        self.alert_sound_var = tk.BooleanVar(
            value=self.settings.get("price_alert_sound", True))
        sound_wrap = tk.Frame(sound_row, bg=c["BG_TOP"])
        sound_wrap.pack(fill="x")
        switch = ToggleSwitch(sound_wrap, c, self.alert_sound_var,
                              command=self._on_price_alert_sound_toggle,
                              bg=c["BG_TOP"])
        switch.pack(side="left", padx=(0, 10), anchor="n", pady=(2, 0))
        # Left-anchored and wrapping, not one long centered line: a Label
        # given less width than its text centers it and clips BOTH ends
        # (the first version of this row lost "Play a" off the left and
        # "game)" off the right, caught from a screenshot).
        text_col = tk.Frame(sound_wrap, bg=c["BG_TOP"])
        text_col.pack(side="left", fill="x", expand=True)
        tk.Label(text_col, text="Play a sound when an alert triggers",
                 bg=c["BG_TOP"], fg=c["FG_DIM"], font=("Segoe UI", 10),
                 anchor="w").pack(fill="x")
        sound_hint = tk.Label(
            text_col,
            text="Pop-ups can't show over exclusive-fullscreen games, but the "
                 "sound still plays.",
            bg=c["BG_TOP"], fg=c["FG_MUTED"], font=("Segoe UI", 8),
            anchor="w", justify="left")
        sound_hint.pack(fill="x")
        sound_hint.bind("<Configure>",
                        lambda e: e.widget.configure(wraplength=max(e.width, 200)))

        self.alert_list_card = Card(inner, c, padding=(22, 16), radius=14)
        self.alert_list_card.pack(fill="x", padx=(0, 6))
        self._render_alert_list()

    # ---- search / select ----
    def _render_alert_results_message(self, message: str, is_error: bool = False):
        c = self.colors
        body = self.alert_results_card.body
        for w in body.winfo_children():
            w.destroy()
        self._alert_search_results = {}
        tk.Label(body, text=message, bg=c["SURFACE"],
                 fg=c["NEGATIVE"] if is_error else c["FG_MUTED"],
                 font=("Segoe UI", 10), anchor="w", justify="left",
                 wraplength=700).pack(fill="x")

    @staticmethod
    def _friendly_item_type(raw: str) -> str:
        # "ITEM_TYPE_KEYCARD" -> "Keycard"
        text = (raw or "").replace("ITEM_TYPE_", "").replace("_", " ").strip()
        return text.title() or "Item"

    def _render_alert_results(self, items: list):
        c = self.colors
        body = self.alert_results_card.body
        for w in body.winfo_children():
            w.destroy()
        self._alert_search_results = {}

        tk.Label(body, text="PICK AN ITEM", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(
            fill="x", pady=(0, 8))
        tree = ttk.Treeview(body, columns=("name", "type"), show="headings",
                            height=min(len(items), 8), selectmode="browse")
        tree.heading("name", text="Item", anchor="w")
        tree.heading("type", text="Type", anchor="w")
        tree.column("name", width=420, anchor="w", stretch=True)
        tree.column("type", width=150, anchor="w", stretch=False)
        tree.tag_configure("even", background=c["SURFACE"])
        tree.tag_configure("odd", background=c["SURFACE_ALT"])
        for i, item in enumerate(items):
            iid = f"it{i}"
            self._alert_search_results[iid] = item
            tree.insert("", "end", iid=iid,
                        values=(item["name"],
                                self._friendly_item_type(item["type"])),
                        tags=("even" if i % 2 == 0 else "odd",))
        tree.bind("<<TreeviewSelect>>", self._on_alert_result_selected)
        tree.configure(cursor="hand2")
        tree.pack(fill="x")
        self.alert_results_tree = tree

    def _start_alert_item_search(self):
        query = self.alert_search_var.get().strip()
        if not query:
            return
        if not thirdparty_mod.is_configured():
            self._render_alert_results_message(
                "Price Alerts aren't available in this version.", is_error=True)
            return
        # Sequence number, so if two searches are ever in flight (Enter
        # pressed again before the first finishes) only the newest one's
        # answer is allowed to draw - the slower, older one can't land
        # afterwards and replace what the person is actually looking at.
        self._alert_search_seq += 1
        seq = self._alert_search_seq
        self.alert_search_btn.set_state("disabled")
        self._render_alert_results_message(f'Searching for "{query}"...')
        threading.Thread(target=self._alert_search_worker,
                         args=(seq, query), daemon=True).start()

    def _alert_search_worker(self, seq: int, query: str):
        items = thirdparty_mod.search_items(query)
        self.msg_queue.put(("alert_item_search_done", (seq, query, items)))

    def _on_alert_item_search_done(self, seq, query, items):
        if not hasattr(self, "alert_results_card") or seq != self._alert_search_seq:
            return
        self.alert_search_btn.set_state("normal")
        if items is None:
            self._render_alert_results_message(
                "Couldn't search. Check your connection.", is_error=True)
        elif not items:
            self._render_alert_results_message(
                f'No tradeable items match "{query}". Try a shorter or '
                f"different name.")
        else:
            self._render_alert_results(items)

    def _on_alert_result_selected(self, _event=None):
        sel = self.alert_results_tree.selection()
        if not sel:
            return
        item = self._alert_search_results.get(sel[0])
        if not item:
            return
        c = self.colors
        self._alert_selected_item = item
        self._alert_selected_price = None
        self.alert_item_label.configure(text=item["name"], fg=c["FG"])
        self.alert_price_label.configure(text="Checking current price...",
                                         fg=c["FG_MUTED"])
        self._set_alert_form_status("")
        threading.Thread(target=self._alert_price_worker,
                         args=(item["id"],), daemon=True).start()

    def _alert_price_worker(self, item_id: str):
        info = thirdparty_mod.get_item_price(item_id)
        self.msg_queue.put(("alert_item_price_done", (item_id, info)))

    def _on_alert_item_price_done(self, item_id, info):
        selected = self._alert_selected_item
        if not selected or selected["id"] != item_id:
            return   # they've already clicked a different item
        c = self.colors
        self._alert_selected_price = info
        if info:
            age = alerts_mod.age_text(info.get("as_of", ""))
            text = f"Current price: {core.fmt_money(info['price'])}"
            if age:
                text += f"  ·  as of {age}"
            self.alert_price_label.configure(text=text, fg=c["FG_DIM"])
        else:
            self.alert_price_label.configure(
                text="No price right now. You can still set an alert.", fg=c["FG_MUTED"])

    # ---- add / remove ----
    def _set_alert_form_status(self, text: str, kind: str = "muted"):
        c = self.colors
        color = {"error": c["NEGATIVE"], "good": c["POSITIVE"]}.get(kind, c["FG_MUTED"])
        self.alert_form_status.configure(text=text, fg=color)

    def _add_price_alert(self):
        item = self._alert_selected_item
        if not item:
            self._set_alert_form_status(
                "Pick an item from the search results first.", "error")
            return
        target = alerts_mod.parse_price(self.alert_target_var.get())
        if target is None:
            self._set_alert_form_status(
                "Enter a price like 5000000, 5,000,000, or 5m.", "error")
            return

        info = self._alert_selected_price
        alerts, status = alerts_mod.add_alert(
            self._price_alerts, item["id"], item["name"], target, info)
        if status == "full":
            self._set_alert_form_status(
                f"You can track up to {alerts_mod.MAX_ALERTS} items - "
                f"remove one first.", "error")
            return
        self._price_alerts = alerts

        # Judge it against the price already on screen right away rather
        # than making the person wait up to a minute for the next poll.
        fired_alert = None
        if info:
            for i, a in enumerate(self._price_alerts):
                if a["item_id"] == item["id"]:
                    updated, fired = alerts_mod.evaluate(a, info)
                    self._price_alerts[i] = updated
                    if fired:
                        fired_alert = updated
                    break
        alerts_mod.save_alerts(self._price_alerts)
        self._render_alert_list()

        verb = "Updated" if status == "updated" else "Alert set"
        msg = f"{verb}: {item['name']} at {core.fmt_money(target)} or less."
        if fired_alert:
            msg += " It's already at or below that, so you're being notified now."
        self._set_alert_form_status(msg, "good")
        self.alert_target_var.set("")
        if fired_alert:
            self._notify_price_alert(fired_alert)

    def _remove_price_alert(self, item_id: str):
        self._price_alerts = alerts_mod.remove_alert(self._price_alerts, item_id)
        alerts_mod.save_alerts(self._price_alerts)
        self._render_alert_list()

    def _render_alert_list(self):
        c = self.colors
        body = self.alert_list_card.body
        for w in body.winfo_children():
            w.destroy()
        tk.Label(body,
                 text=f"YOUR ALERTS  ({len(self._price_alerts)}/{alerts_mod.MAX_ALERTS})",
                 bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"),
                 anchor="w").pack(fill="x")
        if not self._price_alerts:
            tk.Label(body, text="No alerts yet. Find an item above and set a price.",
                     bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 10),
                     anchor="w").pack(fill="x", pady=(10, 0))
            return

        for i, a in enumerate(self._price_alerts):
            if i:
                tk.Frame(body, bg=c["BORDER_SOFT"], height=1).pack(
                    fill="x", pady=(10, 0))
            row = tk.Frame(body, bg=c["SURFACE"])
            row.pack(fill="x", pady=(10, 0))
            left = tk.Frame(row, bg=c["SURFACE"])
            left.pack(side="left", fill="x", expand=True)
            top = tk.Frame(left, bg=c["SURFACE"])
            top.pack(fill="x")
            tk.Label(top, text=a["name"], bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI Semibold", 11), anchor="w").pack(side="left")
            if a.get("triggered"):
                status_pill(top, c, "Price met", "good").pack(side="left", padx=(8, 0))
            elif a.get("last_price") is None:
                status_pill(top, c, "Waiting for a price", "neutral").pack(
                    side="left", padx=(8, 0))
            else:
                status_pill(top, c, "Watching", "neutral").pack(side="left", padx=(8, 0))

            if a.get("last_price") is not None:
                detail = f"Now {core.fmt_money(a['last_price'])}"
            else:
                detail = "No price yet"
            detail += f"   ·   Target {core.fmt_money(a['target'])}"
            age = alerts_mod.age_text(a.get("price_as_of", ""))
            if age:
                detail += f"   ·   as of {age}"
            tk.Label(left, text=detail, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(2, 0))
            self._pill_button(
                row, "Remove",
                lambda iid=a["item_id"]: self._remove_price_alert(iid)
            ).pack(side="right")

    # ---- polling ----
    def _schedule_price_alert_poll(self, delay_ms: int):
        if self._alert_poll_after is not None:
            try:
                self.root.after_cancel(self._alert_poll_after)
            except Exception:
                pass
        self._alert_poll_after = self.root.after(delay_ms, self._run_price_alert_poll)

    def _run_price_alert_poll(self):
        # Reschedule first, unconditionally: the loop keeps ticking even
        # with nothing to check, so an alert added later is picked up on
        # the next tick without anything needing to restart it.
        self._schedule_price_alert_poll(self.ALERT_POLL_SECONDS * 1000)
        if (not self._price_alerts or self._alert_poll_running
                or not thirdparty_mod.is_configured()):
            return
        self._alert_poll_running = True
        ids = [a["item_id"] for a in self._price_alerts]
        threading.Thread(target=self._price_alert_poll_worker,
                         args=(ids,), daemon=True).start()

    def _price_alert_poll_worker(self, item_ids: list):
        results = {}
        try:
            for i, item_id in enumerate(item_ids):
                if i:
                    time.sleep(0.3)   # spread requests out, not a burst
                results[item_id] = thirdparty_mod.get_item_price(item_id)
        finally:
            # In a finally so the "poll running" flag always clears even
            # if something unexpected raised mid-loop - otherwise one
            # bad poll would silently stop every future one.
            self.msg_queue.put(("price_alert_poll_done", results))

    def _apply_price_results(self, results: dict):
        fired = []
        updated_list = []
        for a in self._price_alerts:
            if a["item_id"] in results:
                updated, did_fire = alerts_mod.evaluate(a, results[a["item_id"]])
                updated_list.append(updated)
                if did_fire:
                    fired.append(updated)
            else:
                updated_list.append(a)   # added/removed while the poll was running
        self._price_alerts = updated_list
        alerts_mod.save_alerts(self._price_alerts)
        if self.active_section == "alerts" and hasattr(self, "alert_list_card"):
            self._render_alert_list()
        for a in fired:
            self._notify_price_alert(a)

    # ---- notifying ----
    def _notify_price_alert(self, alert: dict):
        price = alert.get("last_price")
        self._show_screen_toast(
            f"Price alert: {alert['name']}",
            f"Now {core.fmt_money(price)} - at or below your target of "
            f"{core.fmt_money(alert['target'])}.",
            duration_ms=12000)
        self._play_price_alert_sound()
        self.set_status(f"Price alert: {alert['name']} is now "
                        f"{core.fmt_money(price)}.")

    def _play_price_alert_sound(self):
        if not self.settings.get("price_alert_sound", True):
            return
        try:
            import winsound   # Windows-only; ImportError elsewhere is fine
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

    def _on_price_alert_sound_toggle(self):
        value = self.alert_sound_var.get()
        self.settings["price_alert_sound"] = value
        _save_settings({"price_alert_sound": value})

    def _show_screen_toast(self, title: str, message: str, duration_ms: int = 10000):
        """A toast anchored to the SCREEN, not to the app window.

        _show_toast positions itself relative to the main window - fine
        for "new matches fetched" while the app is open, wrong here: a
        price alert matters most when the tracker is minimized or in the
        tray while someone's playing, and a minimized window can report
        coordinates far off-screen (Windows parks minimized windows
        around -32000,-32000), so a window-relative toast risks
        appearing where nobody can see it. This one uses the screen's
        own size, like the overlay does - and is tested with the main
        window withdrawn. Several firing at once stack upward instead of
        drawing on top of each other; clicking one dismisses it.
        """
        try:
            c = self.colors
            toast = tk.Toplevel(self.root)
            toast.overrideredirect(True)
            toast.attributes("-topmost", True)
            toast.configure(bg=c["ACCENT"])
            inner = tk.Frame(toast, bg=c["SURFACE"])
            inner.pack(padx=2, pady=2, fill="both", expand=True)
            title_lbl = tk.Label(inner, text=title, bg=c["SURFACE"], fg=c["ACCENT"],
                                 font=("Segoe UI Semibold", 11), anchor="w",
                                 wraplength=340, justify="left")
            title_lbl.pack(fill="x", padx=16, pady=(12, 3))
            msg_lbl = tk.Label(inner, text=message, bg=c["SURFACE"], fg=c["FG"],
                               font=("Segoe UI", 10), anchor="w",
                               wraplength=340, justify="left")
            msg_lbl.pack(fill="x", padx=16, pady=(0, 14))

            toast.update_idletasks()
            w, h = toast.winfo_reqwidth(), toast.winfo_reqheight()
            screen_w, screen_h = toast.winfo_screenwidth(), toast.winfo_screenheight()
            stacked = sum(th + 10 for _, th in self._alert_toasts)
            x = max(0, screen_w - w - 24)
            y = max(0, screen_h - h - 90 - stacked)
            toast.geometry(f"+{x}+{y}")

            entry = (toast, h)
            self._alert_toasts.append(entry)

            def close(_event=None):
                try:
                    self._alert_toasts.remove(entry)
                except ValueError:
                    pass
                try:
                    toast.destroy()
                except tk.TclError:
                    pass
            for widget in (toast, inner, title_lbl, msg_lbl):
                widget.bind("<Button-1>", close)
            toast.after(duration_ms, close)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Settings section
    # ------------------------------------------------------------------
    def _build_settings_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["settings"] = frame

        self._section_heading(frame, "Settings",
                              "Tune auto-refresh, notifications, and data.")

        scroll_holder = tk.Frame(frame, bg=c["BG_TOP"])
        scroll_holder.pack(fill="both", expand=True)

        canvas = tk.Canvas(scroll_holder, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(scroll_holder, orient="vertical",
                                command=canvas.yview)
        self.settings_inner = tk.Frame(canvas, bg=c["BG_TOP"])
        self.settings_inner.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        # Width-bound to the canvas like Overview/Community: without this
        # the inner frame kept its own natural width, wider than the
        # visible area at ordinary window sizes, so cards ran off the
        # right edge and wrapped text was cut off instead of wrapping.
        settings_win = canvas.create_window((0, 0), window=self.settings_inner, anchor="nw")
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfig(settings_win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        # Pack the scrollbar before the canvas: with only the canvas
        # using expand=True, packing it first claims the *entire*
        # remaining cavity immediately, leaving the scrollbar a 0-width
        # sliver (present, but invisible and useless). Scrollbar-first
        # gives it its real width, and the canvas still expands to fill
        # whatever's left.
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        bind_mousewheel_to_canvas(canvas)

        def section_title(text, hint="", icon_key=None, pill=None):
            head = tk.Frame(self.settings_inner, bg=c["BG_TOP"])
            head.pack(fill="x", pady=(18, 6))
            if icon_key:
                badge = icon_badge(head, c, icon_key, size=28)
                badge.pack(side="left", padx=(0, 10))
            tk.Label(head, text=text.upper(),
                     bg=c["BG_TOP"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9, "bold"),
                     anchor="w").pack(side="left")
            if pill:
                pill_text, pill_kind = pill
                status_pill(head, c, pill_text, pill_kind).pack(
                    side="left", padx=(8, 0))
            if hint:
                tk.Label(self.settings_inner, text=hint,
                         bg=c["BG_TOP"], fg=c["FG_MUTED"],
                         font=("Segoe UI", 8), anchor="w",
                         wraplength=760, justify="left").pack(fill="x", pady=(0, 8))

        # ---- Account ----
        if self.accounts.enabled:
            section_title("Account",
                          "Sign in to use online features like player lookup. "
                          "This is separate from your game login.")
            account_card = Card(self.settings_inner, c, padding=(22, 18), radius=12)
            account_card.pack(fill="x", pady=(0, 6))
            self._account_body = account_card.body
            self._update_account_card()

        # ---- Appearance ----
        section_title("Appearance",
                      "Pick a theme with the colored dots at the top of the "
                      "window, or put your own picture in the banner.")
        look_card = Card(self.settings_inner, c, padding=(22, 18), radius=12)
        look_card.pack(fill="x", pady=(0, 6))
        look_row = tk.Frame(look_card.body, bg=c["SURFACE"])
        look_row.pack(fill="x")
        self._pill_button(look_row, "Choose banner picture",
                          self._choose_banner_image).pack(side="left")
        self._pill_button(look_row, "Use theme artwork",
                          self._clear_banner_image).pack(side="left", padx=(10, 0))

        # ---- Auto-refresh ----
        section_title("Auto-Refresh",
                      "Check for new matches on a timer.",
                      icon_key="auto_refresh")

        auto_card = Card(self.settings_inner, c, padding=(22, 18), radius=12)
        auto_card.pack(fill="x", pady=(0, 6))

        row = tk.Frame(auto_card.body, bg=c["SURFACE"])
        row.pack(fill="x", pady=4)
        self.auto_refresh_var = tk.BooleanVar(
            value=self.settings.get("auto_refresh_enabled", True))
        self._toggle_row(row, "Enable automatic refresh", self.auto_refresh_var,
                         self._on_auto_refresh_toggle, pack_opts={"side": "left"})

        row2 = tk.Frame(auto_card.body, bg=c["SURFACE"])
        row2.pack(fill="x", pady=(10, 4))
        tk.Label(row2, text="Interval", bg=c["SURFACE"], fg=c["FG_DIM"],
                 font=("Segoe UI", 10)).pack(side="left", padx=(0, 12))
        self.auto_refresh_combo_var = tk.StringVar(
            value=str(self.settings.get("auto_refresh_minutes",
                                         DEFAULT_AUTO_REFRESH_MINUTES)))
        combo = ttk.Combobox(
            row2, textvariable=self.auto_refresh_combo_var,
            values=[str(n) for n in AUTO_REFRESH_OPTIONS],
            state="readonly", width=6)
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>",
                   lambda e: self._on_auto_refresh_interval_change())
        tk.Label(row2, text="minutes", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9)).pack(side="left", padx=(8, 0))

        self.auto_status_label = tk.Label(
            auto_card.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="w", justify="left",
            wraplength=760)
        self.auto_status_label.pack(fill="x", pady=(10, 0))

        btn_row = tk.Frame(auto_card.body, bg=c["SURFACE"])
        btn_row.pack(fill="x", pady=(12, 0))
        refresh_now = tk.Label(btn_row, text="Refresh now",
                               bg=c["SURFACE_ALT"], fg=c["FG"],
                               font=("Segoe UI Semibold", 9),
                               padx=14, pady=7, cursor="hand2")
        refresh_now.pack(side="left")
        refresh_now.bind("<Button-1>",
                         lambda e: self.start_quick_refresh())

        # ---- Notifications ----
        section_title("Notifications",
                      "",
                      icon_key="notifications")

        notif_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        notif_card.pack(fill="x", pady=(0, 6))
        self.notify_var = tk.BooleanVar(
            value=self.settings.get("auto_refresh_notify", False))
        self._toggle_row(notif_card.body, "Show a toast when new matches are fetched",
                         self.notify_var, self._on_notify_toggle)

        # ---- Discord ----
        section_title("Discord Rich Presence",
                      "",
                      icon_key="discord")

        discord_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        discord_card.pack(fill="x", pady=(0, 6))
        self.settings_rpc_var = tk.BooleanVar(
            value=self.settings.get("discord_rpc", False))
        self._toggle_row(discord_card.body, "Enable Discord Rich Presence",
                         self.settings_rpc_var, self._on_settings_rpc_toggle)
        self.settings_rpc_button_var = tk.BooleanVar(
            value=self.settings.get("discord_rpc_button", True))
        self._toggle_row(discord_card.body,
                         "Show a \"Get DF Tracker\" button on my Discord status",
                         self.settings_rpc_button_var, self._on_rpc_button_toggle,
                         pack_opts={"anchor": "w", "pady": (10, 0)})
        tk.Label(discord_card.body,
                 text="Other people see it on your Discord profile while you use "
                      "DF Tracker, so they can find the app. You won't see it on "
                      "your own profile, and Discord's phone app doesn't show buttons.",
                 bg=c["SURFACE"], fg=c["FG_DIM"], font=("Segoe UI", 9),
                 anchor="w", justify="left", wraplength=640).pack(
            anchor="w", padx=(50, 0), pady=(4, 0))

        # ---- Overlay ----
        section_title("Overlay",
                      "A small in-game window with today's profit, your best match, "
                      "and top loot. Opens with a shortcut.",
                      icon_key="overlay", pill=("Windows Only", "neutral"))

        overlay_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        overlay_card.pack(fill="x", pady=(0, 6))

        self.settings_overlay_var = tk.BooleanVar(
            value=self.settings.get("overlay_enabled", False))
        self._toggle_row(overlay_card.body, "Enable overlay hotkey",
                         self.settings_overlay_var, self._on_overlay_enabled_toggle)

        hotkey_row = tk.Frame(overlay_card.body, bg=c["SURFACE"])
        hotkey_row.pack(fill="x", pady=(10, 0))
        tk.Label(hotkey_row, text="Shortcut", bg=c["SURFACE"], fg=c["FG_DIM"],
                 font=("Segoe UI", 10)).pack(side="left", padx=(0, 12))
        self.overlay_hotkey_var = tk.StringVar(
            value=self.settings.get("overlay_hotkey",
                                    overlay_mod.DEFAULT_HOTKEY_LABEL))
        hotkey_combo = ttk.Combobox(
            hotkey_row, textvariable=self.overlay_hotkey_var,
            values=[label for label, _, _ in overlay_mod.HOTKEY_PRESETS],
            state="readonly", width=16)
        hotkey_combo.pack(side="left")
        hotkey_combo.bind("<<ComboboxSelected>>",
                          lambda e: self._on_overlay_hotkey_change())

        custom_row = tk.Frame(overlay_card.body, bg=c["SURFACE"])
        custom_row.pack(fill="x", pady=(8, 0))
        self._pill_button(
            custom_row, "Record Custom Shortcut",
            lambda: self._show_hotkey_capture_dialog(
                prefix="overlay", title="Set Overlay Shortcut",
                on_captured=self._on_overlay_hotkey_captured)
        ).pack(side="left", padx=(0, 12))
        _, _, _active_label = overlay_mod.resolve_hotkey(self.settings)
        custom_text = (f"Current: {_active_label}"
                       if self.settings.get("overlay_hotkey_source") == "custom"
                       else "Using the preset above")
        self.custom_hotkey_label = tk.Label(
            custom_row, text=custom_text, bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9))
        self.custom_hotkey_label.pack(side="left")

        self.overlay_status_label = tk.Label(
            overlay_card.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=740)
        self.overlay_status_label.pack(fill="x", pady=(10, 0))
        self._update_overlay_status_label()

        tk.Frame(overlay_card.body, bg=c["BORDER_SOFT"], height=1).pack(
            fill="x", pady=(12, 12))

        self.settings_tray_var = tk.BooleanVar(
            value=self.settings.get("minimize_to_tray", False))
        self._toggle_row(overlay_card.body,
                         "Minimize to system tray instead of the taskbar",
                         self.settings_tray_var, self._on_minimize_to_tray_toggle)
        if not overlay_mod.TrayIcon.available():
            tk.Label(overlay_card.body,
                     text="The tray icon isn't available in this version.",
                     bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 8),
                     anchor="w").pack(fill="x", pady=(4, 0))

        # ---- Search Overlay (Player Lookup, in-game) ----
        section_title("Search Overlay",
                      "Look up a player by name over the game, with its own shortcut.",
                      icon_key="lookup", pill=("Windows Only", "neutral"))

        search_overlay_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        search_overlay_card.pack(fill="x", pady=(0, 6))

        self.settings_search_overlay_var = tk.BooleanVar(
            value=self.settings.get("search_overlay_enabled", False))
        self._toggle_row(search_overlay_card.body, "Enable search overlay hotkey",
                         self.settings_search_overlay_var,
                         self._on_search_overlay_enabled_toggle)

        search_hotkey_row = tk.Frame(search_overlay_card.body, bg=c["SURFACE"])
        search_hotkey_row.pack(fill="x", pady=(10, 0))
        tk.Label(search_hotkey_row, text="Shortcut", bg=c["SURFACE"], fg=c["FG_DIM"],
                 font=("Segoe UI", 10)).pack(side="left", padx=(0, 12))
        self.search_hotkey_var = tk.StringVar(
            value=self.settings.get("search_hotkey", "Ctrl+Shift+O"))
        search_hotkey_combo = ttk.Combobox(
            search_hotkey_row, textvariable=self.search_hotkey_var,
            values=[label for label, _, _ in overlay_mod.HOTKEY_PRESETS],
            state="readonly", width=16)
        search_hotkey_combo.pack(side="left")
        search_hotkey_combo.bind("<<ComboboxSelected>>",
                                 lambda e: self._on_search_hotkey_change())

        search_custom_row = tk.Frame(search_overlay_card.body, bg=c["SURFACE"])
        search_custom_row.pack(fill="x", pady=(8, 0))
        self._pill_button(
            search_custom_row, "Record Custom Shortcut",
            lambda: self._show_hotkey_capture_dialog(
                prefix="search", title="Set Search Overlay Shortcut",
                on_captured=self._on_search_hotkey_captured)
        ).pack(side="left", padx=(0, 12))
        _, _, _search_active_label = overlay_mod.resolve_hotkey(
            self.settings, prefix="search", default_label="Ctrl+Shift+O")
        search_custom_text = (
            f"Current: {_search_active_label}"
            if self.settings.get("search_hotkey_source") == "custom"
            else "Using the preset above")
        self.search_custom_hotkey_label = tk.Label(
            search_custom_row, text=search_custom_text, bg=c["SURFACE"],
            fg=c["FG_MUTED"], font=("Segoe UI", 9))
        self.search_custom_hotkey_label.pack(side="left")

        self.search_overlay_status_label = tk.Label(
            search_overlay_card.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=740)
        self.search_overlay_status_label.pack(fill="x", pady=(10, 0))
        self._update_search_overlay_status_label()

        if not thirdparty_mod.player_lookup_configured():
            tk.Label(search_overlay_card.body,
                     text="Player Lookup isn't available in this version.",
                     bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 8),
                     anchor="w", wraplength=740).pack(fill="x", pady=(4, 0))

        # ---- Startup ----
        section_title("Startup",
                      "",
                      icon_key="startup", pill=("Windows Only", "neutral"))

        startup_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        startup_card.pack(fill="x", pady=(0, 6))

        self.settings_boot_var = tk.BooleanVar(
            value=self.settings.get("start_on_boot", False))
        self._toggle_row(startup_card.body,
                         "Start automatically when Windows starts",
                         self.settings_boot_var, self._on_start_on_boot_toggle)

        self.settings_boot_minimized_var = tk.BooleanVar(
            value=self.settings.get("start_minimized", False))
        self._toggle_row(startup_card.body,
                         "Start minimized",
                         self.settings_boot_minimized_var,
                         self._on_start_minimized_toggle,
                         pack_opts={"anchor": "w", "pady": (6, 0)})

        self.startup_status_label = tk.Label(
            startup_card.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=740)
        self.startup_status_label.pack(fill="x", pady=(10, 0))
        self._update_startup_status_label()

        # ---- Privacy ----
        section_title("Privacy", "", icon_key="startup")
        privacy_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        privacy_card.pack(fill="x", pady=(0, 6))
        self.settings_usage_ping_var = tk.BooleanVar(value=self.settings.get("usage_ping", True))
        self._toggle_row(privacy_card.body, "Send an anonymous daily usage ping",
                         self.settings_usage_ping_var, self._on_usage_ping_toggle)
        tk.Label(privacy_card.body, bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 8),
                 anchor="w", justify="left", wraplength=740,
                 text="Once a day, while you're signed in to the game, DF Tracker tells its server that "
                      "one install is in use and which version it is. It sends a one-way scrambled ID "
                      "(not your game account ID) and the version number. No name, nickname, stats or "
                      "address is sent by the app. Turn this off if you'd rather not be counted."
                 ).pack(fill="x", pady=(8, 0))

        # ---- Updates ----
        section_title("Updates", f"You're running version {APP_VERSION}.", icon_key="updates")

        update_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        update_card.pack(fill="x", pady=(0, 6))

        # Windows-and-frozen-only: this whole install mechanism replaces
        # the running .exe (see delta_force_updater.py), which is only
        # meaningful for the real built app, not a dev run of the source.
        can_self_install = updater_mod.IS_WINDOWS and getattr(sys, "frozen", False)

        self.autodownload_var = tk.BooleanVar(
            value=self.settings.get("auto_download_updates", True))
        _, autodownload_switch = self._toggle_row(
            update_card.body,
            "Download updates in the background",
            self.autodownload_var, self._on_autodownload_toggle,
            pack_opts={"anchor": "w", "pady": (0, 10)})
        if not can_self_install:
            autodownload_switch.set_state("disabled")

        update_buttons = tk.Frame(update_card.body, bg=c["SURFACE"])
        update_buttons.pack(anchor="w")

        self.check_updates_btn = self._pill_button(
            update_buttons, "Check for Updates",
            lambda: self._start_update_check(manual=True))
        self.check_updates_btn.pack(side="left", padx=(0, 8))

        self.install_update_btn = self._pill_button(
            update_buttons, "Install Downloaded Update",
            self._install_staged_update, primary=True)
        self.install_update_btn.pack(side="left")
        self.install_update_btn.set_state(
            "normal" if (can_self_install and self._staged_update) else "disabled")

        self.update_status_label = tk.Label(
            update_card.body, text="", bg=c["SURFACE"], fg=c["FG_MUTED"],
            font=("Segoe UI", 9), anchor="w", justify="left")
        self.update_status_label.pack(fill="x", pady=(10, 0))
        self.update_status_label.bind(
            "<Configure>", lambda e: e.widget.configure(wraplength=e.width))
        if not comm.update_check_configured():
            self.update_status_label.configure(
                text="Updates aren't available in this version.")

        # ---- About & Legal ----
        section_title("About & Legal", "DF Tracker is an unofficial, fan-made tool.", icon_key="about_legal")

        about_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        about_card.pack(fill="x", pady=(0, 6))

        about_text = tk.Label(
            about_card.body, text=legal_mod.ABOUT_SHORT, bg=c["SURFACE"],
            fg=c["FG_DIM"], font=("Segoe UI", 9), anchor="w", justify="left")
        about_text.pack(fill="x")
        about_text.bind(
            "<Configure>", lambda e: e.widget.configure(wraplength=e.width))

        about_buttons = tk.Frame(about_card.body, bg=c["SURFACE"])
        about_buttons.pack(anchor="w", pady=(12, 0))
        self._pill_button(
            about_buttons, "Disclaimer",
            lambda: self._show_disclaimer_dialog()).pack(side="left", padx=(0, 8))
        self._pill_button(
            about_buttons, "License",
            lambda: self._show_text_window(
                "License", legal_mod.read_bundled_text("LICENSE"))
        ).pack(side="left", padx=(0, 8))
        self._pill_button(
            about_buttons, "Third-Party Notices",
            lambda: self._show_text_window(
                "Third-Party Notices",
                legal_mod.read_bundled_text("THIRD_PARTY_NOTICES.txt"))
        ).pack(side="left")

        # ---- Profile & Match Details ----
        section_title("Profile & Match Details",
                      "Refresh your profile, or fill in squad and kill details for "
                      "older matches. Filling in is slow.",
                      icon_key="profile")

        detail_card = Card(self.settings_inner, c, padding=(22, 18), radius=12)
        detail_card.pack(fill="x", pady=(0, 6))

        detail_buttons = tk.Frame(detail_card.body, bg=c["SURFACE"])
        detail_buttons.pack(fill="x")

        self.refresh_profile_btn = self._pill_button(
            detail_buttons, "Refresh Profile", self.start_profile_fetch)
        self.refresh_profile_btn.pack(side="left", padx=(0, 8))

        self.refresh_items_btn = self._pill_button(
            detail_buttons, "Refresh High-Value Items",
            lambda: self.start_asset_calendar_fetch(silent=False))
        self.refresh_items_btn.pack(side="left", padx=(0, 8))

        self.refresh_weekly_btn = self._pill_button(
            detail_buttons, "Refresh Weekly Report",
            lambda: self.start_weekly_report_fetch(silent=False))
        self.refresh_weekly_btn.pack(side="left", padx=(0, 8))

        detail_buttons2 = tk.Frame(detail_card.body, bg=c["SURFACE"])
        detail_buttons2.pack(fill="x", pady=(8, 0))

        self.backfill_btn = self._pill_button(
            detail_buttons2, "Fetch All Match Details", self.start_backfill)
        self.backfill_btn.pack(side="left", padx=(0, 8))

        self.cancel_backfill_btn = self._pill_button(
            detail_buttons2, "Cancel", self.cancel_backfill)
        self.cancel_backfill_btn.pack(side="left")

        # ---- Data & Export ----
        section_title("Data & Export",
                      "Export your match history, run a full re-sync, or open the "
                      "data folder.",
                      icon_key="data_export")

        data_card = Card(self.settings_inner, c, padding=(22, 18), radius=12)
        data_card.pack(fill="x", pady=(0, 6))

        self.data_stats_label = tk.Label(
            data_card.body, text="", bg=c["SURFACE"], fg=c["FG_DIM"],
            font=("Segoe UI", 9), anchor="w", justify="left",
            wraplength=740)
        self.data_stats_label.pack(fill="x")

        data_buttons = tk.Frame(data_card.body, bg=c["SURFACE"])
        data_buttons.pack(fill="x", pady=(12, 0))

        def small_btn(parent, text, command, primary=False):
            b = self._pill_button(parent, text, command, primary=primary)
            b.pack(side="left", padx=(0, 8))
            return b

        small_btn(data_buttons, "Export CSVs", self.do_export, primary=True)
        small_btn(data_buttons, "Open Data Folder", self._open_data_folder)
        small_btn(data_buttons, "Refresh Data Stats", self._refresh_data_stats)

        self.refresh_all_btn = self._pill_button(
            data_card.body, "Re-fetch All Matches (slow)",
            lambda: self.start_fetch(True))
        self.refresh_all_btn.pack(fill="x", pady=(10, 0))

        section_title("Troubleshooting")
        trouble_card = Card(self.settings_inner, c, padding=(22, 16), radius=12)
        trouble_card.pack(fill="x", pady=(0, 6))
        self._toggle_row(trouble_card.body, "Show debug log", self.debug_var,
                         self._toggle_debug_panel)

        self._refresh_data_stats()

    # ------------------------------------------------------------------
    # Settings actions
    # ------------------------------------------------------------------

        self._make_labels_wrap_dynamic(self.settings_inner)

    def _on_auto_refresh_toggle(self):
        enabled = self.auto_refresh_var.get()
        _save_settings({"auto_refresh_enabled": enabled})
        self.settings["auto_refresh_enabled"] = enabled
        self._update_auto_status_label()
        if enabled:
            self._schedule_next_auto_refresh()
            self.set_status(f"Auto-refresh enabled (every "
                            f"{self.settings.get('auto_refresh_minutes', DEFAULT_AUTO_REFRESH_MINUTES)} min).")
        else:
            self._cancel_auto_refresh()
            self.set_status("Auto-refresh disabled.")

    def _on_auto_refresh_interval_change(self):
        try:
            mins = int(self.auto_refresh_combo_var.get())
        except ValueError:
            return
        _save_settings({"auto_refresh_minutes": mins})
        self.settings["auto_refresh_minutes"] = mins
        self._update_auto_status_label()
        if self.auto_refresh_var.get():
            self._schedule_next_auto_refresh()
        self.set_status(f"Auto-refresh interval set to {mins} min.")

    def _on_notify_toggle(self):
        v = self.notify_var.get()
        _save_settings({"auto_refresh_notify": v})
        self.settings["auto_refresh_notify"] = v

    def _on_settings_rpc_toggle(self):
        """Sync the settings-tab RPC checkbox with the sidebar one."""
        target = self.settings_rpc_var.get()
        # Update the sidebar checkbox first so _toggle_rpc reads the right state.
        if hasattr(self, "rpc_var"):
            self.rpc_var.set(target)
        self._toggle_rpc()
        # If the toggle failed, _toggle_rpc already reset rpc_var to False.
        # Mirror whatever the sidebar ended up with back into the settings tab.
        if hasattr(self, "rpc_var"):
            self.settings_rpc_var.set(self.rpc_var.get())

    def _on_rpc_button_toggle(self):
        """The 'Get DF Tracker' button on the Discord status: save the choice and,
        if Rich Presence is running, update the status straight away."""
        v = bool(self.settings_rpc_button_var.get())
        self.settings["discord_rpc_button"] = v
        _save_settings({"discord_rpc_button": v})
        try:
            import delta_force_rpc
            delta_force_rpc.set_show_button(v)
            if delta_force_rpc.is_enabled():
                delta_force_rpc.update_presence(self.rows, self.profile_data)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def _setup_accounts(self):
        self._account_busy = False
        self._account_cancel = None
        self._account_body = None
        self.accounts = accounts_mod.Accounts()
        httplog.install()
        httplog.set_sink(lambda m: self.msg_queue.put(("debug", m)))
        if self.accounts.enabled:
            try:
                import delta_force_playerapi as _pa
                _pa.set_auth_provider(self.accounts.access_token)
                _pa.set_quota_listener(self.accounts.note_quota)
            except ImportError:
                pass
        self.accounts.on_change(lambda: self.msg_queue.put(("accounts_changed", None)))

    def _accounts_tick(self):
        """Ask the server what this account may do, now and every 10 minutes."""
        # Public switches (no sign-in needed). Always ask the server on launch and
        # on every tick: trusting a recent saved copy meant a switch you had just
        # flipped could take up to 10 minutes to reach a freshly reopened app.
        self._apply_http_debug()
        self.accounts.refresh_flags_async(force=True)
        if self.accounts.enabled and self.accounts.signed_in:
            self.accounts.refresh_async()
        self._usage_ping_tick()
        self.root.after(10 * 60 * 1000, self._accounts_tick)

    def _usage_ping_tick(self):
        """Anonymous once-a-day "this install is in use" ping (see delta_force_ping.py).
        Needs a game sign-in, the setting on, and a server address; never raises."""
        try:
            if not self.settings.get("usage_ping", True):
                return
            gateway = getattr(self.accounts, "gateway_url", "")
            openid = core.current_openid()
            if not (gateway and openid):
                return
            day = time.strftime("%Y-%m-%d", time.gmtime())
            if self.settings.get("usage_ping_day") == day:
                return
            self.settings["usage_ping_day"] = day          # claim today: no repeat while in flight

            def done(ok, day=day):
                if not ok:                                  # try again at the next tick
                    self.settings["usage_ping_day"] = ""
                else:
                    _save_settings({"usage_ping_day": day})
            _ping_mod.send_async(gateway, openid, APP_VERSION, on_done=done)
        except Exception:
            pass

    def _on_usage_ping_toggle(self):
        on = bool(self.settings_usage_ping_var.get())
        _save_settings({"usage_ping": on})
        self.settings["usage_ping"] = on

    def _email_login_allowed(self):
        """Email login is only offered while the server's `email_login` switch
        is ON (it starts OFF). EMAIL_LOGIN_ENABLED = True in delta_force_config.py
        is a local override for development builds."""
        override = str(accounts_mod._c("EMAIL_LOGIN_ENABLED", "")).strip().lower()
        return override in ("1", "true", "yes", "on") or self.accounts.flag("email_login")

    def _apply_email_login_visibility(self):
        btn = getattr(self, "native_login_btn", None)
        if btn is None:
            return
        try:
            shown = btn.winfo_manager() == "pack"
            if self._email_login_allowed() and not shown:
                btn.pack(fill="x", pady=(1 if self._rail_tight >= 2 else 3),
                         after=self.login_btn)
            elif not self._email_login_allowed() and shown:
                btn.pack_forget()
        except tk.TclError:
            return
        self.root.after_idle(self._fit_rail)

    def _apply_http_debug(self):
        """Admin-panel switch: full HTTP logging for this account."""
        on = self.accounts.debug_log
        live = bool(getattr(self.accounts, "_ent_live", False))
        first = not getattr(self, "_http_debug_seen", False)
        if live:                      # only the server's answer counts as "seen"
            self._http_debug_seen = True
        if on == httplog.is_on():
            return
        httplog.set_enabled(on)
        # Opening the panel is only for a switch flipped while the app is running;
        # at launch the panel keeps whatever the person chose last time.
        if on and not first:
            self.debug_var.set(True)
            self._toggle_debug_panel()

    def _on_accounts_changed(self):
        self._apply_http_debug()
        self._apply_email_login_visibility()
        self._apply_page_visibility()
        self._update_account_card()
        # A locked page may have just become usable (or the other way round).
        if self.active_section in TAB_FEATURES:
            self._show_section(self.active_section)

    def start_account_sign_in(self):
        if self._account_busy or not self.accounts.enabled:
            return
        self._account_busy = True
        self._account_cancel = threading.Event()
        cancel = self._account_cancel
        self._update_account_card()
        self.set_status("Finish signing in in your browser...")

        def worker():
            try:
                self.accounts.sign_in(timeout=180, cancel=cancel)
                self.msg_queue.put(("account_signin_done", None))
            except accounts_mod.SignInCancelled:
                self.msg_queue.put(("account_signin_done", "cancelled"))
            except Exception as e:
                self.msg_queue.put(("account_signin_error", str(e) or "Sign-in failed."))
        threading.Thread(target=worker, daemon=True, name="account-signin").start()

    def _cancel_account_sign_in(self):
        if self._account_cancel is not None:
            self._account_cancel.set()

    def _account_sign_out(self):
        threading.Thread(target=self.accounts.sign_out, daemon=True).start()

    def _open_upgrade_page(self):
        import webbrowser
        if self.accounts.upgrade_url:
            webbrowser.open(self.accounts.upgrade_url)

    def _update_account_card(self):
        body = getattr(self, "_account_body", None)
        if body is None:
            return
        try:
            if not body.winfo_exists():
                return
            for w in body.winfo_children():
                w.destroy()
        except tk.TclError:
            return
        c = self.colors
        st = self.accounts.status()

        def line(text, fg=None, font=("Segoe UI", 10), pady=(0, 0)):
            tk.Label(body, text=text, bg=c["SURFACE"], fg=fg or c["FG"], font=font,
                     anchor="w", justify="left", wraplength=640).pack(fill="x", pady=pady)

        if not st["signed_in"]:
            line("You're not signed in.", font=("Segoe UI Semibold", 11))
            line("Sign in with Discord to use player lookup and other online "
                 "features. Tracking your own matches works without an account.",
                 fg=c["FG_MUTED"], pady=(2, 12))
            row = tk.Frame(body, bg=c["SURFACE"])
            row.pack(fill="x")
            if self._account_busy:
                tk.Label(row, text="Waiting for your browser...", bg=c["SURFACE"],
                         fg=c["FG_MUTED"], font=("Segoe UI", 10)).pack(side="left")
                self._pill_button(row, "Cancel",
                                  self._cancel_account_sign_in).pack(side="left", padx=(12, 0))
            else:
                self._pill_button(row, "Sign in with Discord",
                                  self.start_account_sign_in, primary=True).pack(side="left")
            return

        head = tk.Frame(body, bg=c["SURFACE"])
        head.pack(fill="x")
        tk.Label(head, text=st["name"] or st["email"] or "Signed in", bg=c["SURFACE"],
                 fg=c["FG"], font=("Segoe UI Semibold", 12)).pack(side="left")
        status_pill(head, c, st["tier"].title(),
                    "good" if st["tier"] == "pro" else "neutral").pack(side="left", padx=(10, 0))
        if st["email"] and st["name"]:
            line(st["email"], fg=c["FG_MUTED"], pady=(2, 0))
        if st["banned"]:
            line(st["banned"], fg=c["NEGATIVE"], pady=(8, 0))
        elif st["lookups_limit"] is not None:
            line(f"Lookup requests today: {st['lookups_used']} of {st['lookups_limit']}",
                 fg=c["FG_MUTED"], pady=(8, 0))
        elif st["lookups_used"]:
            line(f"Lookup requests today: {st['lookups_used']}", fg=c["FG_MUTED"], pady=(8, 0))
        if st["stale"]:
            line("Couldn't reach the server for a while. Showing your last known plan.",
                 fg=c["FG_MUTED"], font=("Segoe UI", 9), pady=(4, 0))
        row = tk.Frame(body, bg=c["SURFACE"])
        row.pack(fill="x", pady=(14, 0))
        self._pill_button(row, "Sign out", self._account_sign_out).pack(side="left")
        if st["upgrade_url"] and st["tier"] != "pro":
            self._pill_button(row, "Upgrade", self._open_upgrade_page,
                              primary=True).pack(side="left", padx=(10, 0))

    def _build_locked_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["_locked"] = frame
        self._locked_body = tk.Frame(frame, bg=c["BG_TOP"])
        self._locked_body.pack(fill="both", expand=True)

    def _render_locked(self, key, decision):
        c = self.colors
        body = self._locked_body
        for w in body.winfo_children():
            w.destroy()
        title = PAGE_TITLES.get(key, key.title())
        tk.Label(body, text=title, bg=c["BG_TOP"], fg=c["FG"],
                 font=("Segoe UI Semibold", 22), anchor="w").pack(fill="x", pady=(0, 14))
        card = Card(body, c, padding=(28, 26), radius=14)
        card.pack(fill="x")
        headline = {"signin": f"Sign in to use {title}",
                    "locked": f"{title} is part of Pro",
                    "banned": "Account suspended",
                    "disabled": f"{title} is unavailable"}.get(decision.reason, title)
        tk.Label(card.body, text=headline, bg=c["SURFACE"], fg=c["FG"],
                 font=("Segoe UI Semibold", 15), anchor="w").pack(fill="x")
        message = decision.message
        if decision.reason == "locked":
            message = ("Upgrade your plan to use it." if self.accounts.upgrade_url
                       else "It isn't included in your current plan.")
        tk.Label(card.body, text=message, bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 10), anchor="w", justify="left",
                 wraplength=640).pack(fill="x", pady=(6, 16))
        row = tk.Frame(card.body, bg=c["SURFACE"])
        row.pack(fill="x")
        if decision.reason == "signin":
            self._pill_button(row, "Sign in with Discord", self.start_account_sign_in,
                              primary=True).pack(side="left")
        elif decision.reason == "locked" and self.accounts.upgrade_url:
            self._pill_button(row, "See Pro", self._open_upgrade_page,
                              primary=True).pack(side="left")

    def _choose_banner_image(self):
        if not HAVE_PIL:
            messagebox.showinfo("Banner picture",
                                "Banner pictures aren't available in this version.")
            return
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="Choose a banner picture",
            filetypes=[("Pictures", "*.png *.jpg *.jpeg *.webp *.bmp"),
                       ("All files", "*.*")])
        if not path:
            return
        try:
            Image.open(path).verify()
        except Exception:
            messagebox.showerror("Banner picture", "That file isn't a picture "
                                 "this app can open.")
            return
        _save_settings({"banner_image": path})
        self.settings["banner_image"] = path
        self.header_banner.set_custom_image(path)

    def _clear_banner_image(self):
        _save_settings({"banner_image": ""})
        self.settings["banner_image"] = ""
        self.header_banner.set_custom_image(None)

    def _update_overlay_status_label(self):
        if not hasattr(self, "overlay_status_label"):
            return
        c = self.colors
        if not self.settings.get("overlay_enabled"):
            self.overlay_status_label.configure(
                text="Off.",
                fg=c["FG_MUTED"])
        elif not overlay_mod.IS_WINDOWS:
            self.overlay_status_label.configure(
                text="Shortcuts only work on Windows.", fg=c["NEGATIVE"])
        elif self.hotkey_listener.is_registered():
            _, _, label = overlay_mod.resolve_hotkey(self.settings)
            self.overlay_status_label.configure(
                text=f"Active — press {label} anywhere to show or hide it.",
                fg=c["POSITIVE"])
        else:
            err = self.hotkey_listener.last_error or "Couldn't register the shortcut."
            self.overlay_status_label.configure(text=err, fg=c["NEGATIVE"])

    def _on_overlay_enabled_toggle(self):
        enabled = self.settings_overlay_var.get()
        _save_settings({"overlay_enabled": enabled})
        self.settings["overlay_enabled"] = enabled
        if enabled:
            self._start_hotkey_listener()
        else:
            self._stop_hotkey_listener()
            self.overlay.hide()
        self._update_overlay_status_label()

    def _on_overlay_hotkey_change(self):
        label = self.overlay_hotkey_var.get()
        _save_settings({"overlay_hotkey": label, "overlay_hotkey_source": "preset"})
        self.settings["overlay_hotkey"] = label
        self.settings["overlay_hotkey_source"] = "preset"
        if hasattr(self, "custom_hotkey_label"):
            self.custom_hotkey_label.configure(text="Using the preset above")
        if self.settings.get("overlay_enabled"):
            self._start_hotkey_listener()  # .start() already stops any previous one
        self._update_overlay_status_label()

    def _show_hotkey_capture_dialog(self, prefix: str = "overlay",
                                    title: str = "Set Overlay Shortcut",
                                    on_captured=None):
        """Records a hotkey the person presses themselves, rather than
        picking from HOTKEY_PRESETS. On Windows, Tk's event.keycode maps
        directly onto the Win32 virtual-key code RegisterHotKey wants -
        no translation table needed (this is specific to Tk's Windows
        port; the general hotkey feature is already Windows-only, so
        that's the only platform this needs to be true on).

        Modifier state is tracked by hand via press/release on the
        modifier keys themselves (Control_L/R, Shift_L/R, Alt_L/R, and
        the Windows key), rather than trusting event.state's modifier
        bits - holding Alt specifically can route through a different
        Windows message (WM_SYSKEYDOWN) that doesn't reliably surface in
        a plain <KeyPress> binding's state, so trusting the bitmask alone
        risks silently dropping Alt from a captured combination.

        prefix picks which independent hotkey this capture is FOR (see
        overlay_mod.resolve_hotkey) - the main overlay's or the Player
        Lookup search overlay's - so this one dialog serves both rather
        than each needing its own near-identical copy. on_captured(label),
        if given, runs after settings are saved, so each caller can do
        its OWN "apply the new hotkey" work (which listener to restart,
        which status label to update) without this dialog needing to
        know about either one specifically.
        """
        try:
            c = self.colors
            win = tk.Toplevel(self.root)
            win.title(title)
            win.configure(bg=c["BG_TOP"])
            win.resizable(False, False)
            win.transient(self.root)
            win.geometry("380x1")

            body = tk.Frame(win, bg=c["BG_TOP"], padx=28, pady=24)
            body.pack(fill="both", expand=True)
            tk.Label(body, text="Press your shortcut now", bg=c["BG_TOP"],
                     fg=c["FG"], font=("Segoe UI Semibold", 14),
                     anchor="w").pack(fill="x", pady=(0, 8))
            tk.Label(body, text="Hold Ctrl, Alt or Shift, then press a key. Esc cancels.",
                     bg=c["BG_TOP"], fg=c["FG_DIM"], font=("Segoe UI", 10),
                     anchor="w", justify="left", wraplength=324).pack(
                fill="x", pady=(0, 16))
            preview = tk.Label(body, text="...", bg=c["SURFACE"], fg=c["FG"],
                               font=("Segoe UI Semibold", 13), anchor="center")
            preview.pack(fill="x", ipady=10)
            error_label = tk.Label(body, text="", bg=c["BG_TOP"], fg=c["NEGATIVE"],
                                   font=("Segoe UI", 9), anchor="w")
            error_label.pack(fill="x", pady=(8, 0))

            held = set()
            mod_keysyms = {"Control_L": "Ctrl", "Control_R": "Ctrl",
                          "Shift_L": "Shift", "Shift_R": "Shift",
                          "Alt_L": "Alt", "Alt_R": "Alt"}

            def held_text():
                order = [m for m in ("Ctrl", "Alt", "Shift") if m in held]
                return "+".join(order) if order else "..."

            def format_key_name(keysym):
                names = {"F1": "F1", "F2": "F2", "F3": "F3", "F4": "F4", "F5": "F5",
                        "F6": "F6", "F7": "F7", "F8": "F8", "F9": "F9", "F10": "F10",
                        "F11": "F11", "F12": "F12", "space": "Space",
                        "Tab": "Tab", "Return": "Enter", "BackSpace": "Backspace",
                        "Delete": "Delete", "Insert": "Insert", "Home": "Home",
                        "End": "End", "Prior": "Page Up", "Next": "Page Down",
                        "Up": "Up", "Down": "Down", "Left": "Left", "Right": "Right"}
                if keysym in names:
                    return names[keysym]
                if len(keysym) == 1:
                    return keysym.upper()
                return keysym

            def on_key_release(event):
                mod = mod_keysyms.get(event.keysym)
                if mod:
                    held.discard(mod)
                    preview.configure(text=held_text())

            def on_key_press(event):
                if event.keysym == "Escape":
                    win.destroy()
                    return "break"
                mod = mod_keysyms.get(event.keysym)
                if mod:
                    held.add(mod)
                    preview.configure(text=held_text())
                    return "break"
                if not held:
                    error_label.configure(
                        text="Add Ctrl, Alt or Shift. A single key isn't a safe shortcut.")
                    return "break"
                if event.keycode == 0:
                    error_label.configure(text="Didn't recognize that key - try another.")
                    return "break"

                mods = 0
                if "Ctrl" in held:
                    mods |= overlay_mod.MOD_CONTROL
                if "Alt" in held:
                    mods |= overlay_mod.MOD_ALT
                if "Shift" in held:
                    mods |= overlay_mod.MOD_SHIFT
                label = held_text() + "+" + format_key_name(event.keysym)

                self.settings[f"{prefix}_hotkey_mods"] = mods
                self.settings[f"{prefix}_hotkey_vk"] = event.keycode
                self.settings[f"{prefix}_hotkey_custom_label"] = label
                self.settings[f"{prefix}_hotkey_source"] = "custom"
                _save_settings({
                    f"{prefix}_hotkey_mods": mods,
                    f"{prefix}_hotkey_vk": event.keycode,
                    f"{prefix}_hotkey_custom_label": label,
                    f"{prefix}_hotkey_source": "custom",
                })
                if on_captured:
                    on_captured(label)
                win.destroy()
                return "break"

            win.bind("<KeyPress>", on_key_press)
            win.bind("<KeyRelease>", on_key_release)

            win.update_idletasks()
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
            win.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")
            win.grab_set()
            win.focus_force()
        except Exception:
            pass

    def _on_overlay_hotkey_captured(self, label: str):
        if self.settings.get("overlay_enabled"):
            self._start_hotkey_listener()
        self._update_overlay_status_label()
        if hasattr(self, "custom_hotkey_label"):
            self.custom_hotkey_label.configure(text=f"Current: {label}")

    def _update_search_overlay_status_label(self):
        if not hasattr(self, "search_overlay_status_label"):
            return
        c = self.colors
        if not self.settings.get("search_overlay_enabled"):
            self.search_overlay_status_label.configure(
                text="Off.",
                fg=c["FG_MUTED"])
        elif not overlay_mod.IS_WINDOWS:
            self.search_overlay_status_label.configure(
                text="Shortcuts only work on Windows.", fg=c["NEGATIVE"])
        elif self.search_hotkey_listener.is_registered():
            _, _, label = overlay_mod.resolve_hotkey(
                self.settings, prefix="search", default_label="Ctrl+Shift+O")
            self.search_overlay_status_label.configure(
                text=f"Active — press {label} anywhere to search.",
                fg=c["POSITIVE"])
        else:
            err = (self.search_hotkey_listener.last_error
                  or "Couldn't register the shortcut.")
            self.search_overlay_status_label.configure(text=err, fg=c["NEGATIVE"])

    def _on_search_overlay_enabled_toggle(self):
        enabled = self.settings_search_overlay_var.get()
        _save_settings({"search_overlay_enabled": enabled})
        self.settings["search_overlay_enabled"] = enabled
        if enabled:
            self._start_search_hotkey_listener()
        else:
            self._stop_search_hotkey_listener()
            self.search_overlay.hide()
        self._update_search_overlay_status_label()

    def _on_search_hotkey_change(self):
        label = self.search_hotkey_var.get()
        _save_settings({"search_hotkey": label, "search_hotkey_source": "preset"})
        self.settings["search_hotkey"] = label
        self.settings["search_hotkey_source"] = "preset"
        if hasattr(self, "search_custom_hotkey_label"):
            self.search_custom_hotkey_label.configure(text="Using the preset above")
        if self.settings.get("search_overlay_enabled"):
            self._start_search_hotkey_listener()
        self._update_search_overlay_status_label()

    def _on_search_hotkey_captured(self, label: str):
        if self.settings.get("search_overlay_enabled"):
            self._start_search_hotkey_listener()
        self._update_search_overlay_status_label()
        if hasattr(self, "search_custom_hotkey_label"):
            self.search_custom_hotkey_label.configure(text=f"Current: {label}")

    def _on_minimize_to_tray_toggle(self):
        enabled = self.settings_tray_var.get()
        _save_settings({"minimize_to_tray": enabled})
        self.settings["minimize_to_tray"] = enabled

    def _installed_by_installer(self):
        """True for a copy the installer set up (it sits next to Inno's uninstaller).
        The installer already asked about starting with Windows, so the app must
        not second-guess that answer."""
        try:
            return (Path(sys.executable).parent / "unins000.exe").exists()
        except Exception:
            return False

    def _reconcile_startup_state(self):
        """Keep the Start-with-Windows switches telling the truth, and apply the
        new-install default.
          * If Windows already has a startup entry for us (the installer's tick box,
            or the person's own choice), make Settings show it.
          * If this is a brand-new PORTABLE copy (the installer asks, so it is left
            alone) and nothing is registered, start with Windows by default,
            minimized, and say so in the status bar.
        Existing installs (a settings file already existed) are never changed."""
        if not startup_mod.IS_WINDOWS:
            return
        try:
            cmd = startup_mod.get_registered_command()
            changes = {}
            if cmd is not None:
                minimized = "--minimized" in cmd
                if not self.settings.get("start_on_boot"):
                    changes["start_on_boot"] = True
                if bool(self.settings.get("start_minimized")) != minimized:
                    changes["start_minimized"] = minimized
            elif (_theme_module.FIRST_RUN and getattr(sys, "frozen", False)
                  and not self._installed_by_installer()):
                if startup_mod.set_enabled(True, minimized=True):
                    changes = {"start_on_boot": True, "start_minimized": True}
                    self.set_status("DF Tracker will start with Windows, minimized. "
                                    "You can change this in Settings \u2192 Startup.")
            if changes:
                self.settings.update(changes)
                _save_settings(changes)
                if hasattr(self, "settings_boot_var"):
                    self.settings_boot_var.set(bool(self.settings.get("start_on_boot")))
                if hasattr(self, "settings_boot_minimized_var"):
                    self.settings_boot_minimized_var.set(bool(self.settings.get("start_minimized")))
            self._update_startup_status_label()
        except Exception:
            pass

    def _repair_startup_entry(self):
        """If Start-on-boot is on but the Run entry points at an old
        location (app folder moved or re-extracted), fix it quietly."""
        if self.settings.get("start_on_boot"):
            startup_mod.repair_if_stale(self.settings.get("start_minimized", False))

    def _update_startup_status_label(self):
        if not hasattr(self, "startup_status_label"):
            return
        c = self.colors
        if not startup_mod.IS_WINDOWS:
            self.startup_status_label.configure(
                text="Start with Windows is only available on Windows.", fg=c["NEGATIVE"])
        elif self.settings.get("start_on_boot") and not startup_mod.is_enabled():
            self.startup_status_label.configure(
                text="Couldn't set this up. Your account may not allow it.",
                fg=c["NEGATIVE"])
        elif self.settings.get("start_on_boot"):
            self.startup_status_label.configure(
                text="Starts with Windows.",
                fg=c["POSITIVE"])
        else:
            self.startup_status_label.configure(text="Off.", fg=c["FG_MUTED"])

    def _on_start_on_boot_toggle(self):
        enabled = self.settings_boot_var.get()
        minimized = self.settings_boot_minimized_var.get()
        ok = startup_mod.set_enabled(enabled, minimized=minimized)
        # Reflect reality: if the registry write failed, don't claim the
        # setting is on just because the checkbox is checked - leave the
        # checkbox as the user left it (their intent), but the status
        # label (updated below) will say it didn't actually take.
        _save_settings({"start_on_boot": enabled})
        self.settings["start_on_boot"] = enabled
        self._update_startup_status_label()
        if enabled and not ok:
            messagebox.showerror(
                "Couldn't enable startup",
                "Windows blocked this change. It may be restricted on work "
                "computers.", parent=self.root)

    def _on_start_minimized_toggle(self):
        minimized = self.settings_boot_minimized_var.get()
        _save_settings({"start_minimized": minimized})
        self.settings["start_minimized"] = minimized
        # Keep the registry command line in sync immediately, not just
        # the next time start_on_boot itself gets toggled - otherwise
        # flipping this alone would silently not take effect until the
        # user also re-toggled the main checkbox.
        if self.settings.get("start_on_boot"):
            startup_mod.set_enabled(True, minimized=minimized)

    def _open_data_folder(self):
        try:
            folder = APP_DATA_DIR
            if sys.platform.startswith("win"):
                subprocess.Popen(["explorer", str(folder)])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as e:
            messagebox.showerror("Couldn't open folder", str(e), parent=self.root)

    def _refresh_data_stats(self):
        if not hasattr(self, "data_stats_label"):
            return
        cache = core.load_cache()
        n_matches = len(cache.get("matches", {}))
        n_details = len(cache.get("details", {}))
        size = 0
        try:
            size = core.CACHE_FILE.stat().st_size
        except OSError:
            pass

        last = (self._last_refresh_ts.strftime("%Y-%m-%d %H:%M:%S")
                if self._last_refresh_ts else "never")
        src = core.credential_source()

        self.data_stats_label.configure(
            text=(
                f"Cached matches: {n_matches}\n"
                f"Cached match details: {n_details}\n"
                f"Cache file size: {size / 1024:.1f} KB\n"
                f"Last refresh: {last}\n"
                f"Credentials: {src}"
            )
        )

    def _update_auto_status_label(self):
        if not hasattr(self, "auto_status_label"):
            return
        if not self.auto_refresh_var.get():
            self.auto_status_label.configure(
                text="Auto-refresh is off. Use Quick Refresh manually.")
            return
        mins = self.settings.get("auto_refresh_minutes",
                                 DEFAULT_AUTO_REFRESH_MINUTES)
        nxt = ""
        if self._auto_refresh_after_id is not None:
            nxt = f"  ·  next in ~{mins} min"
        last = (self._last_refresh_ts.strftime("%H:%M:%S")
                if self._last_refresh_ts else "—")
        self.auto_status_label.configure(
            text=f"Running every {mins} min.  Last refresh: {last}{nxt}")

    # ------------------------------------------------------------------
    # Auto-refresh loop
    # ------------------------------------------------------------------
    def _schedule_next_auto_refresh(self):
        self._cancel_auto_refresh()
        if not self.auto_refresh_var.get():
            self._update_auto_status_label()
            return
        try:
            mins = int(self.settings.get("auto_refresh_minutes",
                                          DEFAULT_AUTO_REFRESH_MINUTES))
        except (TypeError, ValueError):
            mins = DEFAULT_AUTO_REFRESH_MINUTES
        ms = mins * 60 * 1000
        self._auto_refresh_after_id = self.root.after(ms, self._auto_refresh_tick)
        self._update_auto_status_label()

    def _cancel_auto_refresh(self):
        if self._auto_refresh_after_id is not None:
            try:
                self.root.after_cancel(self._auto_refresh_after_id)
            except tk.TclError:
                pass
            self._auto_refresh_after_id = None

    def _auto_refresh_tick(self):
        self._auto_refresh_after_id = None
        if not self.auto_refresh_var.get():
            return

        # Don't step on an in-flight fetch or login. Reschedule for a short
        # delay instead of skipping the cycle entirely.
        if (self.match_busy or self.quick_busy
                or self.profile_busy or self._login_busy):
            self._auto_refresh_after_id = self.root.after(
                30_000, self._auto_refresh_tick)
            self.set_status("Auto-refresh skipped (another fetch is running).")
            return

        self.set_status("Auto-refresh: fetching new matches…")
        core.set_debug(self.debug_var.get())
        threading.Thread(target=self._auto_refresh_worker,
                         daemon=True).start()

    def _auto_refresh_worker(self):
        try:
            cache = core.refresh_today(
                on_progress=lambda m: self.msg_queue.put(("auto_progress", m)),
                on_debug=lambda m: self.msg_queue.put(("debug", m)),
            )
            self.msg_queue.put(("auto_done", cache))
        except Exception as e:
            self.msg_queue.put(("auto_error", str(e)))

    def _on_auto_refresh_done(self, cache):
        """Called from the queue handler when an auto-refresh finishes."""
        prev_count = len(self.rows)
        self.rows = core.build_rows(cache)
        new_count = max(0, len(self.rows) - prev_count)
        self._last_refresh_ts = datetime.now()
        self._last_refresh_new = new_count

        self._rerender_section(self.active_section)

        if new_count:
            msg = f"Auto-refresh: +{new_count} new match{'es' if new_count != 1 else ''}."
        else:
            msg = "Auto-refresh: no new matches."
        self.set_status(msg)

        if new_count and self.notify_var.get():
            self._show_toast(
                "New matches fetched",
                f"{new_count} new match{'es' if new_count != 1 else ''} added "
                f"to your history.")

        # Discord presence needs to reflect new data. It's fine to push
        # immediately; the RPC layer will rate-limit as needed.
        try:
            import delta_force_rpc
            if delta_force_rpc.is_enabled():
                delta_force_rpc.update_presence(self.rows, self.profile_data)
        except Exception:
            pass

        self._refresh_data_stats()
        self._schedule_next_auto_refresh()
        self._maybe_auto_sync()

    def _on_auto_refresh_error(self, err):
        self.set_status(f"Auto-refresh failed: {err}")
        self._schedule_next_auto_refresh()

    def _show_toast(self, title: str, message: str, duration_ms: int = 4000):
        """Lightweight toast. Toplevel near bottom-right, auto-fades."""
        try:
            c = self.colors
            toast = tk.Toplevel(self.root)
            toast.overrideredirect(True)
            toast.configure(bg=c["BORDER"])
            toast.attributes("-topmost", True)

            inner = tk.Frame(toast, bg=c["SURFACE"])
            inner.pack(padx=1, pady=1, fill="both", expand=True)
            tk.Label(inner, text=title, bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI Semibold", 10), anchor="w").pack(
                fill="x", padx=14, pady=(10, 2))
            tk.Label(inner, text=message, bg=c["SURFACE"], fg=c["FG_DIM"],
                     font=("Segoe UI", 9), anchor="w", wraplength=300,
                     justify="left").pack(fill="x", padx=14, pady=(0, 12))

            toast.update_idletasks()
            w = toast.winfo_width()
            h = toast.winfo_height()
            x = self.root.winfo_rootx() + self.root.winfo_width() - w - 24
            y = self.root.winfo_rooty() + self.root.winfo_height() - h - 60
            toast.geometry(f"+{x}+{y}")

            def close_toast():
                try:
                    toast.destroy()
                except tk.TclError:
                    pass
            toast.after(duration_ms, close_toast)
        except Exception:
            pass

    def _toggle_debug_panel(self):
        core.set_debug(self.debug_var.get())
        _save_settings({"show_debug_log": bool(self.debug_var.get())})
        if self.debug_var.get():
            self.debug_frame.pack(side="bottom", fill="x")
        else:
            self.debug_frame.pack_forget()

    # ------------------------------------------------------------------
    # Discord Rich Presence
    # ------------------------------------------------------------------
    def _toggle_rpc(self):
        on = self.rpc_var.get()
        try:
            import delta_force_rpc
        except ImportError:
            self.rpc_var.set(False)
            messagebox.showinfo(
                "Discord RPC unavailable",
                "Discord presence isn't available in this version.",
                parent=self.root,
            )
            return

        if not delta_force_rpc.is_available():
            self.rpc_var.set(False)
            messagebox.showinfo(
                "Discord RPC unavailable",
                "Discord presence isn't available in this version.",
                parent=self.root,
            )
            return

        delta_force_rpc.set_show_button(self.settings.get("discord_rpc_button", True))
        if on:
            ok = delta_force_rpc.enable()
            if ok:
                self.set_status("Discord Rich Presence enabled.")
                try:
                    delta_force_rpc.update_presence(
                        self.rows, self.profile_data)
                except Exception:
                    pass
            else:
                err = delta_force_rpc.last_error() or "unknown error"
                self.rpc_var.set(False)
                messagebox.showinfo(
                    "Discord RPC couldn't connect",
                    f"{err}\n\nIs Discord running?",
                    parent=self.root,
                )
        else:
            delta_force_rpc.disable()
            self.set_status("Discord Rich Presence disabled.")

        _save_settings({"discord_rpc": self.rpc_var.get()})

    def _restore_rpc_state(self):
        if not getattr(self, "rpc_var", None) or not self.rpc_var.get():
            return
        try:
            import delta_force_rpc
        except ImportError:
            self.rpc_var.set(False)
            return
        if not delta_force_rpc.is_available():
            self.rpc_var.set(False)
            return
        delta_force_rpc.set_show_button(self.settings.get("discord_rpc_button", True))
        if delta_force_rpc.enable():
            try:
                delta_force_rpc.update_presence(self.rows, self.profile_data)
            except Exception:
                pass
            self.set_status("Discord Rich Presence enabled.")
        else:
            self.rpc_var.set(False)
            self.set_status("Discord RPC couldn't connect (is Discord running?).")

    # ------------------------------------------------------------------
    # Login (embedded browser)
    # ------------------------------------------------------------------
    def start_browser_login(self):
        if self._login_busy:
            return
        self._login_busy = True
        self.set_status("Opening browser for login…")
        self._update_busy_state()

        def worker():
            try:
                import delta_force_login
                delta_force_login.run(headless=False, persistent=False)
                self.msg_queue.put(("login_done", None))
            except ImportError as e:
                self.msg_queue.put((
                    "login_error",
                    "Playwright isn't installed.\n\n"
                    "Run:\n  pip install playwright\n"
                    "  playwright install chromium\n\n"
                    f"({e})"
                ))
            except Exception as e:
                self.msg_queue.put(("login_error", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def start_native_login(self):
        """Email/password login in-app (captcha shown only if the server
        asks for it). On success the headless session capture runs, so the
        rest of the app behaves exactly as after the browser login."""
        if self._login_busy:
            return
        # Second layer behind the hidden button: also refuse here, so the
        # server switch can't be bypassed by a stale window or shortcut.
        if not self._email_login_allowed():
            messagebox.showinfo("Email login", "Email login isn't available right now.\n"
                                "Use Log In (browser) instead.")
            return
        native_ui.open_login_dialog(self.root, self.colors, self.msg_queue)

    def _finish_native_login(self, payload):
        """Email login done: install openid/token straight into core (the
        stats API needs nothing else - no browser involved), then run the
        same post-login flow as the browser login."""
        sess = payload["session"]
        try:
            core.apply_native_session(
                sess["openid"], sess["token"], expire=sess.get("expire"))
        except Exception as e:
            messagebox.showerror("Login failed", str(e))
            self.set_status("Login failed.")
            return
        self._login_busy = True
        self._on_login_done()

    def _startup_gate(self):
        """First thing after launch. Until the disclaimer has been
        acknowledged once, nothing else (login prompt, changelog) happens
        - existing installs upgrading into this see it one time too."""
        if not self.settings.get("disclaimer_accepted"):
            self._show_disclaimer_dialog(on_accept=self._after_startup_gate)
            return
        self._after_startup_gate()

    def _after_startup_gate(self):
        self._maybe_prompt_login()
        self._maybe_show_whats_new()

    def _show_disclaimer_dialog(self, on_accept=None):
        """on_accept given: the first-run gate (I Understand / Quit -
        closing the window counts as Quit). on_accept None: a read-only
        viewer for Settings > About & Legal."""
        try:
            c = self.colors
            gate = on_accept is not None
            win = tk.Toplevel(self.root)
            win.title(legal_mod.DISCLAIMER_TITLE if gate else "Disclaimer")
            win.configure(bg=c["BG_TOP"])
            win.resizable(False, False)
            win.transient(self.root)
            win.geometry("500x1")  # fixed width; static wraplength below matches it

            body = tk.Frame(win, bg=c["BG_TOP"], padx=28, pady=24)
            body.pack(fill="both", expand=True)
            tk.Label(body, text="Unofficial fan-made tool", bg=c["BG_TOP"],
                     fg=c["FG"], font=("Segoe UI Semibold", 14),
                     anchor="w").pack(fill="x", pady=(0, 12))
            for i, para in enumerate(legal_mod.DISCLAIMER_PARAGRAPHS):
                tk.Label(body, text=para, bg=c["BG_TOP"],
                         fg=c["FG"] if i == 0 else c["FG_DIM"],
                         font=("Segoe UI", 10), anchor="w", justify="left",
                         wraplength=440).pack(fill="x", pady=(0, 10))

            buttons = tk.Frame(body, bg=c["BG_TOP"])
            buttons.pack(anchor="e", pady=(8, 0))

            def accept():
                self.settings["disclaimer_accepted"] = True
                _save_settings({"disclaimer_accepted": True})
                win.destroy()
                on_accept()

            def decline():
                win.destroy()
                self._on_close()

            if gate:
                self._pill_button(buttons, "Quit", decline).pack(side="left", padx=(0, 8))
                self._pill_button(buttons, "I Understand", accept,
                                  primary=True).pack(side="left")
                win.protocol("WM_DELETE_WINDOW", decline)
                win.accept, win.decline = accept, decline  # exposed for tests
            else:
                self._pill_button(buttons, "Close", win.destroy,
                                  primary=True).pack(side="left")

            win.update_idletasks()
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
            win.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")
            if gate:
                try:
                    win.grab_set()  # block the main window until answered
                except tk.TclError:
                    pass
                win.lift()
                win.focus_force()
        except Exception:
            pass

    def _show_text_window(self, title: str, text: str):
        """Read-only scrollable text (License, Third-Party Notices)."""
        try:
            c = self.colors
            win = tk.Toplevel(self.root)
            win.title(title)
            win.configure(bg=c["BG_TOP"])
            win.geometry("700x540")
            win.transient(self.root)
            frame = tk.Frame(win, bg=c["BG_TOP"], padx=16, pady=16)
            frame.pack(fill="both", expand=True)
            scroll = ttk.Scrollbar(frame, orient="vertical")
            box = tk.Text(frame, wrap="word", bg=c["SURFACE"], fg=c["FG_DIM"],
                          font=("Consolas", 9), relief="flat",
                          highlightthickness=0, padx=12, pady=10,
                          yscrollcommand=scroll.set)
            scroll.config(command=box.yview)
            scroll.pack(side="right", fill="y")
            box.pack(side="left", fill="both", expand=True)
            box.insert("1.0", text)
            box.configure(state="disabled")
        except Exception:
            pass

    def _make_labels_wrap_dynamic(self, container):
        """Binds each wrapped Label's wraplength to its actual rendered
        width. A fixed wraplength larger than the real width doesn't
        re-wrap, it clips the text (the recurring bug fixed one label at
        a time elsewhere in this file); doing it for a whole page at once
        means labels added later can't reintroduce it. Skips labels that
        already have a <Configure> binding of their own."""
        for w in container.winfo_children():
            if isinstance(w, tk.Label):
                try:
                    if int(w.cget("wraplength")) > 0 and not w.bind("<Configure>"):
                        w.bind("<Configure>",
                               lambda e: e.widget.configure(wraplength=e.width))
                except (tk.TclError, ValueError):
                    pass
            self._make_labels_wrap_dynamic(w)

    def _show_first_login_popup(self):
        """Shown once, specifically on someone's very first login (empty
        match cache) - the status bar message about "fetching your full
        match history" works fine for someone who already knows to look
        there, but a brand-new user has no reason to expect it or know
        where to look. This puts the same information somewhere they
        can't miss it: centered, with a real title bar, and dismissed
        manually rather than auto-fading like _show_toast - missing this
        one matters more than missing a routine "new matches" notice.

        Non-modal on purpose (no grab_set()) - the message itself says
        they can keep using the app while this runs, so it shouldn't
        block them from doing that.
        """
        try:
            c = self.colors
            win = tk.Toplevel(self.root)
            win.title("Fetching Your Match History")
            win.configure(bg=c["BG_TOP"])
            win.resizable(False, False)
            win.transient(self.root)
            # Fixed width, set before packing content: lets the message
            # label below use a wraplength computed to exactly match
            # this dialog's own (fixed, known) width, rather than
            # needing the dynamic <Configure>-based wraplength trick
            # used elsewhere in this app for labels whose container
            # width isn't known in advance (e.g. inside a scrollable
            # card). Here there's no such uncertainty - this dialog's
            # width is simply whatever this line sets.
            win.geometry("420x1")

            body = tk.Frame(win, bg=c["BG_TOP"], padx=28, pady=24)
            body.pack(fill="both", expand=True)

            tk.Label(body, text="Fetching Your Match History", bg=c["BG_TOP"],
                     fg=c["FG"], font=("Segoe UI Semibold", 14),
                     anchor="w").pack(fill="x", pady=(0, 12))

            tk.Label(
                body,
                text="First login: pulling your full match history. This can take a "
                     "few minutes.\n"
                     "\n"
                     "You can keep using the app. Progress shows in the status bar "
                     "at the bottom left.",
                bg=c["BG_TOP"], fg=c["FG_DIM"], font=("Segoe UI", 10),
                anchor="w", justify="left", wraplength=364,
            ).pack(fill="x", pady=(0, 20))

            btn = self._pill_button(body, "Got It", win.destroy, primary=True)
            btn.pack(anchor="e")

            win.update_idletasks()
            w = win.winfo_reqwidth()
            h = win.winfo_reqheight()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
            win.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            pass

    def _maybe_show_whats_new(self):
        """Shown at startup when the running version is newer than
        whatever this settings file last recorded - collects every
        CHANGELOG entry newer than that, not just the current version,
        so someone who skipped a few releases sees everything they
        missed rather than just the latest one.

        An empty last_seen_version (never recorded before - a brand-new
        install, or an existing one upgrading into this feature for the
        first time) shows nothing: there's no meaningful "since when" to
        compare against, and dumping the entire historical changelog on
        an existing user the first time this code runs would be noise,
        not news. Either way, this always ends by recording the current
        version as seen, establishing the baseline for next time.
        """
        last_seen = self.settings.get("last_seen_version", "")
        if last_seen and version_tuple(last_seen) < version_tuple(APP_VERSION):
            entries = [(v, bullets) for v, bullets in CHANGELOG.items()
                      if version_tuple(v) > version_tuple(last_seen)]
            entries.sort(key=lambda pair: version_tuple(pair[0]))
            if entries:
                self._show_whats_new_popup(entries)
        self.settings["last_seen_version"] = APP_VERSION
        _save_settings({"last_seen_version": APP_VERSION})

    def _show_whats_new_popup(self, entries):
        """The bullet list lives in a scrollable box with a capped height,
        with "Got It" pinned beneath it and the window clamped on-screen.

        _maybe_show_whats_new collects EVERY entry newer than the user's
        last-seen version, so someone who skipped a release sees several
        stacked. The first version of this dialog just grew to fit: from
        1.3.0 to 1.5.0 that was ~1080px on a 768px laptop screen, with the
        top above the screen edge and "Got It" below the bottom - a popup
        that couldn't be dismissed. When everything fits (the usual one-
        release upgrade) it looks exactly as before: no scrollbar.
        """
        try:
            c = self.colors
            win = tk.Toplevel(self.root)
            win.title("What's New")
            win.configure(bg=c["BG_TOP"])
            win.resizable(False, False)
            win.transient(self.root)
            win.geometry("460x1")  # fixed width - see _show_first_login_popup

            body = tk.Frame(win, bg=c["BG_TOP"], padx=28, pady=24)
            body.pack(fill="both", expand=True)

            tk.Label(body, text=f"What's New in v{APP_VERSION}", bg=c["BG_TOP"],
                     fg=c["FG"], font=("Segoe UI Semibold", 14),
                     anchor="w").pack(fill="x", pady=(0, 14))

            # Packed BEFORE the list, side="bottom": pack hands space out
            # in order, so a button packed last is the first thing clipped
            # when the window is too short.
            btn = self._pill_button(body, "Got It", win.destroy, primary=True)
            btn.pack(side="bottom", anchor="e", pady=(8, 0))

            holder = tk.Frame(body, bg=c["BG_TOP"])
            holder.pack(side="top", fill="both", expand=True)
            canvas = tk.Canvas(holder, bg=c["BG_TOP"], highlightthickness=0)
            scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
            inner = tk.Frame(canvas, bg=c["BG_TOP"])
            canvas.create_window((0, 0), window=inner, anchor="nw")
            inner.bind("<Configure>",
                       lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.configure(yscrollcommand=scroll.set)
            canvas.pack(side="left", fill="both", expand=True)

            multi = len(entries) > 1
            for version, bullets in entries:
                if multi:
                    tk.Label(inner, text=f"v{version}", bg=c["BG_TOP"],
                             fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                             anchor="w").pack(fill="x", pady=(0, 4))
                for bullet in bullets:
                    row = tk.Frame(inner, bg=c["BG_TOP"])
                    row.pack(fill="x", pady=(0, 8))
                    tk.Label(row, text="•", bg=c["BG_TOP"], fg=c["ACCENT"],
                             font=("Segoe UI", 10), anchor="nw",
                             width=2).pack(side="left")
                    tk.Label(row, text=bullet, bg=c["BG_TOP"], fg=c["FG_DIM"],
                             font=("Segoe UI", 10), anchor="w",
                             justify="left", wraplength=380).pack(
                        side="left", fill="x", expand=True)

            win.update_idletasks()
            needed = inner.winfo_reqheight()
            canvas.configure(width=inner.winfo_reqwidth(), height=needed)
            win.update_idletasks()
            screen_w, screen_h = win.winfo_screenwidth(), win.winfo_screenheight()
            # Leave room for the title bar and taskbar; everything that
            # isn't the list (title, button, padding) is "chrome".
            chrome = win.winfo_reqheight() - needed
            list_h = max(120, min(needed, screen_h - 140 - chrome))
            canvas.configure(height=list_h)
            if needed > list_h:
                scroll.pack(side="right", fill="y")
                bind_mousewheel_to_canvas(canvas)

            win.update_idletasks()
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
            x = max(0, min(x, screen_w - w))
            y = max(0, min(y, screen_h - h - 40))
            win.geometry(f"{w}x{h}+{x}+{y}")
            self._whats_new_win = win   # kept so tests/other code can find it
        except Exception:
            pass

    def _on_login_done(self):
        self._login_busy = False
        refreshed = core.refresh_credentials_from_browser(force=True)
        self._update_sidebar_profile()
        if refreshed:
            self.start_profile_fetch(silent=True)
            self.start_asset_calendar_fetch(silent=True)
            self.start_weekly_report_fetch(silent=True)
            self._maybe_prompt_community_optin()

            # First-ever login (nothing cached locally yet) gets the full
            # match history, not just Quick Refresh's first couple pages
            # (40 matches) - a brand new install showing only the 40 most
            # recent games looked broken/incomplete, and the person
            # shouldn't have to know to go find "Fetch All" themselves.
            # Returning users keep the lighter Quick Refresh on login,
            # since they already have their history and a full re-fetch
            # every login would just be slow for no benefit.
            cache = core.load_cache()
            if not cache.get("matches"):
                self.set_status(
                    f"Login captured ({core.credential_source()}) — this "
                    "is your first login, so fetching your full match "
                    "history now (this may take a little while)…")
                self._show_first_login_popup()
                self.start_fetch(True)
            else:
                self.set_status(f"Login captured ({core.credential_source()}) — "
                                "refreshing data…")
                self.start_quick_refresh()
        else:
            self.set_status("Login window closed without capturing credentials.")
        self._update_busy_state()

    def _maybe_prompt_community_optin(self):
        """One-time (per device) ask, right after a successful login,
        whether to join the community leaderboard. Never shown again
        after the first answer either way - a 'no' is respected, and a
        'yes' just leads to the normal Community tab from then on."""
        if not comm.SERVER_URL:
            return
        settings = _load_settings()
        if settings.get("community_prompted"):
            return
        _save_settings({"community_prompted": True})

        if comm.is_linked():
            return  # already joined some other way (e.g. via the tab)

        if not messagebox.askyesno(
                "Join the community leaderboard?",
                "Share your stats on the public leaderboard? Only the totals "
                "from your Overview tab are shared, under your in-game "
                "nickname.\n"
                "\n"
                "You can change this anytime in the Community tab.", parent=self.root):
            return

        nickname = None
        if self.profile_data:
            nickname = (self.profile_data.get("player_info") or {}).get("nickname")
        self._set_community_busy(True)
        threading.Thread(target=self._community_join_worker,
                         args=(nickname,), daemon=True).start()

    # ------------------------------------------------------------------
    # Avatar loading
    # ------------------------------------------------------------------
    def _avatar_disk_path(self, operator_id: str) -> Path:
        return AVATAR_DIR / f"{operator_id}.png"

    def _load_avatar_bytes(self, operator_id: str):
        if not operator_id or not HAVE_PIL:
            return None

        disk = self._avatar_disk_path(operator_id)
        if disk.exists():
            try:
                return disk.read_bytes()
            except Exception:
                pass

        url = core.operator_avatar(operator_id)
        if not url:
            return None

        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                data = resp.read()
            try:
                disk.write_bytes(data)
            except Exception:
                pass
            return data
        except Exception:
            return None

    def _install_avatar_bytes(self, operator_id: str, data, size: int = 26):
        if not operator_id or data is None or not HAVE_PIL:
            self._avatar_cache[operator_id] = None
            return
        if operator_id in self._avatar_cache:
            return

        try:
            img = Image.open(io.BytesIO(data)).convert("RGBA")
            w, h = img.size
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            img = img.crop((left, top, left + side, top + side))
            img = img.resize((size, size), Image.LANCZOS)

            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
            img.putalpha(mask)

            photo = ImageTk.PhotoImage(img)
            self._avatar_cache[operator_id] = photo
        except Exception:
            self._avatar_cache[operator_id] = None

    def _queue_avatar(self, operator_id: str):
        if not operator_id or not HAVE_PIL:
            return
        if operator_id in self._avatar_cache or operator_id in self._avatar_pending:
            return
        self._avatar_pending.add(operator_id)

        def worker(op_id=operator_id):
            data = self._load_avatar_bytes(op_id)
            self.msg_queue.put(("avatar_bytes", (op_id, data)))

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Item icon loading (Recent High-Value Items card)
    # ------------------------------------------------------------------
    ITEM_ICON_DIR = APP_DATA_DIR / "item_icons"

    def _item_icon_disk_path(self, item_id: str) -> Path:
        return self.ITEM_ICON_DIR / f"{item_id}.png"

    def _load_item_icon_bytes(self, item_id: str, image_url: str):
        if not item_id or not image_url or not HAVE_PIL:
            return None

        disk = self._item_icon_disk_path(item_id)
        if disk.exists():
            try:
                return disk.read_bytes()
            except Exception:
                pass

        try:
            with urllib.request.urlopen(image_url, timeout=8) as resp:
                data = resp.read()
            try:
                self.ITEM_ICON_DIR.mkdir(exist_ok=True)
                disk.write_bytes(data)
            except Exception:
                pass
            return data
        except Exception:
            return None

    def _install_item_icon_bytes(self, item_id: str, data, size: int = 40):
        if not item_id or data is None or not HAVE_PIL:
            self._item_icon_cache[item_id] = None
            return
        if item_id in self._item_icon_cache:
            return
        try:
            img = Image.open(io.BytesIO(data)).convert("RGBA")
            img.thumbnail((size, size), Image.LANCZOS)
            # Item art isn't square (see length/width in the catalog), so
            # letterbox onto a square canvas instead of cropping - cropping
            # a narrow item icon the way avatars are cropped would chop
            # off real content, not just background.
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2), img)
            self._item_icon_cache[item_id] = ImageTk.PhotoImage(canvas)
        except Exception:
            self._item_icon_cache[item_id] = None

    def _queue_item_icon(self, item_id: str, image_url: str):
        if not item_id or not HAVE_PIL:
            return
        if item_id in self._item_icon_cache or item_id in self._item_icon_pending:
            return
        self._item_icon_pending.add(item_id)

        def worker(iid=item_id, url=image_url):
            data = self._load_item_icon_bytes(iid, url)
            self.msg_queue.put(("item_icon_bytes", (iid, data)))

        threading.Thread(target=worker, daemon=True).start()

    def _prewarm_avatars(self):
        for r in self.rows[:500]:
            op_id = r.get("operator_id")
            if not op_id:
                continue
            self._queue_avatar(op_id)

    def _poll_avatars(self):
        if self._rebuilding:
            self.root.after(800, self._poll_avatars)
            return

        if self.active_section == "matches":
            for r in self.rows[:500]:
                op_id = r.get("operator_id")
                if op_id and op_id not in self._avatar_cache:
                    self._queue_avatar(op_id)

        loaded = sum(1 for v in self._avatar_cache.values() if v is not None)
        if loaded != self._last_avatar_count:
            self._last_avatar_count = loaded
            if self.active_section == "matches":
                self._refresh_matches()

        self.root.after(800, self._poll_avatars)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Door Codes page
    # ------------------------------------------------------------------
    DOOR_STALE_SECONDS = 300      # re-fetch on page open if older than this

    def _build_doors_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["doors"] = frame

        self._section_heading(
            frame, "Door Codes",
            "The private room door codes for each map. Click a code to copy it.")

        bar = tk.Frame(frame, bg=c["BG_TOP"])
        bar.pack(fill="x", pady=(0, 16))
        self._pill_button(bar, "Refresh",
                          lambda: self.start_door_codes_fetch(force=True),
                          primary=True, height=34).pack(side="left")
        self.doors_status = tk.Label(bar, text="", bg=c["BG_TOP"],
                                     fg=c["FG_MUTED"], font=("Segoe UI", 9))
        self.doors_status.pack(side="left", padx=14)

        self.doors_grid = tk.Frame(frame, bg=c["BG_TOP"])
        self.doors_grid.pack(fill="x")
        for col in range(3):
            self.doors_grid.columnconfigure(col, weight=1, uniform="doors")

        tk.Label(frame, text="Codes change regularly, so refresh if one doesn't "
                             "work. No login is needed for this page.",
                 bg=c["BG_TOP"], fg=c["FG_MUTED"], font=("Segoe UI", 9),
                 anchor="w", justify="left").pack(fill="x", pady=(16, 0))

    def start_door_codes_fetch(self, force: bool = False):
        if self._door_codes_busy:
            return
        age = (time.time() - self._door_codes_ts) if self._door_codes_ts else None
        if not force and age is not None and age < self.DOOR_STALE_SECONDS:
            return
        self._door_codes_busy = True
        self._door_codes_error = ""
        self._render_doors()
        core.set_debug(self.debug_var.get())

        def worker():
            try:
                items = core.pull_door_codes(
                    on_debug=lambda m: self.msg_queue.put(("debug", m)))
                self.msg_queue.put(("door_codes_result", (items, None)))
            except Exception as e:
                self.msg_queue.put(("door_codes_result", (None, str(e))))

        threading.Thread(target=worker, daemon=True).start()

    def _on_door_codes_result(self, payload):
        items, err = payload
        self._door_codes_busy = False
        if err:
            # Keep showing the last good codes, but say they may be old.
            self._door_codes_error = err
        else:
            self._door_codes = items
            self._door_codes_ts = time.time()
            self._door_codes_error = ""
        if self.active_section == "doors":
            self._render_doors()

    def _refresh_doors(self):
        self._render_doors()
        self.start_door_codes_fetch()

    def _copy_door_code(self, name: str, code: str):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(code)
            self.root.update_idletasks()
            self._show_toast("Copied", f"{name} door code {code} copied.")
        except tk.TclError:
            self.set_status("Couldn't copy to clipboard.")

    def _render_doors(self):
        if not hasattr(self, "doors_grid"):
            return
        c = self.colors
        for w in self.doors_grid.winfo_children():
            w.destroy()

        if self._door_codes_busy:
            status = "Updating..."
        elif self._door_codes_error and self._door_codes:
            status = "Couldn't update - these codes may be out of date."
        elif self._door_codes_ts:
            status = "Updated " + datetime.fromtimestamp(
                self._door_codes_ts).strftime("%H:%M:%S")
        else:
            status = ""
        self.doors_status.configure(text=status)

        if not self._door_codes:
            if self._door_codes_busy:
                msg = "Loading door codes..."
            elif self._door_codes_error:
                msg = ("Couldn't load door codes: "
                       f"{self._door_codes_error}\nCheck your connection "
                       "and press Refresh.")
            else:
                msg = "No door codes loaded yet."
            tk.Label(self.doors_grid, text=msg, bg=c["BG_TOP"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 10), anchor="w", justify="left"
                     ).grid(row=0, column=0, columnspan=3, sticky="w")
            return

        for i, it in enumerate(self._door_codes):
            card = Card(self.doors_grid, c, padding=(18, 16), radius=14,
                        shadow=False)
            card.grid(row=i // 3, column=i % 3, sticky="nsew",
                      padx=(0 if i % 3 == 0 else 8, 0 if i % 3 == 2 else 8),
                      pady=(0, 14))
            name_l = tk.Label(card.body, text=it["name"].upper(),
                              bg=c["SURFACE"], fg=c["FG_MUTED"],
                              font=("Segoe UI", 9, "bold"), anchor="w")
            name_l.pack(fill="x")
            code_l = tk.Label(card.body, text=it["code"], bg=c["SURFACE"],
                              fg=c["ACCENT"], font=("Consolas", 30, "bold"),
                              anchor="w")
            code_l.pack(fill="x", pady=(4, 0))
            hint_l = tk.Label(card.body, text="Click to copy", bg=c["SURFACE"],
                              fg=c["FG_MUTED"], font=("Segoe UI", 8), anchor="w")
            hint_l.pack(fill="x")
            for w in (card, card.body, name_l, code_l, hint_l):
                w.configure(cursor="hand2")
                w.bind("<Button-1>", lambda e, n=it["name"], cd=it["code"]:
                       self._copy_door_code(n, cd))

    # ------------------------------------------------------------------
    # Reds page (every red item collected)
    # ------------------------------------------------------------------
    REDS_STALE_SECONDS = 600

    @staticmethod
    def _compact_money(v: int) -> str:
        v = int(v or 0)
        for div, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
            if abs(v) >= div:
                return f"{v / div:.2f}{suffix}"
        return f"{v:,}"

    def _build_reds_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["reds"] = frame

        self._section_heading(
            frame, "Reds",
            "Every red item you have collected, with how many and what they "
            "are worth.")

        stats = tk.Frame(frame, bg=c["BG_TOP"])
        stats.pack(fill="x", pady=(0, 14))
        self.reds_stat_labels = {}
        for col, (key, label) in enumerate([("total", "TOTAL REDS"),
                                            ("types", "UNIQUE REDS"),
                                            ("value", "TOTAL VALUE")]):
            stats.columnconfigure(col, weight=1, uniform="reds_stats")
            card = Card(stats, c, padding=(18, 12), radius=14, shadow=False)
            card.grid(row=0, column=col, sticky="nsew",
                      padx=(0 if col == 0 else 7, 0 if col == 2 else 7))
            tk.Label(card.body, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x")
            val = tk.Label(card.body, text="—", bg=c["SURFACE"], fg=c["FG"],
                           font=("Segoe UI Semibold", 20), anchor="w")
            val.pack(fill="x")
            self.reds_stat_labels[key] = val

        top = tk.Frame(frame, bg=c["BG_TOP"])
        top.pack(fill="x", pady=(0, 8))
        self._pill_button(top, "Refresh",
                          lambda: self.start_reds_fetch(force=True),
                          primary=False, height=30).pack(side="right")
        self.reds_updated_label = tk.Label(top, text="", bg=c["BG_TOP"],
                                           fg=c["FG_MUTED"], font=("Segoe UI", 9))
        self.reds_updated_label.pack(side="right", padx=12)

        bar = tk.Frame(frame, bg=c["BG_TOP"])
        bar.pack(fill="x", pady=(0, 10))
        tk.Label(bar, text="Search:", bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))
        self.reds_search_var = tk.StringVar()
        search = tk.Entry(bar, textvariable=self.reds_search_var, width=16,
                          bg=c["SURFACE_ALT"], fg=c["FG"],
                          insertbackground=c["FG"], relief="flat", bd=0,
                          highlightthickness=1,
                          highlightbackground=c["BORDER"],
                          highlightcolor=c["ACCENT"], font=("Segoe UI", 10))
        search.pack(side="left", ipady=5, padx=(0, 14))
        self.reds_search_var.trace_add("write", self._on_reds_search)

        tk.Label(bar, text="Sort:", bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))
        self._reds_sort_btns = {}
        for key, label in (("value", "Value"), ("count", "Count"),
                           ("name", "Name")):
            b = tk.Label(bar, text=label, padx=12, pady=5, cursor="hand2",
                         font=("Segoe UI Semibold", 9))
            b.pack(side="left", padx=(0, 6))
            b.bind("<Button-1>", lambda e, k=key: self._set_reds_sort(k))
            self._reds_sort_btns[key] = b


        card = Card(frame, c, padding=(10, 8), radius=14, shadow=False)
        card.pack(fill="both", expand=True)
        self.reds_canvas = tk.Canvas(card.body, bg=c["SURFACE"],
                                     highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(card.body, orient="vertical",
                           command=self.reds_canvas.yview)
        self.reds_canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.reds_canvas.pack(side="left", fill="both", expand=True)
        self.reds_list_frame = tk.Frame(self.reds_canvas, bg=c["SURFACE"])
        win = self.reds_canvas.create_window((0, 0), window=self.reds_list_frame,
                                             anchor="nw")
        self.reds_list_frame.bind(
            "<Configure>", lambda e: self.reds_canvas.configure(
                scrollregion=self.reds_canvas.bbox("all")))
        self.reds_canvas.bind(
            "<Configure>", lambda e: self.reds_canvas.itemconfigure(win, width=e.width))
        bind_mousewheel_to_canvas(self.reds_canvas)
        self._style_reds_sort_buttons()

    def _style_reds_sort_buttons(self):
        c = self.colors
        for key, b in self._reds_sort_btns.items():
            on = key == self._reds_sort
            b.configure(bg=c["ACCENT"] if on else c["SURFACE_ALT"],
                        fg=c["BG_TOP"] if on else c["FG"])

    def _set_reds_sort(self, key: str):
        self._reds_sort = key
        self._style_reds_sort_buttons()
        self._render_reds()

    def _on_reds_search(self, *_):
        if self._reds_search_after is not None:
            try:
                self.root.after_cancel(self._reds_search_after)
            except tk.TclError:
                pass
        self._reds_search_after = self.root.after(200, self._render_reds)

    def _refresh_reds(self):
        self._reds = core.reds_collection()
        self._render_reds()
        if not core.have_credentials("dahong"):
            return
        ts = core.load_cache().get("dahong_updated_at", "")
        stale = True
        if ts:
            try:
                stale = (datetime.now() - datetime.fromisoformat(ts)
                         ).total_seconds() > self.REDS_STALE_SECONDS
            except ValueError:
                stale = True
        if stale:
            self.start_reds_fetch()

    def start_reds_fetch(self, force: bool = False):
        if self._reds_busy:
            return
        if not core.have_credentials("dahong"):
            if force:
                messagebox.showinfo("Not logged in",
                                    self._login_options_text() + " first.",
                                    parent=self.root)
            return
        self._reds_busy = True
        self._reds_error = ""
        self._render_reds()
        core.set_debug(self.debug_var.get())

        def worker():
            try:
                core.pull_reds(on_debug=lambda m: self.msg_queue.put(("debug", m)))
                self.msg_queue.put(("reds_result", None))
            except Exception as e:
                self.msg_queue.put(("reds_result", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_reds_result(self, err):
        self._reds_busy = False
        self._reds_error = err or ""
        if not err:
            self._reds = core.reds_collection()
        if self.active_section == "reds":
            self._render_reds()

    def _reds_icon_arrived(self, item_id: str):
        lbl = self._reds_icon_labels.get(item_id)
        photo = self._item_icon_cache.get(item_id)
        if lbl is None or not photo:
            return
        try:
            lbl.configure(image=photo, text="")
            lbl.image = photo
        except tk.TclError:
            pass

    def _render_reds(self):
        self._reds_search_after = None
        if not hasattr(self, "reds_list_frame"):
            return
        c = self.colors
        data = self._reds
        self.reds_stat_labels["total"].configure(
            text=f"{data['total_count']:,}" if data["items"] else "—")
        self.reds_stat_labels["types"].configure(
            text=f"{data['type_count']:,}" if data["items"] else "—")
        self.reds_stat_labels["value"].configure(
            text=self._compact_money(data["total_value"]) if data["items"] else "—")

        ts = core.load_cache().get("dahong_updated_at", "")
        rel = core.format_relative_time(ts)
        if self._reds_busy:
            self.reds_updated_label.configure(text="Updating...")
        elif self._reds_error:
            self.reds_updated_label.configure(text="Couldn't update")
        else:
            self.reds_updated_label.configure(text=f"Updated {rel}" if rel else "")

        for w in self.reds_list_frame.winfo_children():
            w.destroy()
        self._reds_icon_labels = {}
        self.reds_canvas.yview_moveto(0)

        items = list(data["items"])
        q = self.reds_search_var.get().strip().lower()
        if q:
            items = [i for i in items if q in i["name"].lower()]
        if self._reds_sort == "count":
            items.sort(key=lambda i: (i["count"], i["total_value"]), reverse=True)
        elif self._reds_sort == "name":
            items.sort(key=lambda i: i["name"].lower())
        # "value" is already the order reds_collection() returns.

        if not items:
            if not core.have_credentials("dahong"):
                msg = "Not logged in yet. " + self._login_options_text() + "."
            elif self._reds_busy:
                msg = "Loading your reds..."
            elif self._reds_error and not data["items"]:
                msg = (f"Couldn't load your reds: {self._reds_error}\n"
                       "Press Refresh to try again.")
            elif q:
                msg = "No reds match that search."
            else:
                msg = "No reds collected yet."
            tk.Label(self.reds_list_frame, text=msg, bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 10), anchor="w",
                     justify="left", wraplength=700).pack(fill="x", padx=10, pady=10)
            return

        for i, it in enumerate(items):
            row = tk.Frame(self.reds_list_frame, bg=c["SURFACE"])
            row.pack(fill="x", padx=6)
            if i > 0:
                tk.Frame(self.reds_list_frame, bg=c["BORDER_SOFT"],
                         height=1).pack(fill="x", padx=6, before=row)

            box = tk.Frame(row, bg=c["SURFACE"], width=48, height=48)
            box.pack(side="left", padx=(0, 12), pady=6)
            box.pack_propagate(False)
            icon = tk.Label(box, bg=c["SURFACE"], fg=c["FG_MUTED"], text="")
            icon.pack(expand=True)
            self._reds_icon_labels[it["item_id"]] = icon
            photo = self._item_icon_cache.get(it["item_id"])
            if photo:
                icon.configure(image=photo)
                icon.image = photo
            else:
                self._queue_item_icon(it["item_id"], it["image_url"])

            tk.Label(row, text=core.fmt_money(it["total_value"]), bg=c["SURFACE"],
                     fg=c["POSITIVE"], font=("Segoe UI Semibold", 11),
                     anchor="e").pack(side="right", padx=(8, 4))

            col = tk.Frame(row, bg=c["SURFACE"])
            col.pack(side="left", fill="both", expand=True)
            name_l = tk.Label(col, text=it["name"], bg=c["SURFACE"], fg=c["FG"],
                              font=("Segoe UI", 10), anchor="w", justify="left")
            name_l.pack(fill="x", pady=(8, 0))
            col.bind("<Configure>", lambda e, w=name_l: w.configure(
                wraplength=max(120, e.width - 4)))
            sub = f"×{it['count']}  ·  {core.fmt_money(it['unit_value'])} each"
            tk.Label(col, text=sub, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8), anchor="w").pack(fill="x", pady=(0, 6))

    # ------------------------------------------------------------------
    # Fishing page
    # ------------------------------------------------------------------
    FISHING_STALE_SECONDS = 600

    def _build_fishing_section(self):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames["fishing"] = frame

        self._section_heading(
            frame, "Fishing",
            "Your fishing collection: every fish you have caught and your "
            "best catches.")

        stats = tk.Frame(frame, bg=c["BG_TOP"])
        stats.pack(fill="x", pady=(0, 6))
        self.fish_stat_labels = {}
        keys = [("level", "FISHING LEVEL"), ("catches", "FISH CAUGHT"),
                ("species", "DIFFERENT FISH"), ("rate", "CATCH RATE"),
                ("streak", "BEST STREAK"), ("days", "DAYS FISHED")]
        for i, (key, label) in enumerate(keys):
            r, col = divmod(i, 3)
            stats.columnconfigure(col, weight=1, uniform="fish_stats")
            card = Card(stats, c, padding=(16, 8), radius=14, shadow=False)
            card.grid(row=r, column=col, sticky="nsew",
                      padx=(0 if col == 0 else 6, 0 if col == 2 else 6),
                      pady=(0, 10))
            tk.Label(card.body, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
            val = tk.Label(card.body, text="—", bg=c["SURFACE"], fg=c["FG"],
                           font=("Segoe UI Semibold", 16), anchor="w")
            val.pack(fill="x")
            self.fish_stat_labels[key] = val

        self.fish_highlights = tk.Label(frame, text="", bg=c["BG_TOP"],
                                        fg=c["FG_MUTED"], font=("Segoe UI", 9),
                                        anchor="w", justify="left")
        self.fish_highlights.pack(fill="x", pady=(0, 6))
        self.fish_highlights.bind(
            "<Configure>", lambda e: e.widget.configure(wraplength=e.width))
        top = tk.Frame(frame, bg=c["BG_TOP"])
        top.pack(fill="x", pady=(0, 8))
        self._pill_button(top, "Refresh",
                          lambda: self.start_fishing_fetch(force=True),
                          primary=False, height=30).pack(side="right")
        self.fish_updated_label = tk.Label(top, text="", bg=c["BG_TOP"],
                                           fg=c["FG_MUTED"], font=("Segoe UI", 9))
        self.fish_updated_label.pack(side="right", padx=12)
        tk.Label(top, text="Double-click a fish for details", bg=c["BG_TOP"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 9)).pack(side="left")

        bar = tk.Frame(frame, bg=c["BG_TOP"])
        bar.pack(fill="x", pady=(0, 10))
        tk.Label(bar, text="Search:", bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))
        self.fish_search_var = tk.StringVar()
        search = tk.Entry(bar, textvariable=self.fish_search_var, width=9,
                          bg=c["SURFACE_ALT"], fg=c["FG"],
                          insertbackground=c["FG"], relief="flat", bd=0,
                          highlightthickness=1,
                          highlightbackground=c["BORDER"],
                          highlightcolor=c["ACCENT"], font=("Segoe UI", 10))
        search.pack(side="left", ipady=5, padx=(0, 12))
        self.fish_search_var.trace_add("write", self._on_fish_search)

        tk.Label(bar, text="Sort:", bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))
        self._fish_sort_btns = {}
        for key, label in (("count", "Caught"), ("grade", "Grade"),
                           ("length", "Length"), ("name", "Name")):
            b = tk.Label(bar, text=label, padx=7, pady=5, cursor="hand2",
                         font=("Segoe UI Semibold", 9))
            b.pack(side="left", padx=(0, 4))
            b.bind("<Button-1>", lambda e, k=key: self._set_fish_sort(k))
            self._fish_sort_btns[key] = b

        card = Card(frame, c, padding=(10, 8), radius=14, shadow=False)
        card.pack(fill="both", expand=True)
        self.fish_canvas = tk.Canvas(card.body, bg=c["SURFACE"],
                                     highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(card.body, orient="vertical",
                           command=self.fish_canvas.yview)
        self.fish_canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.fish_canvas.pack(side="left", fill="both", expand=True)
        self.fish_list_frame = tk.Frame(self.fish_canvas, bg=c["SURFACE"])
        win = self.fish_canvas.create_window((0, 0), window=self.fish_list_frame,
                                             anchor="nw")
        self.fish_list_frame.bind(
            "<Configure>", lambda e: self.fish_canvas.configure(
                scrollregion=self.fish_canvas.bbox("all")))
        self.fish_canvas.bind(
            "<Configure>", lambda e: self.fish_canvas.itemconfigure(win, width=e.width))
        bind_mousewheel_to_canvas(self.fish_canvas)
        self._style_fish_sort_buttons()

    def _style_fish_sort_buttons(self):
        c = self.colors
        for key, b in self._fish_sort_btns.items():
            on = key == self._fish_sort
            b.configure(bg=c["ACCENT"] if on else c["SURFACE_ALT"],
                        fg=c["BG_TOP"] if on else c["FG"])

    def _set_fish_sort(self, key: str):
        self._fish_sort = key
        self._style_fish_sort_buttons()
        self._render_fishing()

    def _on_fish_search(self, *_):
        if self._fish_search_after is not None:
            try:
                self.root.after_cancel(self._fish_search_after)
            except tk.TclError:
                pass
        self._fish_search_after = self.root.after(200, self._render_fishing)

    def _load_fishing_view(self):
        cache = core.load_cache()
        self._fishing = core.parse_fishing(cache.get("fishing"))

    def _refresh_fishing(self):
        self._load_fishing_view()
        self._render_fishing()
        if not core.have_credentials("fishing"):
            return
        ts = core.load_cache().get("fishing_updated_at", "")
        stale = True
        if ts:
            try:
                stale = (datetime.now() - datetime.fromisoformat(ts)
                         ).total_seconds() > self.FISHING_STALE_SECONDS
            except ValueError:
                stale = True
        # Also fetch when the saved fish list is out of date or incomplete
        # (e.g. after an update), so the new details fill in by themselves.
        if not stale and not core.fish_catalog_is_current():
            stale = True
        if stale:
            self.start_fishing_fetch()

    def start_fishing_fetch(self, force: bool = False):
        if self._fishing_busy:
            return
        if not core.have_credentials("fishing"):
            if force:
                messagebox.showinfo("Not logged in",
                                    self._login_options_text() + " first.",
                                    parent=self.root)
            return
        self._fishing_busy = True
        self._fishing_error = ""
        self._render_fishing()
        core.set_debug(self.debug_var.get())

        def worker():
            try:
                core.pull_fishing(on_debug=lambda m: self.msg_queue.put(("debug", m)))
                self.msg_queue.put(("fishing_result", None))
            except Exception as e:
                self.msg_queue.put(("fishing_result", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_fishing_result(self, err):
        self._fishing_busy = False
        self._fishing_error = err or ""
        if not err:
            self._load_fishing_view()
        if self.active_section == "fishing":
            self._render_fishing()

    # ------------------------------------------------------------------
    # Fish detail window (double-click a fish)
    # ------------------------------------------------------------------
    # Grade -> (name, colour). The names are the game's own fish page order
    # (white, green, blue, purple, gold, red).
    FISH_QUALITY = {1: ("White", "#c9ced6"), 2: ("Green", "#58c27d"),
                    3: ("Blue", "#4f9cf0"), 4: ("Purple", "#a779e0"),
                    5: ("Gold", "#e6b43c"), 6: ("Red", "#e5534b")}

    @staticmethod
    def _fish_date(ts: int, with_time: bool = False) -> str:
        if not ts or ts <= 0:
            return "—"
        try:
            return datetime.fromtimestamp(int(ts)).strftime(
                "%Y.%m.%d %H:%M" if with_time else "%Y.%m.%d")
        except (OverflowError, OSError, ValueError):
            return "—"

    def _bind_fish_row(self, widget, item):
        widget.bind("<Double-Button-1>",
                    lambda e, it=item: self._open_fish_detail(it))
        for child in widget.winfo_children():
            self._bind_fish_row(child, item)

    def _open_fish_detail(self, it):
        old = getattr(self, "_fish_detail_win", None)
        if old is not None:
            try:
                old.destroy()
            except tk.TclError:
                pass
        c = self.colors
        win = tk.Toplevel(self.root)
        self._fish_detail_win = win
        win.title(it["name"])
        win.configure(bg=c["SURFACE"])
        win.resizable(False, False)
        win.transient(self.root)
        win.bind("<Escape>", lambda e: win.destroy())
        win._fish = it
        win._bait_labels = {}

        qname, qcolor = self.FISH_QUALITY.get(it["grade"], (f"Grade {it['grade']}", c["FG_MUTED"]))

        head = tk.Frame(win, bg=c["SURFACE"])
        head.pack(fill="x", padx=24, pady=(18, 4))
        dia = tk.Canvas(head, width=16, height=16, bg=c["SURFACE"],
                        highlightthickness=0)
        dia.create_polygon(8, 1, 15, 8, 8, 15, 1, 8, fill=qcolor, outline="")
        dia.pack(side="left", padx=(0, 8))
        tk.Label(head, text=it["name"], bg=c["SURFACE"], fg=c["FG"],
                 font=("Segoe UI Semibold", 15), anchor="w").pack(side="left")

        tabs = tk.Frame(head, bg=c["SURFACE"])
        tabs.pack(side="right")

        sub = " · ".join(x for x in (it.get("size_category"),
                                     it.get("water_category")) if x)
        if sub:
            tk.Label(win, text=sub, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9), anchor="w").pack(
                fill="x", padx=24, pady=(0, 6))

        body = tk.Frame(win, bg=c["SURFACE"])
        body.pack(fill="both", expand=True, padx=24, pady=(6, 20))

        left = tk.Frame(body, bg=c["SURFACE"], width=230, height=170)
        left.pack(side="left", padx=(0, 22))
        left.pack_propagate(False)
        win._img_label = tk.Label(left, bg=c["SURFACE"], fg=c["FG_MUTED"], text="")
        win._img_label.pack(expand=True)
        right = tk.Frame(body, bg=c["SURFACE"], width=380)
        right.pack(side="left", fill="both", expand=True)

        def stat(parent, caption, value, row, col):
            box = tk.Frame(parent, bg=c["SURFACE_ALT"], padx=14, pady=8)
            box.grid(row=row, column=col, sticky="nsew", padx=(0, 8), pady=(0, 8))
            tk.Label(box, text=caption, bg=c["SURFACE_ALT"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8), anchor="w").pack(fill="x")
            tk.Label(box, text=value, bg=c["SURFACE_ALT"], fg=c["FG"],
                     font=("Segoe UI Semibold", 14), anchor="w").pack(fill="x")

        def heading(parent, text, top=0):
            tk.Label(parent, text=text, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9, "bold"), anchor="w").pack(
                fill="x", pady=(top, 6))

        def show_file(frame):
            heading(frame, "BASIC DATA")
            grid = tk.Frame(frame, bg=c["SURFACE"])
            grid.pack(fill="x")
            grid.columnconfigure(0, weight=1, uniform="fd")
            grid.columnconfigure(1, weight=1, uniform="fd")
            stat(grid, f"Max weight · {self._fish_date(it['max_weight_at'])}",
                 f"{it['max_weight']:.3f} KG", 0, 0)
            stat(grid, f"Min weight · {self._fish_date(it['min_weight_at'])}",
                 f"{it['min_weight']:.3f} KG", 0, 1)
            stat(grid, f"Max length · {self._fish_date(it['max_length_at'])}",
                 f"{it['max_length']:.1f} CM", 1, 0)
            stat(grid, f"Min length · {self._fish_date(it['min_length_at'])}",
                 f"{it['min_length']:.1f} CM", 1, 1)
            if it.get("water_names"):
                heading(frame, "DISTRIBUTION", top=6)
                chips = tk.Frame(frame, bg=c["SURFACE"])
                chips.pack(fill="x")
                for n in it["water_names"]:
                    tk.Label(chips, text=n, bg=c["SURFACE_ALT"], fg=c["FG"],
                             font=("Segoe UI", 9), padx=10, pady=4).pack(
                        side="left", padx=(0, 6), pady=(0, 4))
            win._bait_labels = {}
            if it.get("baits"):
                heading(frame, "RECOMMENDED BAIT", top=6)
                brow = tk.Frame(frame, bg=c["SURFACE"])
                brow.pack(fill="x")
                for b in it["baits"]:
                    chip = tk.Frame(brow, bg=c["SURFACE_ALT"], padx=8, pady=4)
                    chip.pack(side="left", padx=(0, 6), pady=(0, 4))
                    ic = tk.Label(chip, bg=c["SURFACE_ALT"])
                    ic.pack(side="left")
                    tk.Label(chip, text=b["name"], bg=c["SURFACE_ALT"], fg=c["FG"],
                             font=("Segoe UI", 9)).pack(side="left", padx=(6, 2))
                    win._bait_labels[b["id"]] = ic
                    photo = self._item_icon_cache.get(b["id"])
                    if photo:
                        ic.configure(image=photo)
                        ic.image = photo
                    else:
                        self._queue_item_icon(b["id"], b["image_url"])

        def show_record(frame):
            heading(frame, "ACQUISITION RECORDS")
            grid = tk.Frame(frame, bg=c["SURFACE"])
            grid.pack(fill="x")
            grid.columnconfigure(0, weight=1, uniform="fr")
            grid.columnconfigure(1, weight=1, uniform="fr")
            stat(grid, "Highest quality", qname, 0, 0)
            stat(grid, "Total catches", f"{it['count']:,}", 0, 1)
            first = tk.Frame(frame, bg=c["SURFACE_ALT"], padx=14, pady=8)
            first.pack(fill="x", pady=(0, 8), padx=(0, 8))
            tk.Label(first, text="First catch", bg=c["SURFACE_ALT"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 8), anchor="w").pack(fill="x")
            tk.Label(first, text=self._fish_date(it["first_caught"], True),
                     bg=c["SURFACE_ALT"], fg=c["FG"],
                     font=("Segoe UI Semibold", 14), anchor="w").pack(fill="x")

        def show_ecology(frame):
            holder = tk.Frame(frame, bg=c["SURFACE"])
            holder.pack(fill="both", expand=True)
            sb = ttk.Scrollbar(holder, orient="vertical")
            txt = tk.Text(holder, wrap="word", bg=c["SURFACE"], fg=c["FG_MUTED"],
                          relief="flat", bd=0, highlightthickness=0, height=12,
                          width=46, font=("Segoe UI", 9), padx=2, pady=2,
                          cursor="arrow", yscrollcommand=sb.set)
            sb.configure(command=txt.yview)
            txt.tag_configure("title", foreground=c["FG"],
                              font=("Segoe UI Semibold", 11), spacing1=8, spacing3=3)
            txt.tag_configure("title_locked", foreground=c["FG_MUTED"],
                              font=("Segoe UI Semibold", 11), spacing1=8, spacing3=3)
            txt.tag_configure("locked", foreground=c["FG_MUTED"],
                              font=("Segoe UI", 9, "italic"))
            for blk in it["ecology"]:
                locked = blk.get("locked")
                if blk.get("title"):
                    txt.insert("end", blk["title"] + "\n",
                               "title_locked" if locked else "title")
                if blk.get("text"):
                    txt.insert("end", blk["text"] + "\n", "locked" if locked else ())
            txt.configure(state="disabled")
            sb.pack(side="right", fill="y")
            txt.pack(side="left", fill="both", expand=True)

        pages = [("file", "File", show_file)]
        if it.get("ecology"):
            pages.append(("ecology", "Ecology", show_ecology))
        pages.append(("record", "Record", show_record))
        buttons = {}

        def select(key):
            for k, b in buttons.items():
                on = k == key
                b.configure(bg=c["ACCENT"] if on else c["SURFACE_ALT"],
                            fg=c["BG_TOP"] if on else c["FG"])
            for w in right.winfo_children():
                w.destroy()
            dict((k, fn) for k, _, fn in pages)[key](right)

        for key, label, _fn in pages:
            b = tk.Label(tabs, text=label, padx=12, pady=5, cursor="hand2",
                         font=("Segoe UI Semibold", 9))
            b.pack(side="left", padx=(4, 0))
            b.bind("<Button-1>", lambda e, k=key: select(k))
            buttons[key] = b
        win._select = select
        select("file")

        # Large picture: reuse the copy the list already downloaded, else
        # fetch it in the background (never on the UI thread).
        uid, url = it["unique_id"], it["image_url"]
        disk = self._item_icon_disk_path(uid)
        data = None
        try:
            if disk.exists():
                data = disk.read_bytes()
        except OSError:
            data = None
        if data:
            self._set_fish_detail_image(win, data)
        elif url:
            def worker():
                self.msg_queue.put(("fish_detail_icon",
                                    (uid, self._load_item_icon_bytes(uid, url))))
            threading.Thread(target=worker, daemon=True).start()

        # Fixed size so the window doesn't jump around between tabs.
        w, h = 700, 450
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 3)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.focus_set()

    def _set_fish_detail_image(self, win, data):
        if not data or not HAVE_PIL:
            return
        try:
            img = Image.open(io.BytesIO(data)).convert("RGBA")
            img.thumbnail((220, 160), Image.LANCZOS)
            photo = ImageTk.PhotoImage(img)
            win._img_label.configure(image=photo)
            win._photo = photo
        except Exception:
            pass

    def _fish_bait_icon_arrived(self, item_id: str):
        win = getattr(self, "_fish_detail_win", None)
        try:
            if win is None or not win.winfo_exists():
                return
            lbl = getattr(win, "_bait_labels", {}).get(item_id)
            photo = self._item_icon_cache.get(item_id)
            if lbl is not None and photo:
                lbl.configure(image=photo)
                lbl.image = photo
        except tk.TclError:
            pass

    def _on_fish_detail_icon(self, payload):
        uid, data = payload
        win = getattr(self, "_fish_detail_win", None)
        try:
            if win is None or not win.winfo_exists():
                return
            if win._fish["unique_id"] == uid:
                self._set_fish_detail_image(win, data)
        except tk.TclError:
            pass

    def _fish_icon_arrived(self, item_id: str):
        lbl = self._fish_icon_labels.get(item_id)
        photo = self._item_icon_cache.get(item_id)
        if lbl is None or not photo:
            return
        try:
            lbl.configure(image=photo, text="")
            lbl.image = photo
        except tk.TclError:
            pass

    def _render_fishing(self):
        self._fish_search_after = None
        if not hasattr(self, "fish_list_frame"):
            return
        c = self.colors
        d = self._fishing
        has = d["has_data"]
        sl = self.fish_stat_labels
        sl["level"].configure(text=str(d["level"]) if has else "—")
        sl["catches"].configure(text=f"{d['catches']:,}" if has else "—")
        if has:
            tot = d["species_total"]
            sl["species"].configure(
                text=f"{d['species_caught']} / {tot}" if tot else str(d["species_caught"]))
        else:
            sl["species"].configure(text="—")
        sl["rate"].configure(text=f"{d['catch_rate']:.1f}%" if has else "—")
        sl["streak"].configure(text=str(d["best_streak"]) if has else "—")
        sl["days"].configure(text=str(d["days"]) if has else "—")

        bits = []
        if d["rarest"]:
            bits.append(f"Rarest catch: {d['rarest']['name']}")
        if d["most_caught"]:
            bits.append(f"Most caught: {d['most_caught']['name']} "
                        f"(×{d['most_caught']['count']:,})")
        if has and d["longest_fight_s"]:
            bits.append(f"Longest fight: {d['longest_fight_s']:.1f}s")
        self.fish_highlights.configure(text="   ·   ".join(bits))

        ts = core.load_cache().get("fishing_updated_at", "")
        rel = core.format_relative_time(ts)
        if self._fishing_busy:
            self.fish_updated_label.configure(text="Updating...")
        elif self._fishing_error:
            self.fish_updated_label.configure(text="Couldn't update")
        else:
            self.fish_updated_label.configure(text=f"Updated {rel}" if rel else "")

        for w in self.fish_list_frame.winfo_children():
            w.destroy()
        self._fish_icon_labels = {}
        self.fish_canvas.yview_moveto(0)

        items = list(d["fish"])
        q = self.fish_search_var.get().strip().lower()
        if q:
            items = [i for i in items if q in i["name"].lower()]
        key = self._fish_sort
        if key == "grade":
            items.sort(key=lambda i: (i["grade"], i["count"]), reverse=True)
        elif key == "length":
            items.sort(key=lambda i: i["max_length"], reverse=True)
        elif key == "name":
            items.sort(key=lambda i: i["name"].lower())
        # "count" is already the order parse_fishing() returns.

        if not items:
            if not core.have_credentials("fishing"):
                msg = "Not logged in yet. " + self._login_options_text() + "."
            elif self._fishing_busy:
                msg = "Loading your fishing collection..."
            elif self._fishing_error and not has:
                msg = (f"Couldn't load your fishing collection: "
                       f"{self._fishing_error}\nPress Refresh to try again.")
            elif q:
                msg = "No fish match that search."
            else:
                msg = "No fish caught yet."
            tk.Label(self.fish_list_frame, text=msg, bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 10), anchor="w",
                     justify="left", wraplength=700).pack(fill="x", padx=10, pady=10)
            return

        for i, it in enumerate(items):
            row = tk.Frame(self.fish_list_frame, bg=c["SURFACE"])
            row.pack(fill="x", padx=6)
            if i > 0:
                tk.Frame(self.fish_list_frame, bg=c["BORDER_SOFT"],
                         height=1).pack(fill="x", padx=6, before=row)

            box = tk.Frame(row, bg=c["SURFACE"], width=48, height=48)
            box.pack(side="left", padx=(0, 12), pady=6)
            box.pack_propagate(False)
            icon = tk.Label(box, bg=c["SURFACE"], fg=c["FG_MUTED"], text="")
            icon.pack(expand=True)
            self._fish_icon_labels[it["unique_id"]] = icon
            photo = self._item_icon_cache.get(it["unique_id"])
            if photo:
                icon.configure(image=photo)
                icon.image = photo
            else:
                self._queue_item_icon(it["unique_id"], it["image_url"])

            tk.Label(row, text=f"×{it['count']:,}", bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI Semibold", 12), anchor="e"
                     ).pack(side="right", padx=(8, 8))

            col = tk.Frame(row, bg=c["SURFACE"])
            col.pack(side="left", fill="both", expand=True)
            name_l = tk.Label(col, text=it["name"], bg=c["SURFACE"], fg=c["FG"],
                              font=("Segoe UI", 10), anchor="w", justify="left")
            name_l.pack(fill="x", pady=(8, 0))
            col.bind("<Configure>", lambda e, w=name_l: w.configure(
                wraplength=max(120, e.width - 4)))
            grade_col = (c["ACCENT"] if it["grade"] >= 5 else
                         c["POSITIVE"] if it["grade"] == 4 else c["FG_MUTED"])
            sub = tk.Frame(col, bg=c["SURFACE"])
            sub.pack(fill="x", pady=(0, 6))
            tk.Label(sub, text=f"Grade {it['grade']}", bg=c["SURFACE"],
                     fg=grade_col, font=("Segoe UI", 8)).pack(side="left")
            tk.Label(sub, text=(f"   ·   longest {it['max_length']:.1f} cm   ·   "
                                f"heaviest {it['max_weight']:.2f} kg"),
                     bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8)).pack(side="left")
            self._bind_fish_row(row, it)

    def _rerender_section(self, key):
        if key == "overview":
            self._refresh_overview()
        elif key == "profile":
            self._render_profile()
        elif key == "maps":
            self._refresh_maps()
        elif key == "operators":
            self._refresh_operators()
        elif key == "matches":
            self._refresh_matches()
        elif key == "reds":
            self._refresh_reds()
        elif key == "doors":
            self._refresh_doors()
        elif key == "fishing":
            self._refresh_fishing()
        elif key == "community":
            self._refresh_community_status_ui()
            self._render_community_leaderboard()
            self.start_community_leaderboard_fetch()
        elif key == "leaderboard":
            if not getattr(self, "_lb_loaded", True):
                self._lb_load(1)
        elif key == "settings":
            self._refresh_data_stats()
            self._update_auto_status_label()
        self._update_rail()
        self._update_sidebar_profile()

    def _on_search_changed(self):
        if self.active_section == "matches":
            self.matches_page = 0
            self._refresh_matches()

    def _on_maps_sort(self, col, reverse):
        self.maps_sort_key = col
        self.maps_sort_reverse = reverse
        self._refresh_maps()

    def _on_matches_sort(self, col, reverse):
        self.matches_sort_key = col
        self.matches_sort_reverse = reverse
        self.matches_page = 0
        self._refresh_matches()

    def _matches_page(self, delta):
        if delta < 0 and not getattr(self.prev_btn, "_enabled", False):
            return
        if delta > 0 and not getattr(self.next_btn, "_enabled", False):
            return
        self.matches_page += delta
        self._refresh_matches()

    def _on_page_size_changed(self):
        val = self.page_size_var.get()
        if val == "All":
            self.matches_page_size = 10 ** 9
        else:
            try:
                self.matches_page_size = int(val)
            except ValueError:
                self.matches_page_size = 100
        self.matches_page = 0
        self._refresh_matches()

    def _render_sparkline(self, daily_rows):
        """Last-30-days net income as a zero-baseline bar chart.

        Replaces the old line+dot sparkline, which read as noisy for data
        that's fundamentally daily buckets (a line implies continuous
        interpolation between days that isn't really there). Bars from a
        zero baseline, colored win/loss, with today called out, map more
        directly onto "how'd each day go".
        """
        cvs = getattr(self, "spark_canvas", None)
        if cvs is None:
            return
        try:
            cvs.delete("all")
        except tk.TclError:
            return

        c = self.colors
        w = cvs.winfo_width()
        h = cvs.winfo_height()
        if w <= 4 or h <= 4:
            return

        if not daily_rows:
            cvs.create_text(w / 2, h / 2, text="No data yet",
                            fill=c["FG_MUTED"], font=("Segoe UI", 9))
            return

        series = list(reversed(daily_rows[:30]))
        values = [r["net_income"] for r in series]
        n = len(values)
        if not n:
            return

        pad_l, pad_r, pad_top, pad_bottom = 4, 4, 16, 16
        vmin = min(values + [0])
        vmax = max(values + [0])
        span = (vmax - vmin) or 1.0

        plot_top = pad_top
        plot_bottom = h - pad_bottom
        plot_h = plot_bottom - plot_top

        def y_for(v):
            return plot_bottom - ((v - vmin) / span) * plot_h

        zero_y = y_for(0)

        # Faint reference lines: chart top, zero baseline, chart bottom.
        for gy in (plot_top, zero_y, plot_bottom):
            cvs.create_line(pad_l, gy, w - pad_r, gy, fill=c["BORDER_SOFT"])

        plot_w = w - pad_l - pad_r
        slot_w = plot_w / n
        bar_w = max(2.0, min(slot_w * 0.6, 16))

        for i, v in enumerate(values):
            cx = pad_l + slot_w * (i + 0.5)
            y = y_for(v)
            top, bottom = min(y, zero_y), max(y, zero_y)
            is_today = (i == n - 1)

            if v >= 0:
                color = c["ACCENT"] if is_today else c["POSITIVE"]
            else:
                color = c["NEGATIVE"]

            if bottom - top < 1.5:
                # A ~zero day would otherwise vanish; draw a visible tick.
                cvs.create_line(cx - bar_w / 2, zero_y, cx + bar_w / 2, zero_y,
                                fill=color, width=2)
            else:
                round_rect(cvs, cx - bar_w / 2, top, cx + bar_w / 2, bottom,
                          min(3, bar_w / 2), fill=color, outline="")

        # Marker + label under today's bar. Today is always the last/
        # rightmost bar, which sits right at the canvas edge — a
        # center-anchored label there would get clipped, so the label
        # is right-anchored to the edge instead (the tick mark still
        # points at the actual bar). The tick sits just above the plot
        # area, below the Best/Worst text row, so the two don't collide.
        today_cx = pad_l + slot_w * (n - 0.5)
        cvs.create_line(today_cx, plot_top - 4, today_cx, plot_top - 1,
                        fill=c["ACCENT"], width=2, capstyle="round")
        cvs.create_text(w - pad_r, h - 2, text="Today",
                        fill=c["ACCENT"], font=("Segoe UI", 7, "bold"),
                        anchor="se")

        cvs.create_text(pad_l, 1, text=f"Best {core.fmt_money(vmax)}",
                        fill=c["FG_MUTED"], font=("Segoe UI", 7), anchor="nw")
        cvs.create_text(w - pad_r, 1, text=f"Worst {core.fmt_money(vmin)}",
                        fill=c["FG_MUTED"], font=("Segoe UI", 7), anchor="ne")

    def _refresh_overview(self):
        ov = core.overview(self.rows)

        def fmt_number(v):
            sign = "-" if v < 0 else ""
            return f"{sign}{abs(v):,.0f}"

        self.stat_labels["today"].configure(text=fmt_number(ov["today"]))
        self.stat_labels["week"].configure(text=fmt_number(ov["week"]))
        self.stat_labels["month"].configure(text=fmt_number(ov["month"]))
        self.stat_labels["all_time"].configure(text=fmt_number(ov["all_time"]))

        for key in ("today", "week", "month", "all_time"):
            v = ov[key]
            self.stat_labels[key].configure(
                fg=self.colors["POSITIVE"] if v >= 0 else self.colors["NEGATIVE"])

        n = ov["all_time_matches"]
        if hasattr(self, "all_time_note"):
            self.all_time_note.configure(
                text=f"({n} match{'es' if n != 1 else ''} — API history limit)")

        self.record_label.configure(
            text=f"{ov['matches']} matches — {ov['wins']}W-{ov['losses']}L "
                 f"({ov['win_rate']:.1f}% win rate)")

        summaries = {
            "daily":   core.summarize(self.rows, "date"),
            "weekly":  core.summarize(self.rows, "week"),
            "monthly": core.summarize(self.rows, "month"),
        }
        self.summaries = summaries

        self._render_sparkline(summaries["daily"])

        today_str = datetime.now().strftime("%Y-%m-%d")

        def fmt_net_compact(v):
            # Bare number, no " credits" suffix - this table is only
            # ~190px wide for two columns combined, and the unit is
            # already implied by every other number on this page.
            sign = "-" if v < 0 else ""
            return f"{sign}{abs(v):,.0f}"

        # Daily's cap (30) matters - that one really can have more rows
        # than fit. Weekly/monthly caps are really just a safety ceiling:
        # the API's own retention window (a rolling quarter of weeks, an
        # even smaller handful of months) means real data essentially
        # never reaches these, which is exactly why they no longer carry
        # a scrollbar - see the height= line below instead.
        limits = {"daily": 30, "weekly": 12, "monthly": 6}
        for key, (tree, kind) in self.summary_trees.items():
            tree.delete(*tree.get_children())
            period_rows = summaries[key][:limits[key]]
            for i, row in enumerate(period_rows):
                label = core.period_label(row["period"], kind)
                net = row["net_income"]
                stripe = "even" if i % 2 == 0 else "odd"
                tags = [stripe, "pos" if net >= 0 else "neg"]
                if kind == "date" and row["period"] == today_str:
                    tags.append("today")
                tree.insert("", "end", values=(label, fmt_net_compact(net)),
                           tags=tuple(tags))
            if key != "daily":
                # Exactly as tall as the real data, so there's nothing to
                # scroll - at least 1 row tall even when empty, so the
                # column doesn't collapse to nothing next to Daily's chart.
                tree.configure(height=max(1, len(period_rows)))
            tree.tag_configure("even", background=self.colors["SURFACE"])
            tree.tag_configure("odd", background=self.colors["SURFACE_ALT"])
            tree.tag_configure("pos", foreground=self.colors["POSITIVE"])
            tree.tag_configure("neg", foreground=self.colors["NEGATIVE"])
            tree.tag_configure("today",
                               background=self.colors["ACCENT_SOFT"],
                               foreground=self.colors["ACCENT_HI"])

        self._high_value_items = core.recent_high_value_items()
        self._render_high_value_items()
        self._weekly_highlights = core.weekly_highlights()
        self._render_weekly_highlights()
        self._refresh_session_card()

    def _refresh_maps(self):
        tree = self.maps_tree
        tree.delete(*tree.get_children())
        groups = {}
        for r in self.rows:
            g = groups.setdefault(r["map_name"], {"matches": 0, "wins": 0,
                                                   "losses": 0, "net_income": 0})
            g["matches"] += 1
            g["net_income"] += r["net_income"]
            if r["result"] == "win":
                g["wins"] += 1
            elif r["result"] == "loss":
                g["losses"] += 1

        def sort_val(item):
            name, g = item
            key = self.maps_sort_key
            if key == "map":
                return name.lower()
            if key == "matches":
                return g["matches"]
            if key == "wl":
                return g["wins"] - g["losses"]
            return g["net_income"]

        sorted_rows = sorted(groups.items(), key=sort_val,
                             reverse=self.maps_sort_reverse)

        highlight = self._highlight_map
        self._highlight_map = None
        seen_iid = None

        for i, (name, g) in enumerate(sorted_rows):
            net = g["net_income"]
            stripe = "even" if i % 2 == 0 else "odd"
            tags = [stripe, "pos" if net >= 0 else "neg"]
            is_target = bool(highlight and name == highlight)
            if is_target:
                tags.append("highlight")
            iid = tree.insert("", "end", values=(
                name, g["matches"], f"{g['wins']}-{g['losses']}",
                core.fmt_money(net)), tags=tuple(tags))
            if is_target:
                seen_iid = iid

        tree.tag_configure("even", background=self.colors["SURFACE"])
        tree.tag_configure("odd", background=self.colors["SURFACE_ALT"])
        tree.tag_configure("pos", foreground=self.colors["POSITIVE"])
        tree.tag_configure("neg", foreground=self.colors["NEGATIVE"])
        tree.tag_configure("highlight",
                           background=self.colors["ACCENT_SOFT"],
                           foreground=self.colors["ACCENT_HI"])
        if seen_iid is not None:
            tree.see(seen_iid)

    def _refresh_matches(self):
        tree = self.matches_tree
        tree.delete(*tree.get_children())

        self._prewarm_avatars()

        needle = self.search_var.get().strip().lower()

        filtered = []
        for r in self.rows:
            if needle:
                hay = " ".join([
                    r["datetime"].strftime("%Y-%m-%d %H:%M"),
                    r["result"], str(r["kill_count"]),
                    r["map_name"], r["operator_name"],
                ]).lower()
                if needle not in hay:
                    continue
            filtered.append(r)

        key = self.matches_sort_key
        rev = self.matches_sort_reverse

        def sort_val(r):
            if key == "date":
                return r["datetime"]
            if key == "result":
                return r["result"]
            if key == "kills":
                return r["kill_count"]
            if key == "map":
                return r["map_name"].lower()
            if key == "operator":
                return r["operator_name"].lower()
            if key == "rank":
                return core.extract_rank_from_row(r["_raw"])
            return r["net_income"]

        filtered.sort(key=sort_val, reverse=rev)

        total = len(filtered)
        page_size = self.matches_page_size
        pages = max(1, (total + page_size - 1) // page_size) if page_size else 1
        if self.matches_page >= pages:
            self.matches_page = pages - 1
        if self.matches_page < 0:
            self.matches_page = 0
        start = self.matches_page * page_size
        page_rows = filtered[start:start + page_size]

        for i, r in enumerate(page_rows):
            rank = core.extract_rank_from_row(r["_raw"])
            net = r["net_income"]
            avatar = self._avatar_cache.get(r["operator_id"])

            if (r.get("operator_kills") is not None
                    and r.get("bot_kills") is not None):
                kills_display = f"{r['operator_kills']} / {r['bot_kills']}"
            else:
                kills_display = str(r["kill_count"])

            stripe = "even" if i % 2 == 0 else "odd"
            values = (
                r["datetime"].strftime("%Y-%m-%d %H:%M"),
                r["result"], kills_display,
                r["map_name"], r["operator_name"], rank,
                core.fmt_money(net),
            )
            tags = (stripe, "pos" if net >= 0 else "neg")
            try:
                tree.insert("", "end", iid=str(r["room_id"]),
                            image=avatar if avatar else "",
                            values=values, tags=tags)
            except tk.TclError:
                tree.insert("", "end",
                            image=avatar if avatar else "",
                            values=values, tags=tags)

        tree.tag_configure("even", background=self.colors["SURFACE"])
        tree.tag_configure("odd", background=self.colors["SURFACE_ALT"])
        tree.tag_configure("pos", foreground=self.colors["POSITIVE"])
        tree.tag_configure("neg", foreground=self.colors["NEGATIVE"])

        self.page_label.configure(
            text=f"Page {self.matches_page + 1} of {pages}")
        count_text = f"{total} match{'es' if total != 1 else ''}"
        if needle:
            count_text += f" (filtered from {len(self.rows)})"
        self.match_count_label.configure(text=count_text)

        def enable(btn, on):
            btn.configure(
                bg=self.colors["SURFACE_ALT"] if on else self.colors["SURFACE"],
                fg=self.colors["FG"] if on else self.colors["FG_MUTED"],
                cursor="hand2" if on else "arrow")
            btn._enabled = on

        enable(self.prev_btn, self.matches_page > 0)
        enable(self.next_btn, self.matches_page < pages - 1)

    def _render_profile(self):
        for child in self.profile_inner.winfo_children():
            child.destroy()

        c = self.colors
        sections = core.format_profile(self.profile_data)
        if not sections:
            tk.Label(self.profile_inner,
                     text="No profile data yet. Click \"Refresh Profile\".",
                     bg=c["BG_TOP"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 10), pady=24).pack(anchor="w")
            return

        # 3 per row, not 2: with the canvas-width-tracking fix above,
        # this now actually has room to use - 2 was leaving a second
        # large empty gap next to the cards on anything wider than a
        # fairly narrow window, which is exactly what the width fix
        # alone doesn't solve by itself (it makes the row's available
        # width correct; this is what actually spends it).
        PER_ROW = 3
        row_frame = None
        for i, (title, stats) in enumerate(sections):
            if i % PER_ROW == 0:
                row_frame = tk.Frame(self.profile_inner, bg=c["BG_TOP"])
                row_frame.pack(fill="x", pady=8)
            card = Card(row_frame, c, padding=(22, 20), radius=14)
            card.pack(side="left", fill="both", expand=True,
                      padx=(0 if i % PER_ROW == 0 else 14, 0))

            tk.Label(card.body, text=title.upper(), bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                     anchor="w").pack(fill="x", pady=(0, 12))

            for name, value in stats:
                line = tk.Frame(card.body, bg=c["SURFACE"])
                line.pack(fill="x", pady=4)
                tk.Label(line, text=name, bg=c["SURFACE"], fg=c["FG_DIM"],
                         font=("Segoe UI", 10), anchor="w").pack(side="left")
                tk.Label(line, text=str(value), bg=c["SURFACE"], fg=c["FG"],
                         font=("Segoe UI Semibold", 10),
                         anchor="e").pack(side="right")

        self._render_thirdparty_profile_card()

    def _render_thirdparty_profile_card(self):
        """deltaforceapi.com data for the linked user - a separate,
        full-width card below the official-API sections above, not
        blended into them (same boundary this app has kept since this
        third-party source was first added).

        Always rendered, even with no key configured. It used to vanish
        entirely in that case, which meant a blank or overwritten
        DELTAFORCEAPI_KEY made the advanced stats disappear from the
        Profile tab with no indication of why or how to get them back.
        """
        c = self.colors
        card = Card(self.profile_inner, c, padding=(22, 18), radius=14)
        card.pack(fill="x", pady=(8, 0))

        header = tk.Frame(card.body, bg=c["SURFACE"])
        header.pack(fill="x")
        tk.Label(header, text="EXTENDED STATS", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                 anchor="w").pack(side="left")
        tk.Label(header, text="Third-party data",
                 bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 8),
                 anchor="w").pack(side="left", padx=(8, 0))

        def note(text):
            tk.Label(card.body, text=text, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9), anchor="w", justify="left",
                     wraplength=700).pack(fill="x", pady=(10, 0))

        if not thirdparty_mod.player_lookup_configured():
            note("Extended stats aren't available in this version.")
            return

        if not self._thirdparty_warmup_responded:
            note("Loading extended stats...")
            return

        # result None (no match for the name) and "found, but stats/stash
        # both empty" (the service's queue hasn't processed this player
        # yet) both end up with nothing to draw, via
        # _build_thirdparty_stats_body's False return. The app can't
        # reliably tell them apart, and the queue is the common cause.
        has_data = self._build_thirdparty_stats_body(
            card.body, self._thirdparty_profile_data or {})
        if has_data:
            return
        retrying = (self._thirdparty_warmup_inflight
                    or self._thirdparty_retry_after is not None)
        if retrying:
            note("No extended stats yet.")
        else:
            note("Extended stats aren't available right now. Try \"Refresh "
                 "Profile\" in Settings.")

    def _update_sidebar_profile(self):
        c = self.colors
        profile = self.profile_data or {}
        info = profile.get("player_info") or {}
        nickname = info.get("nickname") or "—"
        rank_label, mode = core.extract_rank_from_profile(profile)
        self.sidebar_nick.configure(text=nickname)
        if rank_label == "—":
            self.sidebar_rank.configure(text="No profile", fg=c["FG_MUTED"])
        else:
            self.sidebar_rank.configure(text=f"{rank_label}  ·  {mode}",
                                        fg=c["FG_DIM"])

        logged_in = core.have_credentials("matchlist")
        if hasattr(self, "sidebar_status_dot"):
            dot_color = c["POSITIVE"] if logged_in else c["FG_MUTED"]
            try:
                self.sidebar_status_dot.itemconfig(
                    self._sidebar_dot_id, fill=dot_color)
            except tk.TclError:
                pass

        if hasattr(self, "sidebar_creds"):
            if core.credential_source() == "not logged in":
                self.sidebar_creds.configure(text="Game login: not signed in")
            else:
                self.sidebar_creds.configure(text="Game login: signed in")

        if hasattr(self, "login_btn"):
            self.login_btn.set_variant(primary=not logged_in)

    # ------------------------------------------------------------------
    # Match detail modal
    # ------------------------------------------------------------------
    def _on_match_double_click(self, event):
        tree = self.matches_tree
        iid = tree.identify_row(event.y)
        if not iid:
            return
        for r in self.rows:
            if str(r["room_id"]) == str(iid):
                self.root.after_idle(lambda rr=r: self._open_match_detail(rr))
                return

    def _open_match_detail(self, row):
        c = self.colors
        room_id = str(row["room_id"])

        if room_id in self._detail_windows:
            try:
                self._detail_windows[room_id].lift()
                return
            except tk.TclError:
                pass

        win = tk.Toplevel(self.root)
        win.title("Match Detail")
        win.configure(bg=c["BG_TOP"])
        win.geometry("880x900")
        win.minsize(720, 620)
        self._detail_windows[room_id] = win

        outer = tk.Frame(win, bg=c["BG_TOP"])
        outer.pack(fill="both", expand=True)

        canvas = tk.Canvas(outer, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=c["BG_TOP"])

        _scroll_sched = [False]
        def _schedule_scrollregion(_e=None):
            if _scroll_sched[0]:
                return
            _scroll_sched[0] = True
            def _do():
                _scroll_sched[0] = False
                try:
                    canvas.configure(scrollregion=canvas.bbox("all"))
                except tk.TclError:
                    pass
            canvas.after_idle(_do)

        inner.bind("<Configure>", _schedule_scrollregion)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        # Pack the scrollbar before the canvas: with only the canvas
        # using expand=True, packing it first claims the *entire*
        # remaining cavity immediately, leaving the scrollbar a 0-width
        # sliver (present, but invisible and useless). Scrollbar-first
        # gives it its real width, and the canvas still expands to fill
        # whatever's left.
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        tk.Label(inner, text="Loading match details…",
                 bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 11), pady=60, padx=40).pack(fill="x")

        bind_mousewheel_to_canvas(canvas)

        def close():
            self._close_detail(room_id)
        win.bind("<Escape>", lambda e: close())
        win.protocol("WM_DELETE_WINDOW", close)

        try:
            win.update_idletasks()
        except tk.TclError:
            return

        win.after(20, lambda: self._populate_detail(win, inner, row, canvas))

    def _close_detail(self, room_id):
        win = self._detail_windows.pop(str(room_id), None)
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _populate_detail(self, win, inner, row, canvas):
        try:
            if not win.winfo_exists():
                return
        except tk.TclError:
            return

        try:
            self._populate_detail_inner(win, inner, row, canvas)
        except Exception as exc:
            import traceback
            tb = traceback.format_exc()
            try:
                for child in inner.winfo_children():
                    child.destroy()
                tk.Label(
                    inner,
                    text=f"Error rendering detail:\n\n{exc}\n\n{tb[:800]}",
                    bg=self.colors["BG_TOP"],
                    fg=self.colors["NEGATIVE"],
                    font=("Consolas", 9),
                    pady=20, padx=20, justify="left",
                    anchor="w", wraplength=760,
                ).pack(fill="x")
            except tk.TclError:
                pass

    def _populate_detail_inner(self, win, inner, row, canvas):
        c = self.colors

        for child in inner.winfo_children():
            child.destroy()

        detail = row.get("_detail")

        header = tk.Frame(inner, bg=c["BG_TOP"])
        header.pack(fill="x", padx=32, pady=(32, 20))

        tk.Label(header, text=row["datetime"].strftime("%A · %B %d, %Y · %H:%M"),
                 bg=c["BG_TOP"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 10), anchor="w").pack(fill="x")
        tk.Label(header, text=row["map_name"],
                 bg=c["BG_TOP"], fg=c["FG"],
                 font=("Segoe UI Semibold", 24), anchor="w").pack(
            fill="x", pady=(8, 0))

        top = tk.Frame(inner, bg=c["BG_TOP"])
        top.pack(fill="x", padx=32, pady=(0, 20))

        def top_card(label, value, fg=None):
            card = Card(top, c, padding=(20, 16), radius=12)
            card.pack(side="left", fill="both", expand=True, padx=(0, 12))
            tk.Label(card.body, text=label, bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                     anchor="w").pack(fill="x")
            tk.Label(card.body, text=value, bg=c["SURFACE"],
                     fg=fg if fg else c["FG"],
                     font=("Segoe UI Semibold", 18),
                     anchor="w").pack(fill="x", pady=(8, 0))

        net = row["net_income"]
        top_card("NET INCOME", core.fmt_money(net),
                 fg=c["POSITIVE"] if net >= 0 else c["NEGATIVE"])
        top_card("CARRIED OUT",
                 core.fmt_money(row.get("carry_out_value", 0)))
        result_fg = (c["POSITIVE"] if row["result"] == "win"
                     else c["NEGATIVE"] if row["result"] == "loss"
                     else c["FG"])
        top_card("RESULT", row["result"].upper(), fg=result_fg)

        if detail is None:
            error_msg = row.get("_detail_error")
            if error_msg:
                err_card = Card(inner, c, padding=(24, 22), radius=12)
                err_card.pack(fill="x", padx=32, pady=(0, 18))
                tk.Label(err_card.body, text="Couldn't load squad details",
                         bg=c["SURFACE"], fg=c["NEGATIVE"],
                         font=("Segoe UI Semibold", 11), anchor="w").pack(fill="x")
                tk.Label(err_card.body, text=error_msg, bg=c["SURFACE"],
                         fg=c["FG_DIM"], font=("Segoe UI", 9), anchor="w",
                         wraplength=760, justify="left").pack(fill="x", pady=(6, 12))

                def _retry(_e, rr=row):
                    rr.pop("_detail_error", None)
                    self._start_detail_fetch(rr["room_id"])
                    self._populate_detail(win, inner, rr, canvas)

                retry_btn = tk.Label(err_card.body, text="Retry", bg=c["ACCENT"],
                                     fg=c["ACCENT_FG"], font=("Segoe UI Semibold", 10),
                                     padx=18, pady=8, cursor="hand2")
                retry_btn.pack(anchor="w")
                retry_btn.bind("<Button-1>", _retry)
                return

            loading_card = Card(inner, c, padding=(24, 22), radius=12)
            loading_card.pack(fill="x", padx=32, pady=(0, 18))
            tk.Label(loading_card.body,
                     text="Fetching squad details…",
                     bg=c["SURFACE"], fg=c["FG_DIM"],
                     font=("Segoe UI", 11), anchor="w").pack(fill="x")
            self._start_detail_fetch(row["room_id"])
            return

        members = detail.get("members") or []
        self_member = next((mm for mm in members if mm.get("is_self")), None)
        match_duration = detail.get("match_duration")

        for mm in members:
            op_id = mm.get("operator_id")
            if op_id:
                self._queue_avatar(op_id)

        facts_card = Card(inner, c, padding=(22, 20), radius=12)
        facts_card.pack(fill="x", padx=32, pady=(0, 18))
        tk.Label(facts_card.body, text="MATCH FACTS", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                 anchor="w").pack(fill="x", pady=(0, 14))

        facts = []
        if match_duration is not None:
            facts.append(("Duration", f"{match_duration} min"))
        facts.append(("Result", row["result"].title()))
        if row.get("is_leave"):
            facts.append(("Left early", "Yes"))
        ts = row["_raw"].get("match_time")
        if ts is not None:
            try:
                local = datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
                facts.append(("Started at", local))
            except (ValueError, TypeError, OSError):
                pass
        facts.append(("Map ID", str(row["map_id"])))
        facts.append(("Room ID", str(row["room_id"])))

        self._render_fact_rows(facts_card.body, facts)

        if self_member:
            you_card = Card(inner, c, padding=(22, 20), radius=12)
            you_card.pack(fill="x", padx=32, pady=(0, 18))

            head = tk.Frame(you_card.body, bg=c["SURFACE"])
            head.pack(fill="x", pady=(0, 14))

            avatar = self._avatar_cache.get(self_member.get("operator_id"))
            if avatar:
                tk.Label(head, image=avatar, bg=c["SURFACE"]).pack(
                    side="left", padx=(0, 14))
            else:
                tk.Label(head, text="◍", bg=c["SURFACE"], fg=c["FG_MUTED"],
                         font=("Segoe UI", 22)).pack(side="left", padx=(0, 10))

            yt = tk.Frame(head, bg=c["SURFACE"])
            yt.pack(side="left", fill="x", expand=True)
            tk.Label(yt, text="YOU", bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 9, "bold"), anchor="w").pack(fill="x")
            tk.Label(yt, text=core.operator_name(self_member.get("operator_id")),
                     bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI Semibold", 14), anchor="w").pack(
                fill="x", pady=(2, 0))

            yfacts = [
                ("Kills (operators / bots)",
                 f"{self_member.get('kill_operator', 0)} / {self_member.get('kill_other', 0)}"),
                ("Total kills", str(self_member.get("kill_count", 0))),
                ("Deaths", str(self_member.get("death", 0))),
                ("Assists", str(self_member.get("assist", 0))),
                ("Revives", str(self_member.get("revive", 0))),
                ("Rescues", str(self_member.get("rescue_count", 0))),
                ("Carried out",
                 core.fmt_money(_safe_int(self_member.get("carry_out_value"))
                                / core.CURRENCY_DIVISOR)),
                ("Survival", f"{self_member.get('survival_duration', '—')} min"),
            ]
            self._render_fact_rows(you_card.body, yfacts)

        if members:
            squad_card = Card(inner, c, padding=(22, 20), radius=12)
            squad_card.pack(fill="x", padx=32, pady=(0, 18))
            tk.Label(squad_card.body, text="SQUAD", bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                     anchor="w").pack(fill="x", pady=(0, 14))

            self._render_squad_table(squad_card.body, members)

        raw_card = Card(inner, c, padding=(22, 20), radius=12)
        raw_card.pack(fill="x", padx=32, pady=(0, 18))
        tk.Label(raw_card.body, text="RAW DETAIL PAYLOAD", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 9, "bold"),
                 anchor="w").pack(fill="x", pady=(0, 12))

        try:
            pretty = json.dumps(detail, indent=2)
        except Exception:
            pretty = str(detail)

        raw_text = tk.Text(raw_card.body, height=10, bd=0,
                            bg=c["SURFACE_ALT"], fg=c["FG_DIM"],
                            insertbackground=c["FG"],
                            selectbackground=c["SELECT_BG"],
                            selectforeground=c["SELECT_FG"],
                            highlightthickness=0, wrap="word",
                            font=("Consolas", 9))
        raw_text.insert("1.0", pretty)
        raw_text.configure(state="disabled")
        raw_text.pack(fill="x")

        close_row = tk.Frame(inner, bg=c["BG_TOP"])
        close_row.pack(fill="x", padx=32, pady=(8, 32))
        close_btn = tk.Label(close_row, text="Close", bg=c["ACCENT"],
                             fg=c["ACCENT_FG"],
                             font=("Segoe UI Semibold", 10),
                             padx=24, pady=10, cursor="hand2")
        close_btn.pack(side="right")
        close_btn.bind("<Button-1>",
                       lambda e: self._close_detail(str(row["room_id"])))

    def _render_squad_table(self, parent, members):
        c = self.colors

        sorted_members = sorted(
            members,
            key=lambda mm: (not mm.get("is_self"),
                            -_safe_int(mm.get("carry_out_value"))),
        )

        table = tk.Frame(parent, bg=c["SURFACE"])
        table.pack(fill="x")

        columns = [
            ("player",   "PLAYER",   "w"),
            ("operator", "OPERATOR", "w"),
            ("ops",      "OPS",      "center"),
            ("bots",     "BOTS",     "center"),
            ("kills",    "KILLS",    "center"),
            ("deaths",   "DEATHS",   "center"),
            ("assists",  "ASSISTS",  "center"),
            ("rev",      "REV",      "center"),
            ("resc",     "RESC",     "center"),
            ("extract",  "EXTRACT",  "e"),
        ]
        min_widths = [120, 100, 46, 46, 52, 58, 62, 44, 48, 130]

        for col_idx, ((key, label, anchor), min_w) in enumerate(zip(columns, min_widths)):
            table.grid_columnconfigure(col_idx, minsize=min_w)
            tk.Label(table, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8, "bold"), anchor=anchor).grid(
                row=0, column=col_idx, sticky="ew", padx=8, pady=(0, 12))

        for row_idx, mm in enumerate(sorted_members, start=1):
            is_self = bool(mm.get("is_self"))
            row_bg = c["SURFACE_ALT"] if is_self else c["SURFACE"]
            table.grid_rowconfigure(row_idx, minsize=40)

            nick = mm.get("nickname", "—")
            if is_self:
                nick = f"{nick}  ★"
            name_fg = c["ACCENT"] if is_self else c["FG"]
            name_font = ("Segoe UI Semibold", 10) if is_self else ("Segoe UI", 10)

            op_k = mm.get("kill_operator", 0)
            bot_k = mm.get("kill_other", 0)
            carry = _safe_int(mm.get("carry_out_value")) / core.CURRENCY_DIVISOR

            cells = [
                (nick, name_fg, name_font, "w"),
                (core.operator_name(mm.get("operator_id")), c["FG_DIM"], ("Segoe UI", 10), "w"),
                (str(op_k), c["POSITIVE"] if op_k else c["FG_MUTED"], ("Segoe UI Semibold", 10), "center"),
                (str(bot_k), c["FG_DIM"], ("Segoe UI", 10), "center"),
                (str(mm.get("kill_count", 0)), c["FG"], ("Segoe UI Semibold", 10), "center"),
                (str(mm.get("death", 0)), c["FG_DIM"], ("Segoe UI", 10), "center"),
                (str(mm.get("assist", 0)), c["FG_DIM"], ("Segoe UI", 10), "center"),
                (str(mm.get("revive", 0)), c["FG_DIM"], ("Segoe UI", 10), "center"),
                (str(mm.get("rescue_count", 0)), c["FG_DIM"], ("Segoe UI", 10), "center"),
                (core.fmt_money(carry), c["FG"], ("Segoe UI", 10), "e"),
            ]

            for col_idx, (text, fg, font, anchor) in enumerate(cells):
                tk.Label(table, text=text, bg=row_bg, fg=fg, font=font,
                         anchor=anchor).grid(
                    row=row_idx, column=col_idx, sticky="nsew", padx=8, pady=6)

    def _render_fact_rows(self, parent, rows):
        c = self.colors
        for label, value in rows:
            line = tk.Frame(parent, bg=c["SURFACE"])
            line.pack(fill="x", pady=4)
            tk.Label(line, text=label, bg=c["SURFACE"], fg=c["FG_DIM"],
                     font=("Segoe UI", 10), anchor="w").pack(side="left")
            tk.Label(line, text=str(value), bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI Semibold", 10),
                     anchor="e", justify="right").pack(side="right")

    def _start_detail_fetch(self, room_id):
        rid = str(room_id)
        if rid in self._detail_fetching:
            return

        self._detail_fetching.add(rid)

        def worker():
            try:
                detail = core.pull_match_detail(
                    rid, on_debug=lambda m: self.msg_queue.put(("debug", m)))
                self.msg_queue.put(("detail_done", (rid, detail, None)))
            except Exception as e:
                self.msg_queue.put(("detail_done", (rid, None, str(e))))

        threading.Thread(target=worker, daemon=True).start()

    def _on_detail_fetched(self, room_id, detail, error):
        rid = str(room_id)
        self._detail_fetching.discard(rid)

        if detail is not None:
            for r in self.rows:
                if str(r["room_id"]) == rid:
                    r["_detail"] = detail
                    r["has_detail"] = True
                    r.pop("_detail_error", None)
                    if detail.get("members"):
                        self_member = next(
                            (mm for mm in detail["members"] if mm.get("is_self")),
                            None)
                        if self_member:
                            r["operator_kills"] = self_member.get("kill_operator")
                            r["bot_kills"] = self_member.get("kill_other")
                    break

            for mm in detail.get("members", []):
                op_id = mm.get("operator_id")
                if op_id:
                    self._queue_avatar(op_id)
        else:
            for r in self.rows:
                if str(r["room_id"]) == rid:
                    r["_detail_error"] = error or "Unknown error."
                    break

        win = self._detail_windows.get(rid)
        if win is not None:
            try:
                if win.winfo_exists():
                    inner = self._find_inner_frame(win)
                    row = next((rr for rr in self.rows
                                if str(rr["room_id"]) == rid), None)
                    if inner and row:
                        canvas = self._find_canvas(win)
                        self._populate_detail(win, inner, row, canvas)
            except tk.TclError:
                pass

        if self.active_section == "matches":
            self._refresh_matches()

    def _find_inner_frame(self, win):
        try:
            outer = win.winfo_children()[0]
            for ch in outer.winfo_children():
                if isinstance(ch, tk.Canvas):
                    for cch in ch.winfo_children():
                        if isinstance(cch, tk.Frame):
                            return cch
        except (IndexError, tk.TclError):
            return None
        return None

    def _find_canvas(self, win):
        try:
            outer = win.winfo_children()[0]
            for ch in outer.winfo_children():
                if isinstance(ch, tk.Canvas):
                    return ch
        except (IndexError, tk.TclError):
            return None
        return None

    # ------------------------------------------------------------------
    # Backfill
    # ------------------------------------------------------------------
    def start_backfill(self):
        if self._backfill_active:
            return
        self._backfill_active = True
        self._backfill_stop = False
        core.set_debug(self.debug_var.get())
        threading.Thread(target=self._backfill_worker, daemon=True).start()

    def cancel_backfill(self):
        if self._backfill_active:
            self._backfill_stop = True
            self.set_status("Cancelling backfill…")

    def _backfill_worker(self):
        try:
            count = core.backfill_details(
                on_progress=lambda m: self.msg_queue.put(("backfill_progress", m)),
                on_debug=lambda m: self.msg_queue.put(("debug", m)),
                should_stop=lambda: self._backfill_stop,
            )
            self.msg_queue.put(("backfill_done", count))
        except Exception as e:
            self.msg_queue.put(("backfill_done", f"error: {e}"))

    # ------------------------------------------------------------------
    # Data loading
    # ------------------------------------------------------------------
    def _load_cached_data(self, initial=False):
        cache = core.load_cache()
        self.profile_data = cache.get("profile")
        self._update_sidebar_profile()
        self._maybe_start_thirdparty_warmup()

        if cache["matches"]:
            self.rows = core.build_rows(cache)
            self._rerender_section(self.active_section)
            if initial:
                self._last_refresh_ts = datetime.now()
                self.set_status(f"Loaded {len(self.rows)} cached match(es).")
        elif initial:
            self.set_status("No cached data yet. Click Log In, then Refresh.")

    def start_fetch(self, refresh_all: bool):
        if self.match_busy:
            return
        self._set_busy(match=True)
        core.set_debug(self.debug_var.get())
        threading.Thread(target=self._fetch_worker,
                         args=(refresh_all,), daemon=True).start()

    def _fetch_worker(self, refresh_all: bool):
        try:
            cache = core.pull_matches(
                refresh_all=refresh_all,
                on_progress=lambda m: self.msg_queue.put(("progress", m)),
                on_debug=lambda m: self.msg_queue.put(("debug", m)),
            )
            self.msg_queue.put(("done", cache))
        except Exception as e:
            self.msg_queue.put(("error", str(e)))

    def start_quick_refresh(self):
        if self.quick_busy:
            return
        self._set_busy(quick=True)
        core.set_debug(self.debug_var.get())
        threading.Thread(target=self._quick_worker, daemon=True).start()

    def _quick_worker(self):
        try:
            cache = core.refresh_today(
                on_progress=lambda m: self.msg_queue.put(("progress", m)),
                on_debug=lambda m: self.msg_queue.put(("debug", m)),
            )
            self.msg_queue.put(("done", cache))
        except Exception as e:
            self.msg_queue.put(("error", str(e)))

    def start_profile_fetch(self, silent=False):
        if self.profile_busy:
            return
        self._set_busy(profile=True)
        core.set_debug(self.debug_var.get())
        threading.Thread(target=self._profile_worker,
                         args=(silent,), daemon=True).start()

    def _profile_worker(self, silent: bool):
        try:
            data = core.pull_profile(
                on_progress=lambda m: self.msg_queue.put(("progress", m)),
                on_debug=lambda m: self.msg_queue.put(("debug", m)),
            )
            self.msg_queue.put(("profile_done", data))
        except Exception as e:
            kind = "error_silent" if silent else "error"
            self.msg_queue.put((kind, str(e)))

    def start_asset_calendar_fetch(self, silent=True):
        """silent=True by default: this card is a nice-to-have on the
        Overview tab, not a core feature, so a failure (not logged in
        yet, endpoint not captured during login, network hiccup) should
        just leave the card empty rather than popping an error dialog.
        The Settings button calls this with silent=False so a manual
        click gets real feedback instead of silently doing nothing."""
        if not core.have_credentials("assetcalendar"):
            if not silent:
                messagebox.showinfo(
                    "Not logged in",
                    self._login_options_text() + " first.", parent=self.root)
            return
        core.set_debug(self.debug_var.get())
        threading.Thread(target=self._asset_calendar_worker,
                         args=(silent,), daemon=True).start()

    def _asset_calendar_worker(self, silent: bool):
        try:
            core.pull_asset_calendar(
                on_debug=lambda m: self.msg_queue.put(("debug", m)),
            )
            self.msg_queue.put(("asset_calendar_done", None))
        except Exception as e:
            if not silent:
                self.msg_queue.put(("error", str(e)))

    def start_weekly_report_fetch(self, silent=True):
        """Same fail-soft shape as start_asset_calendar_fetch() above -
        see that one's docstring for the reasoning."""
        if not core.have_credentials("weeklyreport"):
            if not silent:
                messagebox.showinfo(
                    "Not logged in",
                    self._login_options_text() + " first.", parent=self.root)
            return
        core.set_debug(self.debug_var.get())
        threading.Thread(target=self._weekly_report_worker,
                         args=(silent,), daemon=True).start()

    def _weekly_report_worker(self, silent: bool):
        try:
            core.pull_weekly_report(
                on_debug=lambda m: self.msg_queue.put(("debug", m)),
            )
            self.msg_queue.put(("weekly_report_done", None))
        except Exception as e:
            if not silent:
                self.msg_queue.put(("error", str(e)))

    # ------------------------------------------------------------------
    # Community leaderboard
    # ------------------------------------------------------------------
    def _set_community_busy(self, busy: bool):
        self._community_busy = busy
        state = "disabled" if busy else "normal"
        for attr in ("community_link_btn", "community_sync_btn",
                     "community_unlink_btn"):
            btn = getattr(self, attr, None)
            if btn is not None:
                btn.set_state(state)

    def start_community_join(self):
        if self._community_busy:
            return
        if not comm.SERVER_URL:
            messagebox.showinfo(
                "Not configured",
                "Community features aren't available in this version.", parent=self.root)
            return
        self._set_community_busy(True)
        self.set_status("Joining the community leaderboard…")
        nickname = None
        if self.profile_data:
            nickname = (self.profile_data.get("player_info") or {}).get("nickname")
        threading.Thread(target=self._community_join_worker,
                         args=(nickname,), daemon=True).start()

    def _community_join_worker(self, nickname):
        try:
            account = comm.opt_in(nickname=nickname, want_visible=True)
            self.msg_queue.put(("community_link_done", account))
        except Exception as e:
            self.msg_queue.put(("community_link_error", str(e)))

    def _community_first_sync_worker(self):
        """The upload right after joining. Quiet on failure: the player did join,
        and the regular auto-sync will retry."""
        try:
            comm.sync_stats(self.rows, self.profile_data)
            if self.settings.get("community_match_history_ack"):
                comm.sync_matches(self.rows)
            self.msg_queue.put(("community_sync_done", None))
        except Exception:
            self.msg_queue.put(("community_join_sync_failed", None))

    def start_community_sync(self):
        if self._community_busy:
            return
        self._set_community_busy(True)
        self.set_status("Syncing stats to the community server…")
        threading.Thread(target=self._community_sync_worker, daemon=True).start()

    def _community_sync_worker(self):
        try:
            comm.sync_stats(self.rows, self.profile_data)
            if self.settings.get("community_match_history_ack"):
                comm.sync_matches(self.rows)
            self.msg_queue.put(("community_sync_done", None))
        except comm.LinkExpiredError as e:
            self.msg_queue.put(("community_link_expired", str(e)))
        except Exception as e:
            self.msg_queue.put(("community_sync_error", str(e)))

    def start_community_unlink(self):
        if self._community_busy:
            return
        if not messagebox.askyesno(
                "Leave leaderboard",
                "This removes your stats from the community server and unlinks "
                "this device. Continue?", parent=self.root):
            return
        self._set_community_busy(True)
        threading.Thread(target=self._community_unlink_worker, daemon=True).start()

    def _community_unlink_worker(self):
        try:
            comm.leave(delete_on_server=True)
            self.msg_queue.put(("community_unlink_done", None))
        except Exception as e:
            self.msg_queue.put(("community_unlink_error", str(e)))

    def start_community_leaderboard_fetch(self):
        # Period is read here, on the UI thread, and carried through: the
        # person can flip the dropdown while a request is in flight, and a
        # slow reply for the board they just left must not overwrite the
        # one they're now looking at.
        threading.Thread(target=self._community_leaderboard_worker,
                         args=(self.community_period,), daemon=True).start()

    def _community_leaderboard_worker(self, period="all"):
        players, meta = comm.fetch_leaderboard_full(period=period)
        status = comm.fetch_my_status() if comm.is_linked() else None
        self.msg_queue.put(("community_leaderboard_done",
                            (players, status, meta, period)))

    def _on_community_period_change(self):
        self.community_period = ("daily" if self.community_period_var.get() == "Today"
                                 else "all")
        self._community_leaderboard = []   # don't show one board's rows under the other's title
        self._community_meta = {}
        self._render_community_leaderboard()
        self.start_community_leaderboard_fetch()

    @staticmethod
    def _parse_utc_iso(iso_utc):
        try:
            return datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _format_local_clock(cls, iso_utc, with_date=False):
        """A UTC timestamp as the viewer's own local time, e.g. '8:00 PM'
        (or 'Sep 28, 8:00 PM'); '' if unusable. The reset time means
        nothing to someone unless it's in their own clock."""
        dt = cls._parse_utc_iso(iso_utc)
        if dt is None:
            return ""
        local = dt.astimezone()
        clock = local.strftime("%I:%M %p").lstrip("0")
        return f"{local.strftime('%b')} {local.day}, {clock}" if with_date else clock

    def _daily_status_line(self, players, meta):
        """One sentence on why the signed-in player is or isn't on today's
        board, worked out from their own local data - so an empty board
        after a day of playing explains itself instead of looking broken.
        Empty string when there's nothing useful to add."""
        if not meta or not comm.is_linked():
            return ""        # no successful fetch, or not joined: nothing reliable to say
        me = ((comm.load_account() or {}).get("display_name") or "").strip().lower()
        if me and any((p.get("display_name") or "").strip().lower() == me
                      for p in players):
            return ""        # they're on it
        status = self._community_status
        if status and status.get("opted_in") is False:
            return ("You're not on this board because \"Show my stats on the "
                    "public leaderboard\" is off.")

        today = core.daily_stats_utc(self.rows, reset_hour=comm.daily_reset_hour())
        end = self._parse_utc_iso(meta.get("resets_at"))
        if today["matches"] == 0:
            local_today = sum(1 for r in self.rows
                              if r.get("date") == datetime.now().strftime("%Y-%m-%d"))
            if local_today and end:
                start_s = self._format_local_clock(
                    (end - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), True)
                end_s = self._format_local_clock(meta.get("resets_at"), True)
                many = local_today != 1
                return (f"Today's board covers {start_s} to {end_s} (your time). "
                        f"Your {local_today} match{'es' if many else ''} from earlier "
                        f"today {'were' if many else 'was'} played before {start_s}, so "
                        f"{'they count' if many else 'it counts'} toward yesterday's board.")
            return "You haven't played a match in today's window yet."
        n = today["matches"]
        return (f"You have {n} match{'es' if n != 1 else ''} in today's window but "
                "aren't on the board yet - your stats haven't synced. Click "
                "Sync My Stats Now.")

    @staticmethod
    def _format_time_until(iso_utc):
        """'2026-09-29T00:00:00Z' -> '5h 12m' (or '12m'); '' if unusable."""
        try:
            target = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return ""
        secs = int((target - datetime.now(timezone.utc)).total_seconds())
        if secs <= 0:
            return "moments"
        hours, rem = divmod(secs, 3600)
        return f"{hours}h {rem // 60}m" if hours else f"{max(1, rem // 60)}m"

    # ---- automatic stat updates while opted in ----
    def _maybe_show_match_history_notice(self, status: dict):
        """One-shot, on the first time this session that we learn the
        person is already opted in and hasn't seen this notice yet -
        match history sharing is new, and someone who opted in under the
        OLD, narrower wording shouldn't start sharing more just because
        they updated the app. A fresh opt-in from here on already covers
        this via the updated checkbox label (see _on_community_optin_toggle's
        "community_optin_done" handling), so this is purely for people
        who were already opted in before that wording existed.
        """
        if self._match_history_notice_checked:
            return
        self._match_history_notice_checked = True
        if self.settings.get("community_match_history_ack"):
            return
        if not (status and status.get("opted_in")):
            return
        self._show_match_history_notice_dialog()

    def _show_match_history_notice_dialog(self):
        try:
            c = self.colors
            win = tk.Toplevel(self.root)
            win.title("Leaderboard Update")
            win.configure(bg=c["BG_TOP"])
            win.resizable(False, False)
            win.transient(self.root)
            win.geometry("440x1")

            body = tk.Frame(win, bg=c["BG_TOP"], padx=28, pady=24)
            body.pack(fill="both", expand=True)
            tk.Label(body, text="The leaderboard now includes match history",
                     bg=c["BG_TOP"], fg=c["FG"], font=("Segoe UI Semibold", 14),
                     anchor="w", wraplength=384, justify="left").pack(
                fill="x", pady=(0, 12))
            tk.Label(body,
                     text="You're on the public leaderboard. It now also shows your "
                          "recent matches (last 200) to anyone who clicks your name.\n"
                          "\n"
                          "Keep sharing, or stop?",
                     bg=c["BG_TOP"], fg=c["FG_DIM"], font=("Segoe UI", 10),
                     anchor="w", justify="left", wraplength=384).pack(
                fill="x", pady=(0, 20))

            buttons = tk.Frame(body, bg=c["BG_TOP"])
            buttons.pack(anchor="e")

            def stop_sharing():
                win.destroy()
                self.settings["community_match_history_ack"] = True
                _save_settings({"community_match_history_ack": True})
                threading.Thread(target=self._community_optin_worker,
                                 args=(False,), daemon=True).start()
                if hasattr(self, "community_optin_var"):
                    self.community_optin_var.set(False)

            def keep_sharing():
                win.destroy()
                self.settings["community_match_history_ack"] = True
                _save_settings({"community_match_history_ack": True})

            self._pill_button(buttons, "Stop Sharing", stop_sharing).pack(
                side="left", padx=(0, 8))
            self._pill_button(buttons, "Keep Sharing", keep_sharing,
                              primary=True).pack(side="left")

            win.update_idletasks()
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
            win.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")
            win.grab_set()
        except Exception:
            pass

    def _community_startup_check(self):
        """Learn the opted-in state at launch (a small authenticated
        request) so auto-sync can work without the Community tab having
        been opened first. No-op unless already joined."""
        if comm.is_linked():
            self.start_community_leaderboard_fetch()

    def _maybe_auto_sync(self):
        """Called after match data refreshes. Sends only when ALL hold:
        the setting is on, this device is joined, the server says the
        player is opted in (known from the last status fetch - never
        assumed), no manual sync is running, and at least two minutes
        have passed since the last one (auto-refresh can fire in bursts)."""
        if not self.settings.get("community_auto_sync", True):
            return
        if not comm.is_linked() or self._community_busy:
            return
        if not (self._community_status or {}).get("opted_in"):
            return
        if (datetime.now() - self._last_auto_sync).total_seconds() < 120:
            return
        self._last_auto_sync = datetime.now()
        self._start_auto_sync()

    def _start_auto_sync(self):
        threading.Thread(target=self._auto_sync_worker, daemon=True).start()

    def _auto_sync_worker(self):
        try:
            comm.sync_stats(self.rows, self.profile_data)
            if self.settings.get("community_match_history_ack"):
                comm.sync_matches(self.rows)
            self.msg_queue.put(("community_auto_sync_done", None))
        except comm.LinkExpiredError:
            self.msg_queue.put(("community_auto_sync_expired", None))
        except Exception:
            pass  # background courtesy: never pop an error over someone's game

    def _on_community_autosync_toggle(self):
        value = bool(self.community_autosync_var.get())
        self.settings["community_auto_sync"] = value
        _save_settings({"community_auto_sync": value})

    def _on_autodownload_toggle(self):
        value = bool(self.autodownload_var.get())
        self.settings["auto_download_updates"] = value
        _save_settings({"auto_download_updates": value})

    def _start_update_check(self, manual: bool = False):
        """manual=True (the Settings button) always reports back, even
        when there's nothing new, so a click gets real feedback instead
        of silently doing nothing. The silent startup check only ever
        speaks up when there's actually an update."""
        if manual and hasattr(self, "update_status_label"):
            self.update_status_label.configure(
                text="Checking...", fg=self.colors["FG_MUTED"])
        threading.Thread(target=self._update_check_worker,
                         args=(manual,), daemon=True).start()

    def _maybe_auto_download_update(self, info: dict):
        """Starts a background download once an update's been detected -
        never silently INSTALLS anything (that always needs an explicit
        click on the "ready" dialog or the Settings button), just fetches
        and stages it ahead of time so accepting the install is instant.
        """
        asset_url = (info or {}).get("asset_url") or ""
        latest = (info or {}).get("latest_version", "")
        if not asset_url or not self.settings.get("auto_download_updates", True):
            return
        if not updater_mod.IS_WINDOWS or not getattr(sys, "frozen", False):
            return  # nothing to self-install on this platform/dev run
        if self._update_download_busy:
            return
        if self._staged_update and self._staged_update[0] == latest:
            return  # already downloaded this exact version
        self._update_download_busy = True
        threading.Thread(target=self._update_download_worker,
                         args=(asset_url, latest), daemon=True).start()

    def _update_download_worker(self, asset_url: str, version: str):
        last_reported = [0]

        def progress(downloaded, total):
            # Throttled to roughly once per 2MB - on_progress fires every
            # 256KB chunk, and posting a status-bar update that often
            # would flood the queue for no visible benefit.
            if downloaded - last_reported[0] >= 2_000_000 or downloaded == total:
                last_reported[0] = downloaded
                self.msg_queue.put(("update_download_progress", (downloaded, total)))
        try:
            zip_path = updater_mod.download_update(asset_url, on_progress=progress)
            staged = updater_mod.stage_update(zip_path)
            zip_path.unlink(missing_ok=True)
            self.msg_queue.put(("update_ready", (version, staged)))
        except updater_mod.UpdateError as e:
            self.msg_queue.put(("update_download_failed", str(e)))
        except Exception as e:
            self.msg_queue.put(("update_download_failed", f"{type(e).__name__}: {e}"))

    def _show_update_ready_dialog(self, version: str):
        try:
            c = self.colors
            win = tk.Toplevel(self.root)
            win.title("Update Ready")
            win.configure(bg=c["BG_TOP"])
            win.resizable(False, False)
            win.transient(self.root)
            win.geometry("420x1")

            body = tk.Frame(win, bg=c["BG_TOP"], padx=28, pady=24)
            body.pack(fill="both", expand=True)
            tk.Label(body, text=f"Version {version} is ready to install",
                     bg=c["BG_TOP"], fg=c["FG"], font=("Segoe UI Semibold", 14),
                     anchor="w").pack(fill="x", pady=(0, 12))
            tk.Label(body, text="The app will restart in a few seconds.",
                     bg=c["BG_TOP"], fg=c["FG_DIM"], font=("Segoe UI", 10),
                     anchor="w", justify="left", wraplength=364).pack(
                fill="x", pady=(0, 20))

            buttons = tk.Frame(body, bg=c["BG_TOP"])
            buttons.pack(anchor="e")

            def later():
                win.destroy()  # the staged update stays available - see Settings

            def install_now():
                win.destroy()
                self._install_staged_update()

            self._pill_button(buttons, "Later", later).pack(side="left", padx=(0, 8))
            self._pill_button(buttons, "Restart & Update", install_now,
                              primary=True).pack(side="left")

            win.update_idletasks()
            w, h = win.winfo_reqwidth(), win.winfo_reqheight()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
            win.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")
        except Exception:
            pass

    def _install_staged_update(self):
        if not self._staged_update:
            return
        _version, staged_path = self._staged_update
        try:
            updater_mod.launch_installer_and_exit(staged_path)
        except updater_mod.UpdateError as e:
            messagebox.showerror("Couldn't start the update", str(e), parent=self.root)
            return
        self._arm_exit_watchdog()
        self._on_close()  # normal clean shutdown; the launched script relaunches us

    def _arm_exit_watchdog(self, seconds: float = 4.0):
        """Backstop for the update path only: if the process is still alive
        a few seconds after the normal shutdown has run, end it.

        The installer script waits for this process to be gone before
        starting the new version. _on_close() stops everything this app
        starts itself, but a library's own background thread (a tray icon,
        a Discord connection) could in principle keep the interpreter alive
        after the window is destroyed - and then the update would sit
        waiting on a process that never ends. A daemon timer can't itself
        keep the process alive, and by this point settings are saved and
        every listener stopped, so a hard exit loses nothing.
        """
        timer = threading.Timer(seconds, lambda: os._exit(0))
        timer.daemon = True
        timer.start()

    def _post_update_housekeeping(self):
        """Runs shortly after every start. Tidies leftovers from a previous
        update (the renamed-aside old exe, stale helper scripts and
        staging folders), and - the part that matters - tells the person if
        the LAST update didn't install. Without this a failed update looked
        exactly like the update never having been attempted."""
        try:
            updater_mod.cleanup_leftovers()
        except Exception:
            pass
        try:
            failed = updater_mod.consume_failure_marker()
        except Exception:
            failed = False
        if not failed:
            return
        log = None
        try:
            log = updater_mod.latest_update_log()
        except Exception:
            pass
        where = f"\n\nA log of what happened was saved here:\n{log}" if log else ""
        messagebox.showwarning(
            "Update didn't install",
            "The last update couldn't be installed, so you're still on the "
            "previous version - nothing was lost." + where +
            "\n\nYou can download the latest version manually from the "
            "project's GitHub releases page.",
            parent=self.root)

    def _update_check_worker(self, manual: bool):
        status, detail = comm.check_for_update_status()
        self.msg_queue.put(("update_check_done", (status, detail, manual)))

    def _on_community_optin_toggle(self):
        value = self.community_optin_var.get()
        threading.Thread(target=self._community_optin_worker,
                         args=(value,), daemon=True).start()

    def _community_optin_worker(self, value: bool):
        try:
            comm.set_opt_in(value)
            self.msg_queue.put(("community_optin_done", value))
        except comm.LinkExpiredError as e:
            self.msg_queue.put(("community_link_expired", str(e)))
        except Exception as e:
            self.msg_queue.put(("community_optin_error", str(e)))

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()

                if kind == "progress":
                    self.set_status(payload)
                elif kind == "auto_progress":
                    self.set_status(payload)
                elif kind == "debug":
                    self._append_debug(payload)
                elif kind == "show_window":
                    # A second launch asked this copy to come to the front.
                    self._restore_from_tray()
                elif kind == "avatar_bytes":
                    op_id, data = payload
                    self._avatar_pending.discard(op_id)
                    self._install_avatar_bytes(op_id, data)
                    if self.active_section == "matches":
                        self._last_avatar_count = -1
                elif kind == "item_icon_bytes":
                    item_id, data = payload
                    self._item_icon_pending.discard(item_id)
                    self._install_item_icon_bytes(item_id, data)
                    self._fish_bait_icon_arrived(item_id)
                    if self.active_section == "overview":
                        self._render_high_value_items()
                        self._render_weekly_highlights()
                    elif self.active_section == "reds":
                        self._reds_icon_arrived(item_id)
                    elif self.active_section == "fishing":
                        self._fish_icon_arrived(item_id)
                elif kind == "done":
                    self.rows = core.build_rows(payload)
                    self._last_refresh_ts = datetime.now()
                    self._rerender_section(self.active_section)
                    self.set_status(f"Ready. Last updated "
                                    f"{datetime.now().strftime('%H:%M:%S')}.  "
                                    f"[creds: {core.credential_source()}]")
                    self._set_busy(match=False, quick=False)
                    self._refresh_data_stats()
                    self._schedule_next_auto_refresh()
                    self._maybe_auto_sync()
                elif kind == "auto_done":
                    self._on_auto_refresh_done(payload)
                elif kind == "auto_error":
                    self._on_auto_refresh_error(payload)
                elif kind == "profile_done":
                    self.profile_data = payload
                    if self.active_section == "profile":
                        self._render_profile()
                    self._update_sidebar_profile()
                    self._maybe_start_thirdparty_warmup(manual=True)
                    self.set_status(f"Profile updated "
                                    f"{datetime.now().strftime('%H:%M:%S')}.")
                    self._set_busy(profile=False)
                elif kind == "thirdparty_profile_done":
                    self._on_thirdparty_profile_done(payload)
                elif kind == "asset_calendar_done":
                    self._high_value_items = core.recent_high_value_items()
                    if self.active_section == "overview":
                        self._render_high_value_items()
                    self.set_status(f"High-value items updated "
                                    f"{datetime.now().strftime('%H:%M:%S')}.")
                elif kind == "door_codes_result":
                    self._on_door_codes_result(payload)
                elif kind == "reds_result":
                    self._on_reds_result(payload)
                elif kind == "fish_detail_icon":
                    self._on_fish_detail_icon(payload)
                elif kind == "fishing_result":
                    self._on_fishing_result(payload)
                elif kind == "weekly_report_done":
                    self._weekly_highlights = core.weekly_highlights()
                    if self.active_section == "overview":
                        self._render_weekly_highlights()
                    self.set_status(f"Weekly report updated "
                                    f"{datetime.now().strftime('%H:%M:%S')}.")
                elif kind == "detail_done":
                    rid, detail, error = payload
                    self._on_detail_fetched(rid, detail, error)
                elif kind == "backfill_progress":
                    self.set_status(payload)
                elif kind == "backfill_done":
                    self._backfill_active = False
                    self.set_status(f"Backfill complete: {payload}")
                    if self.active_section == "matches":
                        self._refresh_matches()
                elif kind == "accounts_changed":
                    self._on_accounts_changed()
                elif kind == "account_signin_done":
                    self._account_busy = False
                    self._on_accounts_changed()
                    if payload != "cancelled":
                        name = self.accounts.status().get("name") or "your account"
                        self.set_status(f"Signed in as {name}.")
                elif kind == "account_signin_error":
                    self._account_busy = False
                    self._on_accounts_changed()
                    messagebox.showerror("Sign-in", payload)
                elif kind == "native_login_done":
                    self._finish_native_login(payload)
                elif kind == "login_done":
                    self._on_login_done()
                elif kind == "login_error":
                    self._login_busy = False
                    messagebox.showerror("Login failed", payload)
                    self.set_status("Login failed.")
                    self._update_busy_state()
                elif kind == "error":
                    messagebox.showerror("Fetch failed", payload)
                    self.set_status("Error — see message box.")
                    self._set_busy(match=False, profile=False, quick=False)
                    self._schedule_next_auto_refresh()
                elif kind == "error_silent":
                    self.set_status(f"Profile fetch failed: {payload}")
                    self._set_busy(profile=False)
                elif kind == "community_link_done":
                    self._community_status = None
                    self._refresh_community_status_ui()
                    self.set_status(
                        f"Joined the community leaderboard as "
                        f"{payload.get('display_name', 'Player')}. Uploading your stats...")
                    # Joining only registers the player; upload their stats now so they appear
                    # with real numbers instead of waiting for the next refresh. The first
                    # upload can predate their matches finishing loading, so let the very next
                    # data refresh upload again (clears the 2-minute throttle).
                    self._last_auto_sync = datetime.min
                    self._set_community_busy(True)
                    threading.Thread(target=self._community_first_sync_worker,
                                     daemon=True).start()
                elif kind == "community_join_sync_failed":
                    self._set_community_busy(False)
                    self.set_status("Joined the leaderboard. The first upload didn't go "
                                    "through; it will retry on the next refresh.")
                    self.start_community_leaderboard_fetch()
                elif kind == "community_link_error":
                    self._set_community_busy(False)
                    messagebox.showerror("Couldn't join leaderboard", payload,
                                         parent=self.root)
                    self.set_status("Joining the leaderboard failed — see message box.")
                elif kind == "community_sync_done":
                    self._set_community_busy(False)
                    self.set_status(f"Synced to community server "
                                    f"{datetime.now().strftime('%H:%M:%S')}.")
                    self.start_community_leaderboard_fetch()
                elif kind == "community_sync_error":
                    self._set_community_busy(False)
                    messagebox.showerror("Sync failed", payload, parent=self.root)
                    self.set_status("Community sync failed — see message box.")
                elif kind == "community_link_expired":
                    # comm._request_authed() already cleared the stale
                    # local account file by the time this fires - just
                    # reflect that in the UI so "Linked as X" doesn't
                    # keep showing a link that no longer works.
                    self._set_community_busy(False)
                    self._community_status = None
                    self._refresh_community_status_ui()
                    messagebox.showinfo("Community link expired", payload,
                                        parent=self.root)
                    self.set_status("Community link expired. Click Join Leaderboard to relink.")
                elif kind == "community_unlink_done":
                    self._set_community_busy(False)
                    self._community_status = None
                    self._community_leaderboard = []
                    self._refresh_community_status_ui()
                    self._render_community_leaderboard()
                    self.set_status("Unlinked community account.")
                elif kind == "community_unlink_error":
                    self._set_community_busy(False)
                    messagebox.showerror("Unlink failed", payload, parent=self.root)
                elif kind == "community_leaderboard_done":
                    players, status, meta, period = payload
                    # status is about the account, not the board - always keep it
                    self._community_status = status
                    self._maybe_show_match_history_notice(status)
                    if period == self.community_period:
                        self._community_leaderboard = players
                        self._community_meta = meta
                        self._render_community_leaderboard()
                    self._refresh_community_status_ui()
                    # First moment the opted-in state is known after launch:
                    # send current stats now, rather than waiting for the
                    # next match refresh. (Otherwise updating the app and
                    # opening the board sent nothing, so the daily board
                    # stayed empty.) Same gates + 2-minute throttle apply.
                    self._maybe_auto_sync()
                elif kind == "player_matches_done":
                    player_id, name, matches = payload
                    win = self._player_profile_windows.get(player_id)
                    if win is not None:
                        try:
                            if win.winfo_exists():
                                self._populate_player_profile(win, player_id, name, matches)
                        except tk.TclError:
                            pass
                elif kind == "alert_item_search_done":
                    seq, query, items = payload
                    self._on_alert_item_search_done(seq, query, items)
                elif kind == "alert_item_price_done":
                    item_id, info = payload
                    self._on_alert_item_price_done(item_id, info)
                elif kind == "price_alert_poll_done":
                    self._alert_poll_running = False
                    self._apply_price_results(payload)
                elif kind == "gd_done":
                    done, res = payload
                    done(res)
                elif kind == "player_search_done":
                    searched_name, result = payload
                    if hasattr(self, "lookup_results_card"):
                        self._render_lookup_result(searched_name, result)
                elif kind == "overlay_search_done":
                    searched_name, status, result = payload
                    try:
                        if status == "not_configured":
                            self.search_overlay.show_error(
                                "Player Lookup isn't available in this version.")
                        elif result is None:
                            self.search_overlay.show_error(
                                thirdparty_mod.failure_message(searched_name))
                        else:
                            self.search_overlay.show_result(result)
                    except Exception:
                        pass
                elif kind == "community_auto_sync_done":
                    if self.active_section == "community":
                        self.start_community_leaderboard_fetch()
                elif kind == "community_auto_sync_expired":
                    self._community_status = None
                    self._refresh_community_status_ui()
                elif kind == "update_check_done":
                    status, detail, manual = payload
                    if status == "update":
                        info = detail
                        latest = info.get("latest_version", "?")
                        url = info.get("download_url") or ""
                        msg = f"Version {latest} is available (you're on {APP_VERSION})."
                        if url:
                            msg += f"\n{url}"
                        self._show_toast("Update Available", msg, duration_ms=10000)
                        if hasattr(self, "update_status_label"):
                            self.update_status_label.configure(
                                text=msg, fg=self.colors["ACCENT_HI"])
                        self._maybe_auto_download_update(info)
                    elif manual and hasattr(self, "update_status_label"):
                        if status == "current":
                            self.update_status_label.configure(
                                text=f"You're on the latest version ({APP_VERSION}).",
                                fg=self.colors["POSITIVE"])
                        elif status == "failed":
                            self.update_status_label.configure(
                                text="Couldn't check for updates. Try again later.",
                                fg=self.colors["NEGATIVE"])
                        else:
                            self.update_status_label.configure(
                                text="Updates aren't available in this version.",
                                fg=self.colors["FG_MUTED"])
                elif kind == "update_download_progress":
                    downloaded, total = payload
                    mb = downloaded / 1_000_000
                    if total:
                        self.set_status(f"Downloading update... {mb:.1f} / "
                                        f"{total / 1_000_000:.1f} MB")
                    else:
                        self.set_status(f"Downloading update... {mb:.1f} MB")
                elif kind == "update_ready":
                    version, staged_path = payload
                    self._update_download_busy = False
                    self._staged_update = (version, staged_path)
                    self.set_status(f"Update {version} downloaded and ready to install.")
                    if hasattr(self, "install_update_btn"):
                        self.install_update_btn.set_state("normal")
                    self._show_update_ready_dialog(version)
                elif kind == "update_download_failed":
                    self._update_download_busy = False
                    self.set_status(f"Update download failed: {payload}")
                elif kind == "community_optin_done":
                    opted_in_now = payload
                    if opted_in_now:
                        self.settings["community_match_history_ack"] = True
                        _save_settings({"community_match_history_ack": True})
                    self.set_status("Leaderboard visibility updated.")
                    self.start_community_leaderboard_fetch()
                elif kind == "community_optin_error":
                    messagebox.showerror("Couldn't update", payload, parent=self.root)
                    # Refetch so the checkbox reflects the server's actual
                    # state rather than the click that just failed.
                    self.start_community_leaderboard_fetch()
        except queue.Empty:
            pass
        self.root.after(80, self._poll_queue)

    # ------------------------------------------------------------------
    # Busy state
    # ------------------------------------------------------------------
    def _set_busy(self, match=None, profile=None, quick=None):
        if match is not None:
            self.match_busy = match
        if profile is not None:
            self.profile_busy = profile
        if quick is not None:
            self.quick_busy = quick
        self._update_busy_state()

    def _update_busy_state(self):
        if self.match_busy or self.profile_busy or self.quick_busy or self._login_busy:
            try:
                self.progress.start(12)
            except tk.TclError:
                pass
        else:
            try:
                self.progress.stop()
            except tk.TclError:
                pass

        def state(flag):
            return "normal" if not flag else "disabled"

        self.login_btn.set_state(state(self._login_busy))
        if hasattr(self, "native_login_btn"):
            self.native_login_btn.set_state(state(self._login_busy))
        self.refresh_btn.set_state(state(self.match_busy))
        self.refresh_all_btn.set_state(state(self.match_busy))
        self.refresh_profile_btn.set_state(state(self.profile_busy))
        self.quick_btn.set_state(state(self.quick_busy))
        self.backfill_btn.set_state(
            "disabled" if self._backfill_active else "normal")
        self.cancel_backfill_btn.set_state(
            "normal" if self._backfill_active else "disabled")

    def _append_debug(self, msg: str):
        self.debug_text.configure(state="normal")
        self.debug_text.insert("end", msg + "\n")
        self.debug_text.see("end")
        self.debug_text.configure(state="disabled")

    def set_status(self, msg: str):
        self.status_label.configure(text=msg)

    def do_export(self):
        if not self.rows:
            messagebox.showinfo("Nothing to export", "Fetch some data first.")
            return
        paths = core.export_csv(self.rows, self.summaries)
        messagebox.showinfo("Exported",
                            "Wrote:\n" + "\n".join(p.name for p in paths))

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Overlay / global hotkey / system tray
    # ------------------------------------------------------------------
    def _toggle_overlay(self):
        try:
            snapshot = core.overlay_snapshot(
                self.rows, core.load_cache(), session_start=self.session_start)
            self.overlay.toggle(snapshot)
        except Exception:
            pass  # the overlay is a glance-only convenience, never worth a crash

    def _refresh_overlay_if_visible(self):
        """Pushes a fresh snapshot to the overlay if it's currently on
        screen, without toggling it open/closed. Called when starting or
        ending a session so the overlay switches between SESSION/TODAY
        mode immediately - otherwise it would keep showing whatever mode
        was active when it was last opened until someone happened to
        toggle it again."""
        if not self.overlay.is_visible():
            return
        try:
            snapshot = core.overlay_snapshot(
                self.rows, core.load_cache(), session_start=self.session_start)
            self.overlay.show(snapshot)
        except Exception:
            pass

    def _start_hotkey_listener(self):
        mods, vk, _label = overlay_mod.resolve_hotkey(self.settings)
        self.hotkey_listener.start(mods, vk)

    def _stop_hotkey_listener(self):
        self.hotkey_listener.stop()

    def _toggle_search_overlay(self):
        try:
            self.search_overlay.toggle(on_submit=self._on_overlay_search_submit)
        except Exception:
            pass  # same convention as _toggle_overlay - never worth a crash

    def _on_overlay_search_submit(self, name: str):
        try:
            self.search_overlay.show_searching(name)
        except Exception:
            return
        threading.Thread(target=self._overlay_search_worker,
                         args=(name,), daemon=True).start()

    def _overlay_search_worker(self, name: str):
        if not thirdparty_mod.player_lookup_configured():
            self.msg_queue.put(("overlay_search_done",
                               (name, "not_configured", None)))
            return
        result = thirdparty_mod.search_player(name)
        self.msg_queue.put(("overlay_search_done", (name, "ok", result)))

    def _start_search_hotkey_listener(self):
        mods, vk, _label = overlay_mod.resolve_hotkey(
            self.settings, prefix="search", default_label="Ctrl+Shift+O")
        self.search_hotkey_listener.start(mods, vk)

    def _stop_search_hotkey_listener(self):
        self.search_hotkey_listener.stop()

    def _on_window_minimized(self, event):
        if event.widget is not self.root:
            return
        if self.root.state() != "iconic":
            return
        if not self.settings.get("minimize_to_tray"):
            return
        if not overlay_mod.TrayIcon.available():
            return
        # Deferred slightly: acting synchronously inside the <Unmap>
        # handler itself can race with Windows' own minimize animation.
        self.root.after(10, self._hide_to_tray)

    def _hide_to_tray(self):
        self.root.withdraw()
        if not self._tray_active:
            self.tray_icon.start()
            self._tray_active = True

    def _restore_from_tray(self):
        if self._tray_active:
            self.tray_icon.stop()
            self._tray_active = False
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _exit_app(self):
        self._on_close()

    def _on_close(self):
        """Cancel timers, close Discord RPC, stop the hotkey listener and
        tray icon (both are background threads - the app process
        wouldn't actually exit with one still running), destroy window."""
        self._cancel_auto_refresh()
        if self._status_reset_after_id is not None:
            try:
                self.root.after_cancel(self._status_reset_after_id)
            except tk.TclError:
                pass
            self._status_reset_after_id = None
        try:
            self.hotkey_listener.stop()
        except Exception:
            pass
        try:
            self.search_hotkey_listener.stop()
        except Exception:
            pass
        try:
            self.tray_icon.stop()
        except Exception:
            pass
        try:
            self.overlay.hide()
        except Exception:
            pass
        try:
            self.search_overlay.hide()
        except Exception:
            pass
        try:
            import delta_force_rpc
            delta_force_rpc.disable()
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def _remove_startup_and_exit():
    """DeltaForceTracker.exe --remove-startup: undoes the Windows startup
    entry without opening the app, for someone who wants to delete the
    folder and not leave that entry behind."""
    ok = startup_mod.set_enabled(False)
    _save_settings({"start_on_boot": False})
    root = tk.Tk()
    root.withdraw()
    messagebox.showinfo(
        "DF Tracker",
        "The Windows startup entry was removed." if ok else
        "Couldn't change the startup entry (it may not exist, or this "
        "isn't Windows).")
    root.destroy()


def main():
    # Captcha helper window (spawned by delta_force_native_login as a
    # subprocess so pywebview owns its own main thread). Must run before
    # any Tk code.
    if len(sys.argv) >= 3 and sys.argv[1] == "--captcha":
        import delta_force_native_login as _nl
        _nl._captcha_window_main(
            sys.argv[2], invisible="invisible" in sys.argv[3:])
        return

    if "--remove-startup" in sys.argv:
        _remove_startup_and_exit()
        return

    # One copy at a time. If DF Tracker is already running, ask it to come to the
    # front and exit quietly (a launch at Windows startup, --minimized, just exits).
    if not singleton.acquire(signal_existing="--minimized" not in sys.argv):
        return

    # Must happen before Tk() creates the actual window - Windows decides
    # whether this process gets DPI-scaled (blurry, since it's really
    # just bitmap-stretched) or renders at native resolution based on
    # this flag, and that decision is made at window-creation time, not
    # adjustable after the fact. No effect on non-Windows platforms;
    # never allowed to block startup over a cosmetic detail if it fails.
    if sys.platform.startswith("win"):
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()  # older Windows fallback
        except Exception:
            pass

    root = tk.Tk()
    app = TrackerApp(root)
    singleton.start_listener(lambda: app.msg_queue.put(("show_window", None)))
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        try:
            import tkinter.messagebox as mb
            mb.showerror("Startup error", str(e))
        except Exception:
            pass
        print(f"[fatal] {e}", file=sys.stderr)
        raise