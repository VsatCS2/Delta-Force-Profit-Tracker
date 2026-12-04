"""
Game-data endpoints of the Delta Force API, beyond player lookup:

  leaderboard   POST /leaderboard/get
  market        POST /auction/get/all, /auction/get   (auction prices)
  exchange      POST /mall/get                        (Exchange / mall)
  weapon codes  POST /weapon/get/config, /weapon/get/code

All of it goes through delta_force_playerapi._call, so it uses the same
gateway (sign-in, quota, caching) as Player Lookup. Every function returns
plain dicts and NEVER raises: on failure it returns {"error": "<message>"}.

The spec doesn't say a few things (first page number, which rank_board_id to
send, what a prop prefix means), so those are probed once and are easy to
change here. `python delta_force_gameapi.py --probe` prints the raw replies.
"""
import json
import sys
import time

import delta_force_playerapi as papi

# Leaderboards worth offering. Values are the API's RankDataType enum.
# (Fishing boards need an archive id and the activity ones are seasonal,
# so they are left out.)
BOARDS = [
    (1001, "Operations - rank score"),
    (1004, "Operations - Peak score"),
    (1002, "Operations - extracted value"),
    (1003, "Operations - kills"),
    (2001, "Warfare - score"),
    (2002, "Warfare - kills"),
    (2003, "Warfare - capture points"),
    (2004, "Warfare - rescue points"),
    (5001, "Detonation - score"),
]
BOARD_NAMES = dict(BOARDS)

_state = {"first_page": 1}      # learned: some deployments count pages from 0


def _err(msg=None):
    reason = papi._classify_failure() if papi.LAST.get("problem") else "error"
    return {"error": msg or papi._MESSAGES.get(reason) or "The service returned an error."}


def _items():
    import delta_force_core as core
    return core.load_item_catalog()


_names = {}


def _load_names() -> dict:
    """Names for items, weapon slots and maps, from delta_force_names.json
    (built by tools/build_names.py). A delta_force_parts.json in the app-data
    folder ({"123": "Name"}) adds or overrides entries."""
    if _names:
        return _names
    _names.update(items={}, slots={}, maps={})
    try:
        from delta_force_paths import resource_path, APP_DATA_DIR
        base, user = resource_path("delta_force_names.json"), [
            APP_DATA_DIR / "delta_force_parts.json"]
    except Exception:
        return _names
    try:
        data = json.loads(base.read_text(encoding="utf-8"))
        for k in ("items", "slots", "maps"):
            _names[k].update(data.get(k) or {})
    except (OSError, ValueError, AttributeError):
        pass
    for path in user:
        try:
            for k, v in json.loads(path.read_text(encoding="utf-8")).items():
                _names["items"][str(k)] = [str(v), ""] if isinstance(v, str) else v
        except (OSError, ValueError, AttributeError):
            pass
    return _names


# Currencies are items too. Ids not in the name files go here; add more as found
# (or put {"id": "Name"} in delta_force_parts.json in the app-data folder).
CURRENCY_NAMES = {"17020000010": "Alloy", "17020000050": "Wildshore Coin"}


def item_name(prop_id) -> str:
    entry = _load_names()["items"].get(str(prop_id))
    if entry and entry[0]:
        return entry[0]
    if str(prop_id) in CURRENCY_NAMES:
        return CURRENCY_NAMES[str(prop_id)]
    e = _items().get(str(prop_id))
    return (e or {}).get("name") or f"Item {prop_id}"


def item_group(prop_id) -> str:
    entry = _load_names()["items"].get(str(prop_id))
    return (entry[1] if entry and len(entry) > 1 else "") or ""


def slot_name(slot) -> str:
    return _load_names()["slots"].get(str(slot)) or f"Slot {slot}"


def map_name(map_id) -> str:
    return _load_names()["maps"].get(str(map_id)) or ""


def search_items(text: str, limit: int = 25) -> list:
    """Items whose name contains `text` -> [{id, name, grade, group}]. Covers
    the bundled collectible catalog plus every name in delta_force_names.json
    (attachments, gear, ammo, ...)."""
    q = (text or "").strip().lower()
    if len(q) < 2:
        return []
    found = {}
    for pid, e in _items().items():
        name = (e or {}).get("name") or ""
        if q in name.lower():
            found[str(pid)] = {"id": pid, "name": name, "grade": (e or {}).get("grade"),
                               "group": item_group(pid)}
    for pid, entry in _load_names()["items"].items():
        if pid not in found and q in (entry[0] or "").lower():
            found[pid] = {"id": pid, "name": entry[0], "grade": None,
                          "group": entry[1] if len(entry) > 1 else ""}
    out = []
    for r in found.values():
        r["id"] = int(r["id"]) if str(r["id"]).isdigit() else r["id"]
        out.append(r)
    out.sort(key=lambda r: (not r["name"].lower().startswith(q), r["name"].lower()))
    return out[:limit]


# ------------------------------------------------------------------ leaderboard
def level_label(board: int) -> str:
    return "Ops Lv" if 1000 < board < 2000 else "Warfare Lv" if 2000 < board < 3000 else "Level"


def _level(item: dict, board: int) -> int:
    """Operations boards show the Operations level (season_level, max 60);
    Warfare boards show the Warfare level (level, max 50)."""
    if 1000 < board < 2000:
        return papi._i(item.get("season_level"))
    return papi._i(item.get("level"))


# Operations rank tiers (minimum points, name). From the in-game ranked
# tables; below Bronze III (1000) is unknown, so those get no tier.
OPS_TIERS = [(1000, "Bronze III"), (1150, "Bronze II"), (1300, "Bronze I"),
             (1450, "Silver III"), (1600, "Silver II"), (1750, "Silver I"),
             (1900, "Gold IV"), (2100, "Gold III"), (2300, "Gold II"), (2500, "Gold I"),
             (2700, "Platinum IV"), (2900, "Platinum III"), (3100, "Platinum II"),
             (3300, "Platinum I"),
             (3500, "Diamond V"), (3750, "Diamond IV"), (4000, "Diamond III"),
             (4250, "Diamond II"), (4500, "Diamond I"),
             (4750, "Black Hawk V"), (5000, "Black Hawk IV"), (5250, "Black Hawk III"),
             (5500, "Black Hawk II"), (5750, "Black Hawk I"),
             (6000, "DF Pinnacle")]


def rank_info(points) -> dict:
    """Operations rank name and, from 6000 up, the star count (one star per
    50 points, the first at 6000)."""
    points = papi._i(points)
    tier = ""
    for minimum, name in OPS_TIERS:
        if points >= minimum:
            tier = name
    stars = (points - 6000) // 50 + 1 if points >= 6000 else 0
    return {"tier": tier, "stars": stars}


def icon_url(prop_id) -> str:
    return f"https://cdn.th.gl/delta-force/icons/db/item_{int(prop_id)}.webp" if prop_id else ""


_avatars: dict = {}


def _load_avatars() -> dict:
    if _avatars:
        return _avatars
    _avatars.update(base="", ids={})
    try:
        from delta_force_paths import resource_path
        data = json.loads(resource_path("delta_force_avatars.json").read_text(encoding="utf-8"))
        _avatars.update(base=data.get("base") or "", ids=data.get("ids") or {})
    except Exception:
        pass
    return _avatars


def avatar_url(value) -> str:
    """The API's `pic_url` is an avatar ID (e.g. 42010050521), not a link. The
    game's avatar list maps each ID to its picture; we use the 200px version.
    A real link is passed through; an ID we don't know gets no picture."""
    v = str(value or "").strip()
    if v.startswith("//"):
        return "https:" + v
    if v.startswith("http"):
        return v
    av = _load_avatars()
    f = av["ids"].get(v)
    if not f:
        return ""
    return f"{av['base']}{f}"                       # the full-size image_url


def _row(item: dict, rank: int, board: int) -> dict:
    ex = item.get("ex_data") or {}
    score = item.get("score")
    if score in (None, 0) and ex.get("value"):
        score = ex.get("value")
    info = rank_info(score) if board == 1001 else {"tier": "", "stars": 0}
    return {"rank": rank,
            "pic_url": avatar_url(item.get("pic_url") or item.get("logo")),
            "pic_raw": str(item.get("pic_url") or item.get("logo") or ""),
            "tier": info["tier"], "stars": info["stars"],
            "name": item.get("nick_name") or item.get("nick") or "(hidden)",
            "player_id": papi._i(item.get("player_id")),
            "score": papi._i(score),
            "level": _level(item, board),
            "hidden": bool(item.get("is_privacy"))}


def leaderboard(board: int = 1001, page: int = 1, page_size: int = 20) -> dict:
    """One page of a leaderboard -> {rows, page, pages, self_rank} or {error}."""
    base = _state["first_page"]
    d = None
    for attempt in range(2):
        d = papi._call("/leaderboard/get", {
            "rank_data_type": int(board), "rank_board_id": 0, "adcode": 0,
            "plat_type": 0, "page_num": base + page - 1, "page_size": int(page_size)})
        if d is None:
            return _err()
        if d.get("list") or page != 1 or base == 0:
            break
        base = 0                                    # empty first page: try 0-based
        _state["first_page"] = 0
    items = d.get("list") or []
    got = papi._i(d.get("page_num"), base + page - 1)
    start = (got - _state["first_page"]) * papi._i(d.get("page_size"), page_size)
    rows = [_row(it, start + i + 1, board) for i, it in enumerate(items)]
    # page_max is returned as-is: the spec doesn't say whether it is a count
    # or the last index, so the UI doesn't print a total.
    return {"rows": rows, "page": got - _state["first_page"] + 1,
            "pages": papi._i(d.get("page_max")),
            "self_rank": papi._i(d.get("self_rank_no"))}


# ----------------------------------------------------------------------- market
def _tax_percent(d: dict) -> float:
    cfg = (d.get("tax_cfg") or [None])[0] or {}
    if cfg.get("percent"):
        return float(cfg["percent"])
    if cfg.get("tax_rate_ten_thousand"):
        return cfg["tax_rate_ten_thousand"] / 100.0
    return 0.0


def market(prop_ids: list) -> dict:
    """Lowest auction price, listing count, average and guide price for up to
    ~40 items -> {rows, tax_percent} or {error}. One request."""
    ids = [int(i) for i in prop_ids][:40]
    if not ids:
        return {"rows": [], "tax_percent": 0.0}
    d = papi._call("/auction/get/all", {"prop_ids": ids, "with_nums": True})
    if d is None:
        return _err()
    rows = []
    for t in d.get("type_lists") or []:
        pid = papi._i(t.get("prop_id"))
        rows.append({"id": pid, "name": item_name(pid),
                     "lowest": papi._i(t.get("min_price")),
                     "listed": papi._i(t.get("cur_num")),
                     "average": papi._i(t.get("average_price")),
                     "guide": papi._i(t.get("guide_price"))})
    seen = {r["id"] for r in rows}
    for pid in ids:                    # asked for but no listing came back
        if pid not in seen:
            rows.append({"id": pid, "name": item_name(pid), "lowest": 0,
                         "listed": 0, "average": 0, "guide": 0})
    return {"rows": rows, "tax_percent": _tax_percent(d)}


def listings(prop_id: int, limit: int = 12) -> dict:
    """The cheapest individual listings for one item -> {rows} or {error}.
    The endpoint wants the item inside an `info` object (a bare prop_id comes
    back as AuctionPropDescNotFound), so it is sent both ways, and the batch
    endpoint is the fallback."""
    pid = int(prop_id)
    info = {"prop_id": pid, "limit": 20, "skip": 0}
    d = papi._call("/auction/get", {"prop_id": pid, "info": info})
    if d is None and "NotFound" in str(papi.LAST.get("problem") or ""):
        d = papi._call("/auction/get/many", {"infos": [info], "prop_ids": [pid]})
    if d is None:
        if "NotFound" in str(papi.LAST.get("problem") or ""):
            return {"error": "The auction has no entry for this item (it may not be tradable)."}
        return _err()
    rows = []
    # /auction/get -> sale_list_infos[]; /auction/get/many -> sale_lists[] (the same info objects)
    for info_ in (d.get("sale_list_infos") or d.get("sale_lists") or []):
        for s in info_.get("sale_lists") or []:
            prop = s.get("prop") or {}
            rows.append({"price": papi._i(s.get("price")),
                         "qty": papi._i(s.get("selling_num") or prop.get("num"), 1),
                         "durability": papi._i((prop.get("durability_lvl"))),
                         "health": papi._i(prop.get("health")),
                         "health_max": papi._i(prop.get("health_max"))})
    rows.sort(key=lambda r: r["price"])
    return {"rows": rows[:limit]}


# --------------------------------------------------------------------- exchange
ITEM_ID_MIN = 1_000_000          # real item ids are 8+ digits; smaller numbers are currency codes


def _cost_parts(m: dict) -> list:
    """What an Exchange entry costs. It is mostly a barter: `prices` lists the
    items to hand in (each entry's item id is in `gid` or, in a lot of
    entries, in `money_type`) and `price` is how many. Fish entries are paid
    from `fish_costs` in Wildshore Coins. Returns [(amount, item_id, label)]."""
    parts = []
    for key, fallback in (("prices", ""), ("fish_costs", "Wildshore Coin")):
        for p in m.get(key) or []:
            amount = papi._i(p.get("price"))
            gid, mt = papi._i(p.get("gid")), papi._i(p.get("money_type"))
            item = gid or (mt if mt >= ITEM_ID_MIN else 0)
            if item:
                name = item_name(item)
                if fallback and name.startswith("Item "):
                    name = fallback
                parts.append((amount, item, name))
            elif amount:
                label = fallback or ("Alloy" if mt == 0 else f"(currency {mt})")
                parts.append((amount, 0, label))
    ex_id, ex_n = papi._i(m.get("exchange_id")), papi._i(m.get("exchange_num"))
    if ex_id and not any(i == ex_id for _a, i, _n in parts):
        parts.append((ex_n or 1, ex_id, item_name(ex_id)))
    return parts


def _first_price(m: dict):
    """(credits, other): credits only when the shop charges plain money."""
    parts = _cost_parts(m)
    credits = next((a for a, i, n in parts if not i and n == "Alloy"), 0)
    return credits, [p for p in parts if p[1]]


def _price_text(m: dict) -> str:
    """'1 x Item A + 2 x Item B' for a barter; '12,058' for plain credits;
    '' when nothing is listed."""
    out = []
    for amount, item, name in _cost_parts(m):
        out.append(f"{amount:,}" if name == "Alloy" and not item
                   else f"{amount:,} x {name}")
    return " + ".join(out)


def _price_short(m: dict) -> str:
    """One compact line for the table: currency amounts plus a count of the
    other items to hand in ('100,000 Tekniq Alloy + 1 item'); click a row for the list."""
    cur, items = [], 0
    for amount, item, name in _cost_parts(m):
        if not item and name == "Alloy":
            cur.append(f"{amount:,}")
        elif str(item) in CURRENCY_NAMES or name == "Wildshore Coin":
            cur.append(f"{amount:,} {name}")
        else:
            items += 1
    if items:
        cur.append(f"{items} item{'s' if items != 1 else ''}")
    return " + ".join(cur)


def exchange(start: int = 0, count: int = 40) -> dict:
    """Exchange (mall) entries with current reference prices ->
    {rows, finished, next_start} or {error}."""
    d = papi._call("/mall/get", {"start_index": int(start), "get_num": int(count)})
    if d is None:
        return _err()
    rows = []
    for m in d.get("buy_props") or []:
        prop = m.get("prop_info") or {}
        pid = papi._i(prop.get("id"))
        rows.append({"id": pid, "name": item_name(pid), "group": item_group(pid),
                     "price": _first_price(m)[0], "cost": _price_text(m), "raw": m,
                     "cost_parts": _cost_parts(m), "cost_short": _price_short(m),
                     "condition": str(m.get("unlock_condition") or ""),
                     "recycle": papi._i(m.get("mall_recycle_price")),
                     "for_sale": bool(m.get("for_sale", True)),
                     "limit": papi._i(m.get("purchase_limit") or m.get("limit_num")),
                     "unlock_level": papi._i(m.get("unlock_lv"))})
    return {"rows": rows, "finished": bool(d.get("is_finish")),
            "next_start": int(start) + len(rows)}


# ---------------------------------------------------------------------- weapons
def _component_rows(prop: dict, depth: int = 0) -> list:
    """Every attachment on a weapon, each followed by the attachments it
    carries itself (a scope with a mount, a magazine with ammo...).
    `depth` marks the nested ones."""
    groups = []
    for c in prop.get("components") or []:
        data = c.get("prop_data") or {}
        pid = papi._i(data.get("id"))
        group = []
        if pid:
            group.append({"slot": slot_name(c.get("slot")), "slot_no": papi._i(c.get("slot")),
                          "id": pid, "name": item_name(pid), "depth": depth,
                          "icon": icon_url(pid)})
        if depth < 4:
            group += _component_rows(data, depth + 1)
        if group:
            groups.append((papi._i(c.get("slot")), group))
    if depth == 0:
        groups.sort(key=lambda g: g[0])
    return [r for _, g in groups for r in g]


def _extra_weapon_rows(prop: dict) -> list:
    """Ammo, skin and charm, which are stored beside the attachment list."""
    w = prop.get("weapon") or {}
    rows = []
    bullets = papi._i((w.get("load_bullets") or {}).get("id"))
    for label, pid in (("Ammo", bullets), ("Skin", papi._i(w.get("skin_id"))),
                       ("Charm", papi._i(w.get("pendant_id")))):
        if pid:
            rows.append({"slot": label, "id": pid, "name": item_name(pid), "depth": 0,
                         "icon": icon_url(pid)})
    return rows


def weapon_from_code(code: str) -> dict:
    """Decode a weapon share code -> {weapon, weapon_id, style, parts} or {error}."""
    code = (code or "").strip()
    if not code:
        return {"error": "Paste a weapon share code first."}
    d = papi._call("/weapon/get/config", {"sharing_code": code})
    if d is None:
        reason = papi._classify_failure() if papi.LAST.get("problem") else ""
        if reason in ("not_found", "error", ""):
            return {"error": "That code wasn't recognised."}
        return _err()
    prop = d.get("prop") or {}
    pid = papi._i(prop.get("id"))
    if not pid:
        return {"error": "That code wasn't recognised."}
    return {"weapon": item_name(pid), "weapon_id": pid,
            "style": d.get("style_label") or "",
            "parts": _component_rows(prop) + _extra_weapon_rows(prop),
            "raw": prop}


def code_from_weapon(prop: dict, name: str = "", mode: str = "sol",
                     mode_type: int = 0, style_label: str = "") -> dict:
    """Create a share code from a weapon config (as returned in
    weapon_from_code()["raw"]) -> {code} or {error}. No UI uses this yet."""
    d = papi._call("/weapon/get/code", {
        "prop": prop, "name": name, "mode": mode, "mode_type": mode_type,
        "style_label": style_label, "weapon_shelf_player": 0})
    if d is None:
        return _err()
    return {"code": d.get("sharing_code") or ""}


# ------------------------------------------------------------------------ probe
def _probe():
    if not papi.is_configured():
        print("Not configured: set PLAYERAPI_PROXY_URL (+sign in) or PLAYERAPI_URL + PLAYERAPI_SECRET")
        return 1
    for label, fn in (("leaderboard", lambda: leaderboard(1001, 1, 5)),
                      ("market", lambda: market([15010010004])),
                      ("exchange", lambda: exchange(0, 5))):
        t = time.time()
        r = fn()
        print(f"{label:12s} {time.time()-t:5.2f}s ->", json.dumps(r, indent=1)[:900])
    return 0


if __name__ == "__main__":
    sys.exit(_probe() if "--probe" in sys.argv else 0)
