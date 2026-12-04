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
import hashlib
import io
import threading
import time
import urllib.request
import tkinter as tk
from tkinter import ttk

try:
    from PIL import Image, ImageDraw, ImageTk
    _HAVE_PIL = True
except ImportError:                                  # pictures are optional
    _HAVE_PIL = False

import delta_force_gameapi as gameapi
import delta_force_httplog as httplog
from delta_force_paths import APP_DATA_DIR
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

    # ------------------------------------------------------------- pictures
    _GD_IMG_DIR = APP_DATA_DIR / "gd_images"
    _GD_IMG_SLOTS = threading.Semaphore(6)           # polite parallel downloads

    def _gd_image_bytes(self, url):
        disk = self._GD_IMG_DIR / (hashlib.sha1(url.encode()).hexdigest() + ".img")
        try:
            if disk.exists():
                return disk.read_bytes()
        except Exception:
            pass
        with self._GD_IMG_SLOTS:
            try:
                if url.startswith("//"):
                    url = "https:" + url
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0 DFTracker", "Accept": "image/*,*/*"})
                t0 = time.time()
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = resp.read(2_000_000)
                    httplog.log_exchange("GET", url, dict(req.header_items()), None,
                                         status=resp.status, resp_headers=dict(resp.headers),
                                         resp_body=f"<{len(data)} bytes>", elapsed=time.time() - t0)
            except Exception as e:
                httplog.log_exchange("GET", url, dict(req.header_items()), None,
                                     error=f"{type(e).__name__}: {e}", elapsed=time.time() - t0)
                self._gd_img_error = f"{type(e).__name__}: {e}"[:120]
                return None
        try:
            self._GD_IMG_DIR.mkdir(parents=True, exist_ok=True)
            disk.write_bytes(data)
        except Exception:
            pass
        return data

    def _gd_make_photo(self, data, size, circle):
        try:
            img = Image.open(io.BytesIO(data)).convert("RGBA")
            if circle == "cover":                      # square, fills the whole cell
                side = min(img.size)
                left, top = (img.width - side) // 2, (img.height - side) // 2
                img = img.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)
            elif circle:
                side = min(img.size)
                left, top = (img.width - side) // 2, (img.height - side) // 2
                img = img.crop((left, top, left + side, top + side))
                img = img.resize((size, size), Image.LANCZOS)
                mask = Image.new("L", (size, size), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
                img.putalpha(mask)
            else:
                img.thumbnail((size, size), Image.LANCZOS)
                canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
                canvas.paste(img, ((size - img.width) // 2, (size - img.height) // 2), img)
                img = canvas
            return ImageTk.PhotoImage(img)
        except Exception:
            return None

    def _gd_placeholder(self, size):
        """A neutral 'no avatar' square (person silhouette), made once per size."""
        cache = self.__dict__.setdefault("_gd_ph_cache", {})
        if size not in cache and _HAVE_PIL:
            img = Image.new("RGBA", (size * 4, size * 4), (44, 58, 84, 255))
            d, w = ImageDraw.Draw(img), size * 4
            fg = (104, 124, 158, 255)
            d.ellipse((w * .33, w * .20, w * .67, w * .54), fill=fg)                 # head
            d.ellipse((w * .16, w * .60, w * .84, w * 1.18), fill=fg)                # shoulders
            cache[size] = ImageTk.PhotoImage(img.resize((size, size), Image.LANCZOS))
        return cache.get(size)

    def _gd_attach_image(self, tree, iid, url, size=32, circle=False, on_fail=None,
                         placeholder=False):
        """Show the picture at `url` in the row's #0 cell once it has loaded."""
        if not _HAVE_PIL:
            return
        ph = self._gd_placeholder(size) if placeholder else None
        if not url:
            if ph is not None:
                tree.item(iid, image=ph)
            return
        cache = self.__dict__.setdefault("_gd_img_cache", {})
        if ph is not None:
            tree.item(iid, image=ph)                      # shown until the real picture arrives
        key = (url, size, circle)
        tree._gd_urls = getattr(tree, "_gd_urls", {})
        tree._gd_urls[iid] = key
        if key in cache:
            if cache[key] is not None:
                tree.item(iid, image=cache[key])
            return

        def done(data, tree=tree, iid=iid, key=key):
            photo = cache.get(key)
            if photo is None and data:
                photo = self._gd_make_photo(data, size, circle)
            cache[key] = photo
            if photo is None and on_fail:
                on_fail(getattr(self, "_gd_img_error", "") or "not an image")
            try:
                if photo is not None and tree.exists(iid) and tree._gd_urls.get(iid) == key:
                    tree.item(iid, image=photo)
            except tk.TclError:
                pass                                  # the table was rebuilt meanwhile
        self._gd_run(lambda: self._gd_image_bytes(url), done)

    def _gd_tree(self, parent, columns, height=14, pictures=False, rowheight=None):
        """columns: [(id, heading, width, anchor)] -> striped Treeview.
        pictures=True adds a left-hand cell that can hold a small image."""
        c = self.colors
        tree = ttk.Treeview(parent, columns=[x[0] for x in columns],
                            show="tree headings" if pictures else "headings",
                            height=height, selectmode="browse")
        if rowheight:                                  # tighter rows, same look as the others
            name = f"GD{rowheight}.Treeview"
            ttk.Style().configure(name, rowheight=rowheight)
            tree.configure(style=name)
        if pictures:
            tree.column("#0", width=48, minwidth=48, stretch=False, anchor="center")
            tree.heading("#0", text="")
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
        self._lb_next = self._pill_button(bar.body, "Next ›", lambda: self._lb_load(self._lb_page + 1))
        self._lb_next.pack(side="right")
        self._lb_prev.pack(side="right", padx=(0, 8))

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
        ops = self._lb_board_id() == 1001
        cols = [("rank", "#", 44, "w"), ("name", "Player", 180, "w"), ("score", "Score", 80, "e")]
        if ops:
            cols.append(("tier", "Rank", 120, "w"))
        cols.append(("level", gameapi.level_label(self._lb_board_id()), 64, "e"))
        tree = self._gd_tree(body, cols, height=min(len(res["rows"]), 20), pictures=True,
                             rowheight=30)
        self._lb_rows = {}
        for i, r in enumerate(res["rows"]):
            iid = f"r{i}"
            self._lb_rows[iid] = r
            vals = [r["rank"], r["name"], _n(r["score"])]
            if ops:
                vals.append(f"★ {r['stars']:,}  Pinnacle" if r["stars"] else (r["tier"] or ""))
            vals.append(r["level"] or "")
            tree.insert("", "end", iid=iid, tags=("even" if i % 2 == 0 else "odd",),
                        values=vals)
            self._gd_attach_image(tree, iid, r.get("pic_url"), 26, circle="cover",
                                  on_fail=self._lb_pic_failed, placeholder=True)
        tree.bind("<Double-1>", self._lb_open_player)
        tree.configure(cursor="hand2")
        tree.pack(fill="x")
        foot = f"Page {res['page']}"
        if res["self_rank"]:
            foot += f"   ·   Your rank: #{res['self_rank']:,}"
        links = sum(1 for r in res["rows"] if r.get("pic_url"))
        foot += f"   ·   Profile pictures: {links} of {len(res['rows'])} rows had a link"
        sample = next((r["pic_raw"] for r in res["rows"] if r.get("pic_raw")), "")
        if sample:
            foot += f" (e.g. {sample[:60]})"
        self._lb_foot = tk.Label(body, text=foot, bg=c["SURFACE"], fg=c["FG_MUTED"],
                                 font=("Segoe UI", 9), anchor="w")
        self._lb_foot.pack(fill="x", pady=(8, 0))
        self._lb_pic_errors = 0
        self._lb_loaded = True

    def _lb_pic_failed(self, why):
        try:
            self._lb_pic_errors += 1
            self._lb_foot.configure(text=self._lb_foot.cget("text").split("   ·   Pictures failed")[0]
                                    + f"   ·   Pictures failed: {self._lb_pic_errors} ({why})")
        except Exception:
            pass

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
            inner, wraplength=640, justify="left", text="Type part of an item name, e.g. \"Reactor\" or \"Keycard\". "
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
        self._mk_exchange_finished = False

    def _mk_set_mode(self, mode):
        self._mk_mode = mode
        self._mk_btn_auction.set_variant(mode == "auction")
        self._mk_btn_exchange.set_variant(mode == "exchange")
        # Both modes use the search box: item lookup (Auction) or a filter
        # over the loaded list (Exchange).
        self._mk_search_btn.configure(text="Check prices" if mode == "auction" else "Filter")
        self._mk_hint.configure(
            text="Type part of an item name, e.g. \"Reactor\" or \"Keycard\". "
                 "Up to 40 matching items are priced in one go." if mode == "auction" else
                 "The Exchange is a barter shop: you hand in items (shown under Costs) and get the "
                 "listed item back. Filter by item or category, e.g. \"Rifle\".")
        self._mk_query_var.set("")
        if mode == "auction":
            self._gd_note("_mk_card", "Search for an item above.")
            self._gd_note("_mk_detail_card", "Double-click an item to see its cheapest listings.")
        else:
            self._mk_exchange_start, self._mk_exchange_rows = 0, []
            self._gd_note("_mk_detail_card", "Costs are items you hand in (e.g. 1 x Item + 2 x Item); "
                                              "click a row to see them.")
            self._mk_load_exchange()

    def _mk_search(self):
        if self._mk_mode == "exchange":
            self._mk_render_exchange()
            return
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
        note = "Prices in Alloy. Lowest = cheapest current listing."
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
        self._mk_exchange_rows += res["rows"]
        self._mk_exchange_start = res["next_start"]
        self._mk_exchange_finished = bool(res["finished"]) or not res["rows"]
        self._mk_render_exchange()

    def _gd_icon_label(self, parent, url, size=40, bg=None):
        """A square label that shows the picture at `url` once it has loaded."""
        c = self.colors
        lab = tk.Label(parent, bg=bg or c["SURFACE"], width=size // 8 + 1)
        lab.configure(width=0, height=0)
        ph = self._gd_placeholder(size) if _HAVE_PIL else None
        if ph is not None:
            lab.configure(image=ph)
            lab.image = ph
        if url and _HAVE_PIL:
            cache = self.__dict__.setdefault("_gd_img_cache", {})
            key = (url, size, False)

            def show(photo, lab=lab):
                try:
                    if photo is not None and lab.winfo_exists():
                        lab.configure(image=photo)
                        lab.image = photo
                except tk.TclError:
                    pass
            if cache.get(key) is not None:
                show(cache[key])
            else:
                def done(data, key=key):
                    photo = cache.get(key) or (self._gd_make_photo(data, size, False) if data else None)
                    cache[key] = photo
                    show(photo)
                self._gd_run(lambda: self._gd_image_bytes(url), done)
        return lab

    def _mk_exchange_detail(self, event):
        """Click an Exchange row -> what you hand in, one line per item, with pictures."""
        tree = event.widget
        sel = tree.selection()
        r = self._mk_ex_view.get(sel[0]) if sel else None
        if not r:
            return
        import json
        c = self.colors
        body = self._mk_detail_card.body
        for w in body.winfo_children():
            w.destroy()

        def line(parent, url, text, sub="", size=40):
            row = tk.Frame(parent, bg=c["SURFACE"])
            row.pack(fill="x", pady=3)
            self._gd_icon_label(row, url, size).pack(side="left", padx=(0, 12))
            tk.Label(row, text=text, bg=c["SURFACE"], fg=c["FG"], font=("Segoe UI", 11),
                     anchor="w").pack(side="left")
            if sub:
                tk.Label(row, text=sub, bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 9),
                         anchor="w").pack(side="left", padx=(10, 0))

        tk.Label(body, text="YOU GET", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        line(body, gameapi.icon_url(r["id"]), r["name"], r["group"] or "", 48)
        tk.Label(body, text="YOU HAND IN", bg=c["SURFACE"], fg=c["FG_MUTED"],
                 font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", pady=(12, 0))
        if not r["cost_parts"]:
            tk.Label(body, text="Nothing listed for this entry.", bg=c["SURFACE"], fg=c["FG_MUTED"],
                     font=("Segoe UI", 10), anchor="w").pack(fill="x")
        for amount, item, name in r["cost_parts"]:
            line(body, gameapi.icon_url(item) if item else "", f"{amount:,} × {name}",
                 "" if not name.startswith("(currency") else "unknown currency id: see raw below")
        extra = []
        if r["condition"]:
            extra.append(f"Unlock: {r['condition']}")
        raw = {k: v for k, v in r["raw"].items() if k not in ("prop_info", "assemble_info")}
        extra.append("Raw: " + json.dumps(raw)[:500])
        tk.Label(body, text="\n".join(extra), bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 8),
                 anchor="w", justify="left", wraplength=700).pack(fill="x", pady=(12, 0))

    def _mk_render_exchange(self):
        c = self.colors
        body = self._mk_card.body
        for w in body.winfo_children():
            w.destroy()
        all_rows = self._mk_exchange_rows
        if not all_rows:
            self._gd_note("_mk_card", "The Exchange returned no items.")
            return
        q = self._mk_query_var.get().strip().lower()
        rows = [r for r in all_rows if not q or q in r["name"].lower() or q in (r["group"] or "").lower()]
        if not rows:
            tk.Label(body, text="Nothing loaded matches that. Press Load more to fetch more of the list.",
                     bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 10),
                     anchor="w").pack(fill="x")
        else:
            # Columns the shop doesn't fill in (no data at all) are left out.
            cols = [("name", "Item", 170, "w"), ("group", "Category", 90, "w"),
                    ("price", "Hand in", 200, "w")]
            if any(r["recycle"] for r in rows):
                cols.append(("recycle", "Sells back", 80, "e"))
            if any(r["limit"] for r in rows):
                cols.append(("limit", "Limit", 60, "e"))
            if any(r["unlock_level"] or r["condition"] for r in rows):
                cols.append(("lv", "Unlock", 60, "e"))
            tree = self._gd_tree(body, cols, height=min(len(rows), 18), pictures=True)
            for i, r in enumerate(rows):
                vals = {"name": r["name"], "group": r["group"] or "-", "price": r["cost_short"] or "Not sold",
                        "recycle": _money(r["recycle"]), "limit": r["limit"] or "-",
                        "lv": r["unlock_level"] or ("Quest" if r["condition"] else "-")}
                iid = f"r{i}"
                tree.insert("", "end", iid=iid, values=[vals[k[0]] for k in cols],
                            tags=("even" if i % 2 == 0 else "odd",))
                self._gd_attach_image(tree, iid, gameapi.icon_url(r["id"]), 32)
            tree.bind("<<TreeviewSelect>>", self._mk_exchange_detail)
            self._mk_ex_view = {f"r{i}": r for i, r in enumerate(rows)}
            tree.configure(cursor="hand2")
            tree.pack(fill="x")
        if not self._mk_exchange_finished:
            self._pill_button(body, "Load more", self._mk_load_exchange).pack(anchor="w", pady=(10, 0))
        tk.Label(body, text=f"{len(rows):,} of {len(all_rows):,} loaded items shown.",
                 bg=c["SURFACE"], fg=c["FG_MUTED"], font=("Segoe UI", 9),
                 anchor="w").pack(fill="x", pady=(8, 0))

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
        tree = self._gd_tree(body, [("slot", "Slot", 150, "w"), ("name", "Attachment", 330, "w")],
                             height=min(len(res["parts"]), 14), pictures=True)
        for i, p in enumerate(res["parts"]):
            d = p.get("depth", 0)
            slot = ("    " * (d - 1) + "↳ " if d else "") + p["slot"]
            name = p["name"] + ("  (name unknown)" if p["name"].startswith("Item ") else "")
            iid = f"r{i}"
            tree.insert("", "end", iid=iid, values=(slot, name),
                        tags=("even" if i % 2 == 0 else "odd",))
            self._gd_attach_image(tree, iid, p.get("icon"), 32)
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
