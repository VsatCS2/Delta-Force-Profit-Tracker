"""
Leaderboard, Market and Weapon Code pages, plus the extra Player Lookup
sections. Kept out of delta_force_gui.py (already huge): TrackerApp mixes
this class in and only wires up three things -
  * NAV_ITEMS / TAB_FEATURES entries,
  * the three _build_*_section() calls,
  * one message-queue kind, "gd_done".

All network work runs on a thread and comes back through msg_queue, like the
rest of the app; the data logic itself lives in delta_force_gameapi.py.
"""
import threading
import time
import tkinter as tk
from tkinter import ttk

import delta_force_gameapi as gameapi
import delta_force_playerapi as papi
from delta_force_widgets import Card, bind_mousewheel_to_canvas

GAME_MODES = {1: "Operations", 2: "Warfare", 3: "Safehouse", 5: "Black Hawk Down",
              6: "Detonation", 8: "Carbin", 9: "Casual"}


def _n(v) -> str:
    return f"{int(v or 0):,}"


def _hm(seconds) -> str:
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    return f"{h}h {rem // 60}m" if h else f"{rem // 60}m {rem % 60}s"


def _pct(v) -> str:
    return f"{(v or 0) * 100:.0f}%"


def _money(v) -> str:
    return f"{int(v):,}" if v else "-"


class GameDataMixin:
    # ------------------------------------------------------------- plumbing
    def _gd_run(self, work, done):
        """Run work() off the UI thread, then done(result) on it."""
        def go():
            try:
                result = work()
            except Exception as e:                     # never kill the thread silently
                result = {"error": f"Unexpected error: {type(e).__name__}"}
            self.msg_queue.put(("gd_done", (done, result)))
        threading.Thread(target=go, daemon=True).start()

    def _gd_scroll_page(self, key, title, subtitle):
        c = self.colors
        frame = tk.Frame(self.content, bg=c["BG_TOP"])
        self._section_frames[key] = frame
        self._section_heading(frame, title, subtitle)
        holder = tk.Frame(frame, bg=c["BG_TOP"])
        holder.pack(fill="both", expand=True)
        canvas = tk.Canvas(holder, bg=c["BG_TOP"], highlightthickness=0)
        scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=c["BG_TOP"])
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(win, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        bind_mousewheel_to_canvas(canvas)
        return inner

    def _gd_note(self, parent_attr, text, error=False):
        """Replace the contents of a card with one message."""
        c = self.colors
        body = getattr(self, parent_attr).body
        for w in body.winfo_children():
            w.destroy()
        tk.Label(body, text=text, bg=c["SURFACE"],
                 fg=c["NEGATIVE"] if error else c["FG_MUTED"], font=("Segoe UI", 10),
                 anchor="w", justify="left", wraplength=700).pack(fill="x")

    def _gd_tree(self, parent, columns, height=14):
        """columns: [(id, heading, width, anchor)] -> striped Treeview."""
        c = self.colors
        tree = ttk.Treeview(parent, columns=[x[0] for x in columns], show="headings",
                            height=height, selectmode="browse")
        for cid, head, width, anchor in columns:
            tree.heading(cid, text=head, anchor=anchor)
            tree.column(cid, width=width, minwidth=50, anchor=anchor,
                        stretch=(cid == columns[0][0] or cid == columns[1][0]))
        tree.tag_configure("even", background=c["SURFACE"])
        tree.tag_configure("odd", background=c["SURFACE_ALT"])
        return tree

    def _gd_fill(self, tree, rows):
        tree.delete(*tree.get_children())
        for i, values in enumerate(rows):
            tree.insert("", "end", iid=f"r{i}", values=values,
                        tags=("even" if i % 2 == 0 else "odd",))

    def _gd_search_bar(self, inner, button_text, command, var_attr, entry_attr):
        c = self.colors
        card = Card(inner, c, padding=(16, 10), radius=12, shadow=False)
        card.pack(fill="x", pady=(0, 10), padx=(0, 6))
        tk.Label(card.body, text="⌕", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 13)).pack(side="left", padx=(0, 10))
        var = tk.StringVar()
        setattr(self, var_attr, var)
        entry = tk.Entry(card.body, textvariable=var, bd=0, bg=c["SURFACE"], fg=c["FG"],
                         insertbackground=c["FG"], font=("Segoe UI", 10),
                         highlightthickness=0)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda e: command())
        setattr(self, entry_attr, entry)
        btn = self._pill_button(card.body, button_text, command, primary=True)
        btn.pack(side="left", padx=(10, 0))
        return btn

    # ============================================================ leaderboard
    def _build_leaderboard_section(self):
        c = self.colors
        inner = self._gd_scroll_page(
            "leaderboard", "Leaderboard",
            "The game's official player rankings. Double-click a player to look them up.")
        self._lb_page, self._lb_loaded = 1, False
        bar = Card(inner, c, padding=(16, 10), radius=12, shadow=False)
        bar.pack(fill="x", pady=(0, 10), padx=(0, 6))
        tk.Label(bar.body, text="Board", bg=c["SURFACE"], fg=c["FG_DIM"],
                 font=("Segoe UI", 10)).pack(side="left", padx=(0, 10))
        self._lb_board_var = tk.StringVar(value=gameapi.BOARDS[0][1])
        box = ttk.Combobox(bar.body, textvariable=self._lb_board_var, state="readonly",
                           values=[b[1] for b in gameapi.BOARDS], width=22)
        box.pack(side="left")
        box.bind("<<ComboboxSelected>>", lambda e: self._lb_load(1))
        self._pill_button(bar.body, "Refresh", lambda: self._lb_load(self._lb_page),
                          primary=False).pack(side="left", padx=(10, 0))
        self._lb_prev = self._pill_button(bar.body, "‹ Prev", lambda: self._lb_load(self._lb_page - 1))
        self._lb_prev.pack(side="right")
        self._lb_next = self._pill_button(bar.body, "Next ›", lambda: self._lb_load(self._lb_page + 1))
        self._lb_next.pack(side="right", padx=(0, 8))

        self._lb_card = Card(inner, c, padding=(18, 16), radius=14)
        self._lb_card.pack(fill="x", padx=(0, 6))
        self._gd_note("_lb_card", "Loading...")
        self._lb_rows = {}

    def _lb_board_id(self):
        label = self._lb_board_var.get()
        return next((b for b, name in gameapi.BOARDS if name == label), 1001)

    def _lb_load(self, page):
        if page < 1:
            return
        self._lb_loaded = True            # a failure below flips it back so the next visit retries
        self._gd_note("_lb_card", "Loading...")
        board = self._lb_board_id()
        self._gd_run(lambda: gameapi.leaderboard(board, page), self._lb_done)

    def _lb_done(self, res):
        if not hasattr(self, "_lb_card"):
            return
        if res.get("error"):
            self._lb_loaded = False
            self._gd_note("_lb_card", res["error"], error=True)
            return
        if not res["rows"]:
            self._gd_note("_lb_card", "No entries on this page.")
            return
        c = self.colors
        self._lb_page = res["page"]
        body = self._lb_card.body
        for w in body.winfo_children():
            w.destroy()
        tree = self._gd_tree(body, [("rank", "#", 60, "w"), ("name", "Player", 260, "w"),
                                    ("score", "Score", 120, "e"), ("level", gameapi.level_label(self._lb_board_id()), 90, "e")],
                             height=min(len(res["rows"]), 20))
        self._lb_rows = {}
        for i, r in enumerate(res["rows"]):
            iid = f"r{i}"
            self._lb_rows[iid] = r
            tree.insert("", "end", iid=iid, tags=("even" if i % 2 == 0 else "odd",),
                        values=(r["rank"], r["name"], _n(r["score"]), r["level"] or ""))
        tree.bind("<Double-1>", self._lb_open_player)
        tree.configure(cursor="hand2")
        tree.pack(fill="x")
        foot = f"Page {res['page']}"
        if res["self_rank"]:
            foot += f"   ·   Your rank: #{res['self_rank']:,}"
        tk.Label(body, text=foot, bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(8, 0))
        self._lb_loaded = True

    def _lb_open_player(self, event):
        tree = event.widget
        iid = tree.identify_row(event.y)
        row = self._lb_rows.get(iid)
        if not row:
            return
        query = row["name"] if row["name"] != "(hidden)" else str(row["player_id"] or "")
        if query:
            self._show_section("lookup")
            self._start_player_search(query)

    # ================================================================ market
    def _build_market_section(self):
        c = self.colors
        inner = self._gd_scroll_page(
            "market", "Market",
            "Live auction prices for any item, and the Exchange's reference prices.")
        self._mk_mode = "auction"
        modes = tk.Frame(inner, bg=c["BG_TOP"])
        modes.pack(fill="x", pady=(0, 10), padx=(0, 6))
        self._mk_btn_auction = self._pill_button(modes, "Auction", lambda: self._mk_set_mode("auction"),
                                                 primary=True)
        self._mk_btn_auction.pack(side="left")
        self._mk_btn_exchange = self._pill_button(modes, "Exchange", lambda: self._mk_set_mode("exchange"))
        self._mk_btn_exchange.pack(side="left", padx=(8, 0))

        self._mk_search_wrap = tk.Frame(inner, bg=c["BG_TOP"])
        self._mk_search_wrap.pack(fill="x")
        self._mk_search_btn = self._gd_search_bar(
            self._mk_search_wrap, "Check prices", self._mk_search,
            "_mk_query_var", "_mk_query_entry")
        self._mk_hint = tk.Label(
            inner, text="Type part of an item name, e.g. \"Reactor\" or \"Keycard\". "
                        "Up to 40 matching items are priced in one go.",
            bg=c["BG_TOP"], fg=c["FG_MUTED"], font=("Segoe UI", 9), anchor="w")
        self._mk_hint.pack(fill="x", pady=(0, 10))

        self._mk_card = Card(inner, c, padding=(18, 16), radius=14)
        self._mk_card.pack(fill="x", padx=(0, 6), pady=(0, 10))
        self._gd_note("_mk_card", "Search for an item above.")
        self._mk_detail_card = Card(inner, c, padding=(18, 14), radius=14)
        self._mk_detail_card.pack(fill="x", padx=(0, 6))
        self._gd_note("_mk_detail_card", "Double-click an item to see its cheapest listings.")
        self._mk_rows, self._mk_exchange_start, self._mk_exchange_rows = {}, 0, []

    def _mk_set_mode(self, mode):
        self._mk_mode = mode
        if mode == "auction":
            self._mk_search_wrap.pack(fill="x", before=self._mk_hint)
            self._mk_hint.pack(fill="x", pady=(0, 10))
            self._gd_note("_mk_card", "Search for an item above.")
        else:
            self._mk_search_wrap.pack_forget()
            self._mk_hint.pack_forget()
            self._mk_exchange_start, self._mk_exchange_rows = 0, []
            self._mk_load_exchange()
        self._gd_note("_mk_detail_card", "Double-click an item to see its cheapest listings."
                      if mode == "auction" else "Reference prices come from the game's Exchange.")

    def _mk_search(self):
        matches = gameapi.search_items(self._mk_query_var.get(), limit=40)
        if not matches:
            self._gd_note("_mk_card", "No items match that name. Try a shorter word.", error=True)
            return
        self._gd_note("_mk_card", f"Checking prices for {len(matches)} item(s)...")
        ids = [m["id"] for m in matches]
        self._gd_run(lambda: gameapi.market(ids), self._mk_done)

    def _mk_done(self, res):
        if not hasattr(self, "_mk_card") or self._mk_mode != "auction":
            return
        if res.get("error"):
            self._gd_note("_mk_card", res["error"], error=True)
            return
        c = self.colors
        body = self._mk_card.body
        for w in body.winfo_children():
            w.destroy()
        rows = sorted(res["rows"], key=lambda r: (r["listed"] == 0, r["name"].lower()))
        tree = self._gd_tree(body, [("name", "Item", 200, "w"), ("lowest", "Lowest", 90, "e"),
                                    ("listed", "Listed", 70, "e"), ("avg", "Average", 90, "e"),
                                    ("guide", "Guide", 90, "e")], height=min(len(rows), 16))
        self._mk_rows = {}
        for i, r in enumerate(rows):
            iid = f"r{i}"
            self._mk_rows[iid] = r
            tree.insert("", "end", iid=iid, tags=("even" if i % 2 == 0 else "odd",),
                        values=(r["name"], _money(r["lowest"]), _n(r["listed"]),
                                _money(r["average"]), _money(r["guide"])))
        tree.bind("<Double-1>", self._mk_open_item)
        tree.configure(cursor="hand2")
        tree.pack(fill="x")
        note = "Prices in credits. Lowest = cheapest current listing."
        if res.get("tax_percent"):
            note += f"  Auction fee: about {res['tax_percent']:g}%."
        tk.Label(body, text=note, bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 9),
                 anchor="w").pack(fill="x", pady=(8, 0))

    def _mk_open_item(self, event):
        row = self._mk_rows.get(event.widget.identify_row(event.y))
        if not row:
            return
        self._gd_note("_mk_detail_card", f"Loading listings for {row['name']}...")
        self._gd_run(lambda: gameapi.listings(row["id"]),
                     lambda res, n=row["name"]: self._mk_detail_done(n, res))

    def _mk_detail_done(self, name, res):
        if not hasattr(self, "_mk_detail_card"):
            return
        if res.get("error"):
            self._gd_note("_mk_detail_card", res["error"], error=True)
            return
        if not res["rows"]:
            self._gd_note("_mk_detail_card", f"No one is selling {name} right now.")
            return
        c = self.colors
        body = self._mk_detail_card.body
        for w in body.winfo_children():
            w.destroy()
        tk.Label(body, text=f"CHEAPEST LISTINGS - {name.upper()}", bg=c["SURFACE"],
                 fg=c["FG_MUTED"], font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(0, 8))
        tree = self._gd_tree(body, [("price", "Price", 140, "e"), ("qty", "Qty", 80, "e"),
                                    ("dur", "Durability", 140, "e")], height=min(len(res["rows"]), 12))
        self._gd_fill(tree, [(_money(r["price"]), r["qty"],
                              f"{r['health']}/{r['health_max']}" if r["health_max"] else "-")
                             for r in res["rows"]])
        tree.pack(fill="x")

    def _mk_load_exchange(self):
        self._gd_note("_mk_card", "Loading Exchange...")
        start = self._mk_exchange_start
        self._gd_run(lambda: gameapi.exchange(start, 40), self._mk_exchange_done)

    def _mk_exchange_done(self, res):
        if not hasattr(self, "_mk_card") or self._mk_mode != "exchange":
            return
        if res.get("error"):
            self._gd_note("_mk_card", res["error"], error=True)
            return
        c = self.colors
        self._mk_exchange_rows += res["rows"]
        self._mk_exchange_start = res["next_start"]
        body = self._mk_card.body
        for w in body.winfo_children():
            w.destroy()
        rows = self._mk_exchange_rows
        if not rows:
            self._gd_note("_mk_card", "The Exchange returned no items.")
            return
        tree = self._gd_tree(body, [("name", "Item", 200, "w"), ("price", "Price", 90, "e"),
                                    ("recycle", "Sells back", 90, "e"), ("limit", "Limit", 60, "e"),
                                    ("lv", "Unlock Lv", 80, "e")], height=min(len(rows), 18))
        self._gd_fill(tree, [(r["name"], _money(r["price"]), _money(r["recycle"]),
                              r["limit"] or "-", r["unlock_level"] or "-") for r in rows])
        tree.pack(fill="x")
        if not res["finished"] and res["rows"]:
            self._pill_button(body, "Load more", self._mk_load_exchange).pack(anchor="w", pady=(10, 0))

    # ========================================================== weapon codes
    def _build_weapons_section(self):
        c = self.colors
        inner = self._gd_scroll_page(
            "weapons", "Weapon Codes",
            "Paste a weapon share code from the game to see the full build.")
        self._wc_btn = self._gd_search_bar(inner, "Decode", self._wc_decode,
                                           "_wc_code_var", "_wc_code_entry")
        self._wc_card = Card(inner, c, padding=(22, 18), radius=14)
        self._wc_card.pack(fill="x", padx=(0, 6))
        self._gd_note("_wc_card", "Paste a share code above and press Decode.")

    def _wc_decode(self):
        code = self._wc_code_var.get().strip()
        if not code:
            return
        self._gd_note("_wc_card", "Decoding...")
        self._gd_run(lambda: gameapi.weapon_from_code(code), self._wc_done)

    def _wc_copy_raw(self):
        import json
        self.root.clipboard_clear()
        self.root.clipboard_append(json.dumps(self._wc_raw, indent=1)[:60000])

    def _wc_done(self, res):
        if not hasattr(self, "_wc_card"):
            return
        if res.get("error"):
            self._gd_note("_wc_card", res["error"], error=True)
            return
        c = self.colors
        body = self._wc_card.body
        for w in body.winfo_children():
            w.destroy()
        tk.Label(body, text=res["weapon"], bg=c["SURFACE"], fg=c["FG"],
                 font=("Segoe UI Semibold", 16), anchor="w").pack(fill="x")
        if res.get("style"):
            tk.Label(body, text=f"Build: {res['style']}", bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 10), anchor="w").pack(fill="x", pady=(2, 0))
        tk.Frame(body, bg=c["BORDER_SOFT"], height=1).pack(fill="x", pady=(12, 12))
        if not res["parts"]:
            tk.Label(body, text="No attachments on this build.", bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 10), anchor="w").pack(fill="x")
            return
        tree = self._gd_tree(body, [("slot", "Slot", 130, "w"), ("name", "Attachment", 330, "w")],
                             height=min(len(res["parts"]), 14))
        self._gd_fill(tree, [(p["slot"], ("      " * p.get("depth", 0)) + p["name"]
                              + ("" if not p["name"].startswith("Item ") else "  (name unknown)"))
                             for p in res["parts"]])
        tree.pack(fill="x")
        self._wc_raw = res.get("raw") or {}
        self._pill_button(body, "Copy raw data", self._wc_copy_raw).pack(anchor="w", pady=(12, 0))

    # ===================================================== lookup extensions
    def _build_lookup_extras(self, body, result):
        """More sections from data the lookup already fetched, plus a button
        that loads the on-demand details (friendly ID, profile, status)."""
        c = self.colors
        extra = result.get("extra") or {}

        def section(title, cells):
            cells = [(a, b) for a, b in cells if b not in (None, "", "-")]
            if not cells:
                return
            tk.Label(body, text=title, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(14, 8))
            grid = tk.Frame(body, bg=c["SURFACE"])
            grid.pack(fill="x")
            for i, (label, value) in enumerate(cells):
                col = tk.Frame(grid, bg=c["SURFACE"])
                col.grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 28), pady=(0, 10))
                tk.Label(col, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                         font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
                tk.Label(col, text=value, bg=c["SURFACE"], fg=c["FG"],
                         font=("Segoe UI Semibold", 13), anchor="w").pack(fill="x")

        o = extra.get("overall") or {}
        section("SURVIVAL", [
            ("AVG SURVIVAL TIME", _hm(o["avg_survival_seconds"]) if o.get("avg_survival_seconds") else None),
            ("BEST ESCAPE STREAK", _n(o["max_escape_streak"]) if o.get("max_escape_streak") else None),
            ("MATCHES GIVEN UP", _n(o["gave_up"]) if o.get("gave_up") else None),
        ])
        p = extra.get("peak") or {}
        section("PEAK MODE", [
            ("PEAK SCORE", _n(p["score"]) if p.get("score") else None),
            ("BEST PEAK SCORE", _n(p["score_max"]) if p.get("score_max") else None),
            ("MATCHES", _n(p["matches"]) if p.get("matches") else None),
            ("TOP 3 FINISHES", _n(p["top3"]) if p.get("top3") else None),
            ("WINS", _n(p["champion"]) if p.get("champion") else None),
        ])
        w = extra.get("warfare") or {}
        section("WARFARE", [
            ("MATCHES", _n(w.get("matches"))), ("WINS", _n(w.get("wins"))),
            ("WIN RATE", _pct(w.get("win_rate"))), ("KILLS", _n(w.get("kills"))),
            ("DEATHS", _n(w.get("deaths"))), ("K/D", f"{w.get('kd', 0):.2f}"),
            ("HEADSHOT KILLS", _n(w.get("headshot_kills")) if w.get("headshot_kills") else None),
            ("ASSISTS", _n(w.get("assists")) if w.get("assists") else None),
            ("MVP", _n(w.get("mvp")) if w.get("mvp") else None),
            ("CAPTURE POINTS", _n(w.get("capture_points")) if w.get("capture_points") else None),
            ("VEHICLE KILLS", _n(w.get("vehicle_kills")) if w.get("vehicle_kills") else None),
            ("RANK SCORE", _n(w.get("rank_score")) if w.get("rank_score") else None),
            ("BEST RANK SCORE", _n(w.get("rank_score_max")) if w.get("rank_score_max") else None),
            ("COMMANDER SCORE", _n(w.get("commander_score")) if w.get("commander_score") else None),
            ("HIT RATE", _pct(w["hit_rate"]) if w.get("hit_rate") else None),
            ("PLAY TIME", _hm(w["play_time_seconds"]) if w.get("play_time_seconds") else None),
        ] if w else [])
        r = extra.get("raid") or {}
        section("RAID", [
            ("RUNS", _n(r.get("runs"))), ("CLEARS", _n(r.get("clears")) if r.get("clears") else None),
            ("PERFECT CLEARS", _n(r["perfect_clears"]) if r.get("perfect_clears") else None),
            ("FASTEST HELL CLEAR", _hm(r["hell_fastest_seconds"]) if r.get("hell_fastest_seconds") else None),
        ] if r else [])
        rs = extra.get("recent_scores") or {}
        section("RECENT FORM (SCORES)", [
            ("COMBAT", _n(rs.get("combat"))), ("SURVIVAL", _n(rs.get("survival"))),
            ("CO-OP", _n(rs.get("coop"))), ("SEARCH", _n(rs.get("search"))),
            ("WEALTH", _n(rs.get("wealth"))),
        ] if rs else [])
        a = extra.get("account") or {}
        section("ACCOUNT", [
            ("PLATFORM", a.get("platform")),
            ("DETONATION SCORE (PC)", _n(a["blast_pc_score"]) if a.get("blast_pc_score") else None),
            ("DETONATION SCORE (MOBILE)", _n(a["blast_mobile_score"]) if a.get("blast_mobile_score") else None),
            ("LAST LOGIN", (a.get("last_login") or "")[:10] or None),
        ])

        # ---- on-demand details (4 requests, so behind a button) ----
        tk.Label(body, text="MORE DETAILS", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(14, 8))
        holder = tk.Frame(body, bg=c["SURFACE"])
        holder.pack(fill="x")
        pid = papi._i(result.get("player_id"))
        cached = papi._extras_cache.get(pid)
        if cached:
            self._render_lookup_more(holder, cached[1])
        elif pid:
            tk.Label(holder, text="In-game ID, account levels and live status.",
                     bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 9),
                     anchor="w").pack(fill="x", pady=(0, 8))
            btn = self._pill_button(holder, "Load more details",
                                    lambda: self._lookup_more_start(holder, pid))
            btn.pack(anchor="w")

    def _lookup_more_start(self, holder, pid):
        c = self.colors
        for w in holder.winfo_children():
            w.destroy()
        tk.Label(holder, text="Loading...", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 9), anchor="w").pack(fill="x")
        self._gd_run(lambda: papi.get_extras(pid),
                     lambda res: self._lookup_more_done(holder, res))

    def _lookup_more_done(self, holder, res):
        try:
            if not holder.winfo_exists():
                return
        except tk.TclError:
            return
        for w in holder.winfo_children():
            w.destroy()
        self._render_lookup_more(holder, res)

    def _render_lookup_more(self, holder, res):
        c = self.colors
        if res.get("error"):
            tk.Label(holder, text=res["error"], bg=c["SURFACE"], fg=c["NEGATIVE"],
                     font=("Segoe UI", 9), anchor="w", justify="left",
                     wraplength=700).pack(fill="x")
            return
        cells, status_note = [], ""
        if res.get("friendly_id"):
            cells.append(("PLAYER ID", res["friendly_id"]))
        prof = res.get("profile") or {}
        if prof.get("account_level"):
            cells.append(("ACCOUNT LEVEL", _n(prof["account_level"])))
        if prof.get("fishing_level"):
            cells.append(("FISHING LEVEL", _n(prof["fishing_level"])))
        if prof.get("blast_level"):
            cells.append(("DETONATION LEVEL", _n(prof["blast_level"])))
        if prof.get("praised"):
            cells.append(("PRAISES", _n(prof["praised"])))
        if prof.get("registered"):
            cells.append(("REGISTERED", prof["registered"][:10]))
        st = res.get("status")
        if st:
            # The API's status only says online or offline (it can't separate
            # "in the lobby" from "in a match"). `since` is a unix time, not a
            # duration: how long ago the status started.
            if st["invisible"]:
                text = "Appearing offline"
            elif st.get("online"):
                text = "Online"
                where = gameapi.map_name(st["map_id"]) or GAME_MODES.get(st["game_mode"], "")
                if where:
                    text += f" - {where}"
                age = int(time.time()) - st.get("since", 0)
                if st.get("since", 0) > 1_000_000_000 and 0 <= age < 7 * 86400:
                    text += f" (for {_hm(age)})"
                if st["party_size"] > 1:
                    text += f", squad of {st['party_size']}"
            else:
                text = "Offline"
            cells.append(("STATUS", text))
            status_note = (f"Status code {st.get('raw_state')}, mode {st['game_mode']}, "
                           f"map {st['map_id']}")
        if not cells:
            tk.Label(holder, text="Nothing more is available for this player.", bg=c["SURFACE"],
                     fg=c["FG_MUTED"], font=("Segoe UI", 9), anchor="w").pack(fill="x")
            return
        grid = tk.Frame(holder, bg=c["SURFACE"])
        grid.pack(fill="x")
        for i, (label, value) in enumerate(cells):
            col = tk.Frame(grid, bg=c["SURFACE"])
            col.grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 28), pady=(0, 10))
            tk.Label(col, text=label, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
            tk.Label(col, text=value, bg=c["SURFACE"], fg=c["FG"],
                     font=("Segoe UI Semibold", 13), anchor="w").pack(fill="x")
        if status_note:
            tk.Label(holder, text=status_note, bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 8), anchor="w").pack(fill="x")
