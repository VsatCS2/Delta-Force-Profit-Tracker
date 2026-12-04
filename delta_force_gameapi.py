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


def item_name(prop_id) -> str:
    entry = _load_names()["items"].get(str(prop_id))
    if entry and entry[0]:
        return entry[0]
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


def _row(item: dict, rank: int, board: int) -> dict:
    ex = item.get("ex_data") or {}
    score = item.get("score")
    if score in (None, 0) and ex.get("value"):
        score = ex.get("value")
    return {"rank": rank,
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
    """The cheapest individual listings for one item -> {rows} or {error}."""
    d = papi._call("/auction/get", {"prop_id": int(prop_id)})
    if d is None:
        return _err()
    rows = []
    for info in d.get("sale_list_infos") or []:
        for s in info.get("sale_lists") or []:
            prop = s.get("prop") or {}
            rows.append({"price": papi._i(s.get("price")),
                         "qty": papi._i(s.get("selling_num") or prop.get("num"), 1),
                         "durability": papi._i((prop.get("durability_lvl"))),
                         "health": papi._i(prop.get("health")),
                         "health_max": papi._i(prop.get("health_max"))})
    rows.sort(key=lambda r: r["price"])
    return {"rows": rows[:limit]}


# --------------------------------------------------------------------- exchange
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
        prices = [(papi._i(p.get("price")), papi._i(p.get("money_type")))
                  for p in (m.get("prices") or [])]
        rows.append({"id": pid, "name": item_name(pid),
                     "price": prices[0][0] if prices else 0,
                     "recycle": papi._i(m.get("mall_recycle_price")),
                     "for_sale": bool(m.get("for_sale", True)),
                     "limit": papi._i(m.get("purchase_limit") or m.get("limit_num")),
                     "unlock_level": papi._i(m.get("unlock_lv"))})
    return {"rows": rows, "finished": bool(d.get("is_finish")),
            "next_start": int(start) + len(rows)}


# ---------------------------------------------------------------------- weapons
def _component_rows(prop: dict, depth: int = 0) -> list:
    """Every attachment on a weapon. Attachments can carry their own
    attachments (a scope with a mount, a magazine with ammo...), so this
    walks the whole tree; `depth` indents the nested ones."""
    rows = []
    for c in prop.get("components") or []:
        data = c.get("prop_data") or {}
        pid = papi._i(data.get("id"))
        if pid:
            rows.append({"slot": slot_name(c.get("slot")), "slot_no": papi._i(c.get("slot")),
                         "id": pid, "name": item_name(pid), "depth": depth})
        if depth < 4:
            rows += _component_rows(data, depth + 1)
    if depth == 0:
        rows.sort(key=lambda r: (r["depth"], r["slot_no"]))
    return rows


def _extra_weapon_rows(prop: dict) -> list:
    """Ammo, skin and charm, which are stored beside the attachment list."""
    w = prop.get("weapon") or {}
    rows = []
    bullets = papi._i((w.get("load_bullets") or {}).get("id"))
    for label, pid in (("Ammo", bullets), ("Skin", papi._i(w.get("skin_id"))),
                       ("Charm", papi._i(w.get("pendant_id")))):
        if pid:
            rows.append({"slot": label, "id": pid, "name": item_name(pid), "depth": 0})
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
