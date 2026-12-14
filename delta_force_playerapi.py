"""
Player lookup backend for the private Delta Force API (x-secret header).

Drop-in replacement for the player half of delta_force_thirdparty: same
function name, same return shape, so the overlay and the Player Lookup page
need no changes.  Two transports, chosen by delta_force_config.py:

  PLAYERAPI_PROXY_URL  -> calls YOUR server (playerapi_proxy.py); the secret
                          lives only on that server.   <-- use this for any
                          build you give to other people
  PLAYERAPI_URL + PLAYERAPI_SECRET -> calls the API directly (local dev only;
                          a secret inside a distributed app can be extracted).
                          Use https://delta-force-api.p.rapidapi.com with your
                          RapidAPI key as the secret.
  PLAYERAPI_DETAIL = False  skips the 3rd (season-detail) call: 1/3 fewer paid
                          requests per lookup, but Scores/Revives/Pickups show 0

Never raises from search_player(): returns None on any failure, exactly like
the module it replaces.

Probe (shows the raw API responses so field mapping can be verified):
    python delta_force_playerapi.py --probe SomeNickname
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from urllib.parse import urlparse

import requests

try:
    import delta_force_config as _cfg
except ImportError:
    _cfg = None


def _c(name, default=""):
    return os.environ.get(name) or getattr(_cfg, name, default) or default


def _url(value):
    """Trim an address from the config and add https:// if it was left off."""
    u = (value or "").strip().rstrip("/")
    if u and "://" not in u:
        u = ("http://" if u.startswith(("localhost", "127.")) else "https://") + u
    return u


API_URL = _url(_c("PLAYERAPI_URL"))
API_SECRET = _c("PLAYERAPI_SECRET")
PROXY_URL = _url(_c("PLAYERAPI_PROXY_URL"))
PROXY_TOKEN = _c("PLAYERAPI_PROXY_TOKEN")

_DETAIL = str(_c("PLAYERAPI_DETAIL", "1")).lower() not in ("0", "false", "no", "")
# Optional rank names. The API only returns rank POINTS, not a tier name, so
# names have to come from a table: put RANK_TIERS in delta_force_config.py as
# [(0, "Bronze"), (2000, "Silver"), ...] (minimum points for each tier).
RANK_TIERS = sorted((int(p), str(n)) for p, n in (getattr(_cfg, "RANK_TIERS", []) or []))


def rank_tier(points):
    name = ""
    for minimum, label in RANK_TIERS:
        if points >= minimum:
            name = label
    return name


# Accounts: when set, every proxy call carries the signed-in user's token
# (see delta_force_accounts.py). None -> the old shared client-token behaviour.
_AUTH_PROVIDER = None
_QUOTA_LISTENER = None


def set_auth_provider(fn):
    """fn() -> access token string, or None when signed out."""
    global _AUTH_PROVIDER
    _AUTH_PROVIDER = fn


def set_quota_listener(fn):
    """fn(used, limit) is called with the server's usage numbers after a lookup."""
    global _QUOTA_LISTENER
    _QUOTA_LISTENER = fn


_TIMEOUT = (3, 8)
# Results are cached in memory AND on disk (survives restarts). Every
# uncached lookup costs paid upstream requests, and player stats only change
# per match, so a long-ish TTL is the right trade.
_CACHE_TTL = int(_c("PLAYERAPI_CACHE_SECONDS", "1800"))
_cache = {}
_disk_loaded = False
FAILURE = {"reason": ""}   # why the last search_player() returned None
LAST = {}          # last transport result, for --probe diagnostics (never has secrets)
_session = requests.Session()
_session.headers["User-Agent"] = "DFTracker/1.0"


def is_configured() -> bool:
    return bool(PROXY_URL or (API_URL and API_SECRET))


def auto_warmup_enabled() -> bool:
    """The app looks up the signed-in user's own extended stats at launch.
    That spends paid requests for every user on every launch - turn it off
    (PLAYERAPI_AUTO_WARMUP = False) while the request quota is small."""
    explicit = str(_c("PLAYERAPI_AUTO_WARMUP", "")).strip().lower()
    if explicit:
        return explicit not in ("0", "false", "no")
    # Not set: with accounts on, a launch-time lookup (about 3 requests) would
    # eat into every user's daily budget, so it is off unless you turn it on.
    return not _c("ACCOUNTS_GATEWAY_URL", "")


# ------------------------------------------------------------ disk cache
def _cache_path():
    try:
        from delta_force_paths import APP_DATA_DIR
        return APP_DATA_DIR / "playerapi_cache.json"
    except Exception:
        return None


def _load_disk_cache():
    global _disk_loaded
    if _disk_loaded:
        return
    _disk_loaded = True
    path = _cache_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
    except Exception:
        return
    now = time.time()
    for key, (ts, result) in (raw or {}).items():
        if now - ts < _CACHE_TTL and isinstance(result, dict):
            _cache.setdefault(key, (ts, result))


def _save_disk_cache():
    path = _cache_path()
    if not path:
        return
    now = time.time()
    fresh = {k: [ts, r] for k, (ts, r) in _cache.items() if now - ts < _CACHE_TTL}
    if len(fresh) > 200:                       # keep the newest 200
        fresh = dict(sorted(fresh.items(), key=lambda kv: kv[1][0])[-200:])
    try:
        path.write_text(json.dumps(fresh), encoding="utf-8")
    except Exception:
        pass                                   # a cache must never break a lookup


# --------------------------------------------------------- failure reasons
def _gateway_error():
    """(error_code, body) from the last response, if it was the gateway's JSON."""
    try:
        body = json.loads(LAST.get("body") or "{}")
        return (body.get("error") or ""), (body if isinstance(body, dict) else {})
    except (ValueError, TypeError, AttributeError):
        return "", {}


def _classify_failure() -> str:
    """Map the last transport problem to a reason the UI can explain."""
    problem = LAST.get("problem") or ""
    if not problem:
        return "not_found"
    http = LAST.get("http")
    upstream = 0
    err, body = _gateway_error()
    # The accounts gateway talks about the USER's situation; handle that before
    # the generic "upstream" cases below.
    if err in ("sign_in_required", "invalid_token", "token_expired"):
        return "signin"
    if err == "feature_locked":
        return "disabled" if body.get("disabled") else "locked"
    if err == "banned":
        return "banned"
    if err == "quota":
        return "quota_daily"
    if err == "rate_limited":
        return "rate"
    if err == "service_busy":
        return "busy"
    try:                                       # proxy wraps upstream errors in a 502
        upstream = int(body.get("status") or 0)
    except (ValueError, TypeError, AttributeError):
        pass
    if http == 429 or upstream == 429:
        return "quota"
    if http in (401, 403) or upstream in (401, 403):
        return "auth"
    if problem.startswith("network error"):
        return "unreachable"
    return "error"


_MESSAGES = {
    "signin": "Sign in to your DF Tracker account (Settings, Account) to look up players.",
    "locked": "Player lookup is part of Pro.",
    "disabled": "Player lookup is temporarily unavailable.",
    "banned": "This account has been suspended.",
    "quota_daily": "You've reached today's lookup limit. It resets at midnight UTC.",
    "rate": "You're searching too fast. Try again in a minute.",
    "busy": "Lookups are busy right now. Try again later.",
    "quota": "Lookup limit reached for now - try again in a while.",
    "auth": "The player service rejected the request (API key problem).",
    "unreachable": "Couldn't reach the player service. Check your connection.",
    "error": "The player service returned an error - try again in a moment.",
    "no_stats": "Found the player, but no stats are available for them.",
}


def _error_detail() -> str:
    """Short technical hint for an upstream error, e.g. 'upstream 422: ...'."""
    err, body = _gateway_error()
    status, detail = body.get("status"), str(body.get("detail") or "")[:120]
    if status:
        return f"upstream {status}" + (f": {detail}" if detail else "")
    if LAST.get("http") and LAST.get("problem"):
        return f"{LAST.get('path', '')} {LAST['problem']}".strip()
    return ""


def failure_message(name: str) -> str:
    """Human-readable reason for the last failed search_player(name)."""
    reason = FAILURE.get("reason") or "not_found"
    if reason == "locked":
        _, body = _gateway_error()
        return f"Player lookup is part of {str(body.get('min_tier') or 'pro').title()}."
    msg = _MESSAGES.get(reason, f'No player found for "{name}".')
    if reason == "error":
        detail = _error_detail()
        if detail:
            msg += f" ({detail})"
    return msg


def failure_reason() -> str:
    return FAILURE.get("reason") or ""


# ----------------------------------------------------------------- transport
def auth_headers(base_url: str, secret: str) -> dict:
    host = urlparse(base_url).netloc
    if host.endswith("rapidapi.com"):
        return {"x-rapidapi-key": secret, "x-rapidapi-host": host}
    return {"x-secret": secret}


def _call(path: str, body: dict, arg=None):
    """POST one whitelisted endpoint (or GET it, when `arg` is given: the
    id2uid / uid2id converters take the number in the URL). Parsed JSON dict,
    or None on failure."""
    try:
        if PROXY_URL:
            headers = {}
            if _AUTH_PROVIDER is not None:
                token = _AUTH_PROVIDER()
                if not token:                  # signed out: don't waste a round trip
                    LAST.update(path=path, via="proxy", http=401,
                                body='{"error":"sign_in_required"}', problem="HTTP 401")
                    return None
                headers["Authorization"] = f"Bearer {token}"
            elif PROXY_TOKEN:
                headers["x-client-token"] = PROXY_TOKEN
            payload = {"path": path, "body": body}
            if arg is not None:
                payload["arg"] = str(arg)
            r = _session.post(f"{PROXY_URL}/v1/call", headers=headers,
                              json=payload, timeout=_TIMEOUT)
        elif API_URL and API_SECRET:
            if arg is not None:
                r = _session.get(f"{API_URL}{path}/{arg}",
                                 headers=auth_headers(API_URL, API_SECRET),
                                 timeout=_TIMEOUT)
            else:
                r = _session.post(f"{API_URL}{path}", json=body,
                                  headers=auth_headers(API_URL, API_SECRET),
                                  timeout=_TIMEOUT)
        else:
            LAST.update(path=path, problem="not configured")
            return None
        LAST.update(path=path, via="proxy" if PROXY_URL else "direct",
                    http=r.status_code, body=r.text[:600], problem=None)
        if r.status_code != 200:
            LAST["problem"] = f"HTTP {r.status_code}"
            return None
        data = r.json()
        used = r.headers.get("X-DF-Quota-Used")
        if used is not None and _QUOTA_LISTENER:
            try:
                lim = r.headers.get("X-DF-Quota-Limit")
                _QUOTA_LISTENER(int(used), int(lim) if lim else None)
            except (ValueError, TypeError):
                pass
        if isinstance(data, dict) and data.get("result", 0) not in (0, None):
            LAST["problem"] = f"API error code result={data.get('result')}"
            return None          # API-level error code (Err enum), e.g. not found
        return data
    except requests.exceptions.RequestException as e:
        LAST.update(path=path, problem=f"network error: {type(e).__name__}")
        return None
    except ValueError:
        LAST["problem"] = "response was not JSON"
        return None


# ------------------------------------------------------------------- helpers
def _i(v, d=0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def _f(v, d=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _ratio(a, b) -> float:
    return (a / b) if b else 0.0


def _iso(ts) -> str:
    ts = _i(ts)
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# Career SOL totals. mode is tried empty first, then the SOL values from the
# API's enums (WorldGameMode=1 / SOLGameRule=4), because the spec doesn't say
# which one the server expects.
_SOL_MODES = ({}, {"game_mode": 1, "game_rule": 4})


def _career(pid: int):
    for mode in _SOL_MODES:
        d = _call("/player/get/season",
                  {"player_id": pid, "is_career": True, "mode": mode})
        if d and (d.get("sol_data") or {}).get("total_fight"):
            return d
    return None


def _season_detail(pid: int):
    for mode in _SOL_MODES:
        d = _call("/player/get/stats",
                  {"player_id": pid, "season_no": 0, "is_rank": False,
                   "mode": mode})
        if d and d.get("sol_data"):
            return d
    return None


# ------------------------------------------------------------------- mapping
def _radar_scores(dsol: dict) -> dict:
    """Five category scores. Real responses carry season_avg_radar_dims as
    [{dim, score}, ...]; the spec also lists a named season_avg_radar object.
    Assumed dim order (matches the old gateway's field order):
    1 combat, 2 survival, 3 coop, 4 search, 5 wealth.  VERIFY in-game."""
    named = dsol.get("season_avg_radar") or {}
    if named:
        return {"combat": _i(named.get("fight")), "survival": _i(named.get("survive")),
                "coop": _i(named.get("team")), "search": _i(named.get("search")),
                "wealth": _i(named.get("wealth"))}
    by_dim = {_i(d.get("dim")): _i(d.get("score"))
              for d in (dsol.get("season_avg_radar_dims") or [])}
    return {"combat": by_dim.get(1, 0), "survival": by_dim.get(2, 0),
            "coop": by_dim.get(3, 0), "search": by_dim.get(4, 0),
            "wealth": by_dim.get(5, 0)}


def _extra_stats(info: dict, career: dict, detail: dict) -> dict:
    """Everything else the two stat calls already return (no extra requests):
    Peak mode, Warfare (MP) totals, Raid, recent radar, other rank scores.
    Sections with no data are left out, so the UI shows only what exists."""
    info, career, detail = info or {}, career or {}, detail or {}
    sol, dsol = career.get("sol_data") or {}, detail.get("sol_data") or {}
    mp = {**(career.get("mp_data") or {}), **(detail.get("mp_data") or {})}
    raid = career.get("raid_data") or {}
    out = {}

    def keep(name, mapping):
        mapping = {k: v for k, v in mapping.items() if v not in (None, "", 0, 0.0)}
        if mapping:
            out[name] = mapping

    keep("overall", {
        "avg_survival_seconds": _i(career.get("avg_survival_time")),
        "max_escape_streak": _i(career.get("max_escape_streak")),
        "gave_up": _i(sol.get("total_giveup")),
        "missed_matches": _i(sol.get("total_miss")),
        "rank_seasons_played": _i(sol.get("rank_max_season_no") or dsol.get("rank_max_season_no")),
    })
    if dsol.get("peak_attended") or _i(dsol.get("peak_score")) or _i(info.get("peak_rank_score")):
        keep("peak", {
            "score": _i(dsol.get("peak_score") or info.get("peak_rank_score")),
            "score_max": _i(dsol.get("peak_score_max")),
            "matches": _i(dsol.get("peak_settled_fight")),
            "top3": _i(dsol.get("peak_top3_cnt")),
            "champion": _i(dsol.get("peak_champion_cnt")),
        })
    fights = _i(mp.get("total_fight"))
    if fights or _i(info.get("mp_rank_score")):
        wins = _i(mp.get("total_win"))
        keep("warfare", {
            "matches": fights, "wins": wins, "win_rate": _ratio(wins, fights),
            "kills": _i(mp.get("total_kill")), "deaths": _i(mp.get("total_killed")),
            "kd": _ratio(_i(mp.get("total_kill")), max(_i(mp.get("total_killed")), 1)),
            "headshot_kills": _i(mp.get("total_kill_head")),
            "assists": _i(mp.get("total_help")), "mvp": _i(mp.get("total_mvp")),
            "score": _i(mp.get("total_score")), "quit": _i(mp.get("total_quit")),
            "capture_points": _i(mp.get("total_capture_point")),
            "vehicle_kills": _i(mp.get("total_vehicle_kill")),
            "vehicles_destroyed": _i(mp.get("total_vehicle_destroyed")),
            "vehicle_damage": _i(mp.get("total_damage_to_vehicle")),
            "rank_score": _i(mp.get("rank_score") or info.get("mp_rank_score")),
            "rank_score_max": _i(mp.get("rank_score_max")),
            "commander_score": _i(mp.get("commander_score") or info.get("mp_commander_rank_score")),
            "hit_rate": _ratio(_i(mp.get("total_shoot_hit")), _i(mp.get("total_shoot"))),
            "play_time_seconds": _i(mp.get("total_game_time")),
        })
    if _i(raid.get("total_fight")):
        keep("raid", {
            "runs": _i(raid.get("total_fight")), "clears": _i(raid.get("total_pass")),
            "perfect_clears": _i(raid.get("total_pass_perfect")),
            "hell_first_clear": _iso(raid.get("hell_mode_1st_pass")),
            "hell_fastest_seconds": _i(raid.get("hell_mode_fastest_pass")),
        })
    recent = dsol.get("recent_avg_radar") or {}
    if recent and not dsol.get("recent_not_enough"):
        keep("recent_scores", {"combat": _i(recent.get("fight")),
                               "survival": _i(recent.get("survive")),
                               "coop": _i(recent.get("team")),
                               "search": _i(recent.get("search")),
                               "wealth": _i(recent.get("wealth"))})
    keep("account", {
        "platform": PLATFORMS.get(_i(info.get("plat")), ""),
        "vip_level": _i(info.get("vip_lvl")), "svip_level": _i(info.get("svip_lvl")),
        "monthcard_level": _i(info.get("monthcard_level")),
        "blast_pc_score": _i(info.get("blast_rank_score_pc")),
        "blast_mobile_score": _i(info.get("blast_rank_score_mobile")),
        "last_login": _iso(info.get("login_time")),
    })
    return out


PLATFORMS = {100: "iOS", 101: "Android", 102: "PC", 103: "Web", 104: "Linux",
             105: "Windows", 106: "Switch", 107: "Mac", 108: "PlayStation",
             109: "Xbox", 112: "Harmony"}


# ------------------------------------------------- id converters, extra calls
def to_searchable_id(uid) -> str:
    """User-facing "WW UID" -> the internal player id that /player/search
    accepts (via search_player_id_str). /uid2id returns {"id": ...}.

    Do NOT use /id2uid here: it returns a region-prefixed uid that
    /player/search rejects."""
    d = _call("/uid2id", {}, arg=str(uid).strip())
    return str((d or {}).get("id") or "")


def to_friendly_uid(player_id) -> str:
    """Internal player id -> the user-facing "WW UID" the player shares (the
    number you would type to look them up). /id2uid returns {"uid": ...}."""
    d = _call("/id2uid", {}, arg=str(player_id).strip())
    return str((d or {}).get("uid") or "")


_extras_cache = {}


def get_extras(player_id, use_cache=True) -> dict:
    """On-demand extra details (3 requests, so only when the user asks):
    friendly UID, account profile, live status. Never raises; always returns a
    dict, with "error" set when nothing could be loaded."""
    pid = _i(player_id)
    hit = _extras_cache.get(pid)
    if use_cache and hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_id = pool.submit(to_friendly_uid, pid)
        f_prof = pool.submit(_call, "/player/get/profile",
                             {"player_id": pid, "client_flag": 0})
        f_stat = pool.submit(_call, "/player/get/status", {"player_id": [pid]})
        uid, prof, stat = f_id.result(), f_prof.result(), f_stat.result()
    out = {"friendly_id": uid}
    if prof:
        out["profile"] = {
            "account_level": _i(prof.get("account_level") or prof.get("level")),
            "fishing_level": _i(prof.get("fishing_level")),
            "blast_level": _i(prof.get("blast_level")),
            "praised": _i(prof.get("praised_num")),
            "platform": PLATFORMS.get(_i(prof.get("plat_id")), ""),
            "registered": _iso(prof.get("register_time")),
            "cross_play": bool(prof.get("can_cross_plat_play")),
            "return_user": bool(prof.get("return_user_tag")),
        }
    infos = (stat or {}).get("player_info") or []
    if infos:
        st = infos[0]
        mi = st.get("mode_info") or {}
        out["status"] = {"state": _i(st.get("state")),
                         "online": bool(_i(st.get("state")) or _i(st.get("fighting_time"))
                                        or _i(mi.get("game_mode")) or _i(mi.get("map_id"))),
                         "invisible": bool(st.get("invisible")),
                         "in_settlement": bool(st.get("in_settlement")),
                         "party_size": _i(st.get("member_num")),
                         "game_mode": _i(mi.get("game_mode")),
                         "game_rule": _i(mi.get("game_rule")),
                         "map_id": _i(mi.get("map_id")),
                         "since": _i(st.get("fighting_time")),   # unix time of the status change
                         "raw_state": _i(st.get("state"))}
    if not (uid or prof or infos):
        out["error"] = _MESSAGES.get(_classify_failure()) or "Couldn't load extra details."
    else:
        _extras_cache[pid] = (time.time(), out)
    return out


def build_result(info: dict, career: dict, detail: dict) -> dict:
    """Map API payloads onto the dict shape the UI already consumes.
    Every key the UI indexes is always present (0 when the API lacks it).
    The career call has stash + quit counts; the season-detail call has
    bullets/knocks/revives/pickups/radar - each field is read from whichever
    response carries it."""
    info, career, detail = info or {}, career or {}, detail or {}
    sol = career.get("sol_data") or {}
    dsol = detail.get("sol_data") or {}

    def pick(key):                      # career first, season detail as fallback
        return sol.get(key) if sol.get(key) not in (None, "") else dsol.get(key)

    fights = _i(pick("total_fight") or career.get("total_fight"))
    escaped = _i(pick("total_escape") or career.get("total_escaped"))
    kills = _i(pick("total_kill"))
    deaths = _i(pick("total_killed"))
    shoot = _i(pick("total_shoot"))
    hit = _i(pick("total_shoot_hit"))
    knocks = _i(pick("total_shoot_down"))
    head = _i(pick("total_shoot_head_down"))
    scores = _radar_scores(dsol)

    stats = {}
    if sol or dsol:
        stats = {
            "matches_played": fights,
            "matches_extracted": escaped,
            "matches_lost": deaths,
            "matches_quit": _i(pick("total_quit")),
            "extraction_rate": _ratio(escaped, fights),
            "kd_ratio": _f(career.get("kd")) or _ratio(kills, max(deaths, 1)),
            "total_kills": kills,
            "total_deaths": deaths,
            "kd_ratio_easy": _ratio(_i(pick("kill_low_stakes")),
                                    max(_i(pick("killed_low_stakes")), 1)),
            "kd_ratio_medium": _ratio(_i(pick("kill_med_stakes")),
                                      max(_i(pick("killed_med_stakes")), 1)),
            "kd_ratio_hard": _ratio(_i(pick("kill_high_stakes")),
                                    max(_i(pick("killed_high_stakes")), 1)),
            "kills_easy": _i(pick("kill_low_stakes")),
            "kills_medium": _i(pick("kill_med_stakes")),
            "kills_hard": _i(pick("kill_high_stakes")),
            "deaths_easy": _i(pick("killed_low_stakes")),
            "deaths_medium": _i(pick("killed_med_stakes")),
            "deaths_hard": _i(pick("killed_high_stakes")),
            "bullets_discharged": shoot,
            "bullets_hit": hit,
            "bullets_missed": max(shoot - hit, 0),
            "bullet_hit_rate": _ratio(hit, shoot),
            "bullets_per_knock": _ratio(shoot, knocks),
            "bullets_hit_per_knock": _ratio(hit, knocks),
            "knocked_count": knocks,
            "knocked_headshots": head,
            "headshot_rate": _ratio(head, knocks),
            "revives": _i(pick("total_revive_teammate")),
            "pickups": _i(pick("total_pickup_teammate")),
            "score_combat": scores["combat"],
            "score_survival": scores["survival"],
            "score_coop": scores["coop"],
            "score_search": scores["search"],
            "score_wealth": scores["wealth"],
            "extracted_value": _i(pick("total_gained_price")),
            "extracted_teammate_value": _i(pick("carry_teammate_assets")
                                           or career.get("carry_teammate_assets")),
            "mandelbricks_extracted": _i(pick("total_bring_mander_box")),
            "ranked_points": _i(pick("rank_score") or info.get("sol_rank_score")),
            "ranked_points_peak": _i(pick("rank_score_max")),
            "play_time_seconds": _i(pick("total_game_time")
                                    or career.get("total_game_time")),
        }

    stash = {}
    cur, non_cur = _i(sol.get("current_asset")), _i(sol.get("non_current_assets"))
    coll = _i(pick("total_collection_price"))
    if cur or non_cur or coll:
        # verified on a real response: total_price == current + non_current
        stash = {"liquid": cur, "fixed": non_cur, "collection": coll,
                 "net": cur + non_cur}

    pid = _i(info.get("player_id"))
    return {
        "extra": _extra_stats(info, career, detail),
        "name": info.get("nick_name") or "",
        "player_id": str(pid),
        "delta_force_id": "",
        # Real search responses have `level` and `season_lvl` (no account_lvl).
        # Assumed: season_lvl = Operations, level = Warfare. VERIFY in-game.
        "level_operations": _i(info.get("season_lvl")),
        "level_warfare": _i(info.get("level") or info.get("account_lvl")),
        "registered_at": _iso(info.get("register_time")),
        "stats": stats,
        "stash": stash,
        "rank_tier": rank_tier(stats.get("ranked_points", 0)) if stats else "",
        "_source": "playerapi",
    }


# --------------------------------------------------------------------- public
_info_cache = {}                       # name -> (time, search hit); rarely changes
_INFO_TTL = 3600


def _find(name_or_id: str):
    q = name_or_id.strip()
    hit = _info_cache.get(q.lower())
    if hit and time.time() - hit[0] < _INFO_TTL:
        return hit[1]
    found = _find_remote(q)
    if found:
        _info_cache[q.lower()] = (time.time(), found)
    return found


def _search(body: dict):
    d = _call("/player/search", body)
    return (d or {}).get("player_info") or []


def _find_remote(q: str):
    if q.isdigit():
        # A numeric input is the player's "WW UID". /player/search needs the
        # searchable player id, which /uid2id returns as {"id": ...}. (Do NOT
        # use /id2uid here: it returns a region-prefixed uid that /player/search
        # does not accept.)
        players = []
        sid = to_searchable_id(q)
        if sid:
            players = _search({"search_player_id_str": sid})
        if not players:
            # The input may already be the searchable player id.
            for body in ({"search_player_id_str": q}, {"search_player_id": int(q)}):
                players = _search(body)
                if players:
                    break
    else:
        players = _search({"search_player_nick": q})
    if not players:
        return None
    for p in players:                      # exact (case-insensitive) match wins
        if (p.get("nick_name") or "").lower() == q.lower():
            return p
    return players[0]


def search_player(name_or_id: str, use_cache: bool = True):
    """Same contract as delta_force_thirdparty.search_player."""
    FAILURE["reason"] = ""
    if not name_or_id or not name_or_id.strip() or not is_configured():
        FAILURE["reason"] = "not_found"
        return None
    _load_disk_cache()
    key = name_or_id.strip().lower()
    hit = _cache.get(key)
    if use_cache and hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]

    LAST.clear()
    info = _find(name_or_id)
    if not info or not info.get("player_id"):
        FAILURE["reason"] = _classify_failure()
        return None                       # not cached: can't tell typo from outage
    pid = _i(info["player_id"])

    with ThreadPoolExecutor(max_workers=2) as pool:      # both calls at once
        f_career = pool.submit(_career, pid)
        f_detail = (pool.submit(_season_detail, pid) if _DETAIL
                    else pool.submit(lambda: None))
        career, detail = f_career.result(), f_detail.result()

    # One of the two parallel calls can fail on a burst (upstream rate limit,
    # timeout). Retry a missing half once, sequentially - unless the failure
    # was quota/auth, where a retry can't help.
    missing_career, missing_detail = career is None, (_DETAIL and detail is None)
    if (missing_career or missing_detail) and _classify_failure() not in (
            "quota", "auth", "signin", "locked", "disabled", "banned",
            "quota_daily", "rate", "busy"):
        time.sleep(1.2)
        if missing_career:
            career = _career(pid)
        if missing_detail:
            detail = _season_detail(pid)
    parts = []
    if career is None:
        parts.append("totals and stash")
    if _DETAIL and detail is None:
        parts.append("accuracy, knocks and scores")

    result = build_result(info, career, detail)
    if parts:
        why = _MESSAGES.get(_classify_failure()) if LAST.get("problem") else ""
        result["_partial_note"] = ("Some stats couldn't be loaded (" + ", ".join(parts)
                                   + "). " + (why + " " if why else "")
                                   + "Search again in a minute.")
    if result["stats"] or result["stash"]:
        # A partial result must not sit in the cache for 30 minutes: backdate
        # it so it expires after ~60s and the missing part is fetched again.
        ts = time.time() - (_CACHE_TTL - 60 if parts else 0)
        _cache[key] = (ts, result)
        _cache[str(pid)] = (ts, result)
        _save_disk_cache()
    else:
        FAILURE["reason"] = _classify_failure() if LAST.get("problem") else "no_stats"
        # The old service "queued" players, so an empty result meant "check
        # back later". This API answers immediately: empty means the stat
        # calls failed, or the player's career data isn't available.
        result["_no_stats_note"] = (
            _MESSAGES.get(FAILURE["reason"]) or _MESSAGES["no_stats"]) + (
            "" if FAILURE["reason"] != "no_stats" else
            " Their career data may be set to private in the game.")
    return result


# ----------------------------------------------------------------------- probe
def _probe(name: str):
    if not is_configured():
        print("Not configured: set PLAYERAPI_PROXY_URL, or PLAYERAPI_URL + "
              "PLAYERAPI_SECRET (env vars or delta_force_config.py)")
        return 1
    t0 = time.time()
    info = _find(name)
    print(f"search            {time.time()-t0:5.2f}s ->",
          json.dumps(info, indent=1)[:1800] if info else "NOT FOUND")
    if not info:
        print("\nwhy:", json.dumps(LAST, indent=1))
        if not LAST.get("problem"):
            print("(request succeeded but the API returned no players for that "
                  "nickname - check spelling/case, or try the numeric UID)")
        return 1
    pid = _i(info["player_id"])
    # Show every attempt (endpoint x mode) with what the API actually said, so
    # an "empty" result can be told apart: error code, private profile, or
    # genuinely no data.
    tries = [
        ("season (career)", "/player/get/season",
         lambda m: {"player_id": pid, "is_career": True, "mode": m}),
        ("stats (season)", "/player/get/stats",
         lambda m: {"player_id": pid, "season_no": 0, "is_rank": False, "mode": m}),
    ]
    for label, path, mk in tries:
        for mode in _SOL_MODES:
            LAST.clear()
            t = time.time()
            d = _call(path, mk(mode))
            tag = f"{label} mode={json.dumps(mode)}"
            if d:
                has = bool((d.get("sol_data") or {}).get("total_fight"))
                print(f"\n{tag:46} {time.time()-t:5.2f}s -> OK, sol_data has "
                      f"{'DATA' if has else 'NO total_fight (empty)'}")
                if has or d.get("sol_data"):
                    print(json.dumps(d, indent=1)[:900])
            else:
                print(f"\n{tag:46} {time.time()-t:5.2f}s -> FAILED: "
                      f"{LAST.get('problem')} | http={LAST.get('http')} "
                      f"body={LAST.get('body')}")
    t = time.time()
    r = search_player(name, use_cache=False)
    print(f"\nfull search_player {time.time()-t:5.2f}s ->")
    print(json.dumps(r, indent=1))
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--probe":
        sys.exit(_probe(" ".join(sys.argv[2:])))
    print(__doc__)
