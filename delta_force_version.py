"""
Delta Force Tracker — version string and changelog.

One place, imported by the GUI (title bar, sidebar footer, "What's New"
popup, update check), the CLI (--version), and anything else that ever
needs to know or display it - support requests are a lot easier to
handle when "what version are you on" has an actual answer.

Bump APP_VERSION by hand when you cut a release, and add a CHANGELOG
entry for it. There's no automated version-bumping here on purpose - a
hobby project with occasional releases doesn't need the machinery for
that, just a human remembering to update two things together.

CHANGELOG entries are shown verbatim in the "What's New" popup (see
delta_force_gui.py's _maybe_show_whats_new) to anyone whose last-seen
version is older than the current one - keep each line short, plain,
and user-facing (not a commit log).
"""

APP_VERSION = "2.2.1"


def version_tuple(v: str):
    """'1.10.2' -> (1, 10, 2), for a real numeric comparison rather than
    a string one (which would wrongly say '1.9.0' > '1.10.0'). Anything
    that doesn't parse cleanly sorts as (0,), i.e. never newer than a
    real version, so a malformed/missing version string can't falsely
    trigger an update or changelog notice."""
    try:
        return tuple(int(part) for part in v.strip().split("."))
    except (ValueError, AttributeError):
        return (0,)


CHANGELOG = {
    "2.2.1": [
        "Fixed: Player Lookup by in-game ID now works. Entering a player's in-game ID (UID) resolves to the right profile and returns their stats instead of \"player not found\", in the app and on the website",
    ],
    "2.2.0": [
        "New: Leaderboard page. Browse the game's official rankings (Operations rank and Peak score, extracted value, kills, Warfare score and kills, Detonation) and double-click a player to look them up",
        "New: Market page. Check live auction prices for any item (lowest, how many are listed, average) and see its cheapest listings, or browse the Exchange's reference prices",
        "New: Weapon Codes page. Paste a weapon share code to see the weapon and every attachment, with real names. Market search now also finds attachments, gear and ammo",
        "Player Lookup: you can now search by in-game ID as well as by name",
        "Player Lookup: more stats from the same lookup, including Peak mode, Warfare (wins, MVPs, assists, vehicle kills), Raid clears, average survival time and recent form",
        "Player Lookup: a new Load more details button shows the player ID, account, fishing and Detonation levels, and whether the player is in a match right now",
    ],
    "2.1.1": [
        "New: an anonymous daily usage ping. While you're signed in to the game, DF Tracker tells its server once a day that one install is in use and which version it is, using a one-way scrambled ID (not your game account ID). No name, nickname or stats are sent. You can turn it off in Settings under Privacy",
    ],
    "2.1.0": [
        "New: Door Codes page. See the private room door code for every map in one place and click a code to copy it. No login needed",
        "New: Reds page. See every red item you have collected, how many of each, and what they are worth, with names and pictures. You can search it and sort by value, count or name",
        "New: Fishing page. See your fishing level, total catches, catch rate and best streak, plus every fish you have caught with its picture, grade and your longest and heaviest catch. You can search and sort it, and double-click a fish to see its weights and lengths with dates, where it lives, its recommended bait, the ecology notes you have unlocked, and your catch record",
    ],
    "2.0.2": [
        "New: DF Tracker now starts with Windows, minimized, on new installs. The installer has a tick box for it (ticked by default) and you can change it any time in Settings \u2192 Startup. Existing installs keep their current setting",
        "Improved: opening DF Tracker while it's already running now brings the existing window to the front instead of starting a second copy",
        "New: your Discord status now has a \"Get DF Tracker\" button, so people who see you using the tracker can find the app. Turn it off any time in Settings \u2192 Discord Rich Presence. (Discord shows the button to other people, not to you)",
    ],
    "2.0.1": [
        "Fixed: joining the community leaderboard now uses your in-game name instead of \"Player\". If you already joined as \"Player\", you're renamed automatically the next time your stats sync",
        "Fixed: your stats now upload as soon as you join the leaderboard, instead of waiting for the next refresh",
        "Improved: Discord Rich Presence is now on by default for new installs. Turn it off any time in Settings; existing installs keep their current choice",
        "Improved: the welcome message now tells you how to log in instead of opening the browser login for you",
    ],
    "2.0.0": [
        "New: Sign in with Discord - a free DF Tracker account is now needed for Player Lookup and the Search Overlay. You'll find it under Settings → Account. Tracking your own matches still needs no account",
        "New: 7 color themes - Midnight, Obsidian, Ember, Glacier, Forest, Dusk and Daylight. Pick one with the colored dots at the top of Settings → Appearance. Each has its own banner artwork, or you can choose your own picture",
        "New: Operators page - see what each operator has earned you in Alloy, click a column to sort, and double-click an operator to see its matches",
        "Improved: Player Lookup now runs through DF Tracker's own server, with a daily lookup allowance you can see in Settings → Account (it resets at midnight UTC)",
        "Fixed: mouse-wheel scrolling now goes to the list under your cursor, and passes through to the page when that list has nothing to scroll",
        "Note: Player Lookup and the Search Overlay now send your searches, with your DF Tracker account, to DF Tracker's server, which forwards them to a third-party game-data API. Extended Stats and Price Alerts still use deltaforceapi.com",
    ],
    "1.5.0": [
        "New: Price Alerts — pick an auction item and the price you'd buy it at, and get a pop-up and a sound when it drops that low (checked every minute, even while minimized)",
        "New: Player Lookup — search any player by name for their combat stats and stash value",
        "New: Search Overlay — look up a teammate or opponent mid-match with its own shortcut (Ctrl+Shift+O by default, changeable in Settings)",
        "New: Extended Stats on your Profile tab — bullets fired, hit and missed, kills and deaths by tier, category scores, and a stash value breakdown",
        "Improved: the Profile tab now uses the full window width, three cards per row, so there's less scrolling on wide screens",
        "Improved: the auto-updater no longer flashes console windows, puts your current version back if an install fails, and tells you when an update didn't go through",
        "Note: Player Lookup, the Search Overlay, Extended Stats and Price Alerts use deltaforceapi.com, an independent third-party service. Everything else still comes from the game's own web API",
    ],
    "1.4.0": [
        "New: click any player on the Community leaderboard to view their recent match history (up to their last 200 matches), color-coded win/loss like your own Matches tab",
        "New: set your own custom keyboard shortcut for the overlay instead of picking from presets",
        "New: hover tooltips on Best Map, Best Operator, and your best/worst squad-mate stats explaining exactly what each number means",
        "Fixed: the app incorrectly asking you to log in again on every launch, even with a valid saved login",
        "Fixed: the best/worst squad-mate stats were labeled \"matches together\" for both — now correctly shows wins together vs losses together, matching the in-game wording",
        "Fixed: small white artifacts in the corners of dropdown menus",
        "Visual refresh: toggle switches, section icons, and colored status indicators throughout Settings and Community, plus more consistent spacing on the Overview page",
    ],
    "1.3.0": [
        "New: the app can now download and install updates for you — no more manually re-downloading from GitHub",
        "Fixed: the Discord Rich Presence icon showing a profit (green) arrow on a loss day when you hadn't played yet",
        "Fixed: the weekly report endpoint, and Recent High-Value Items now also pulls from your weekly report as a second source",
    ],
    "1.2.0": [
        "New: Today's leaderboard — switch the Community tab to \"Today\" to see how you stack up against other players on today's matches alone; it resets at 00:00 UTC for everyone",
        "Improved: while you're joined and opted in, your leaderboard stats now update automatically after each match refresh (turn this off in the Community tab)",
    ],
    "1.1.0": [
        "New: Session tracking — track a play session separately from calendar days, so late-night sessions don't get split across two days",
        "New: Desktop overlay — a quick-glance HUD for today's or your session's profit, best raid, and top loot, toggled with a global hotkey",
        "New: Weekly Highlights — evacuation rate, K/D ratio, your best and worst squad-mate this week, and a 7-day net worth trend",
        "New: Launch at Windows startup, with an option to start minimized",
        "Improved: first-ever login now fetches your complete match history automatically instead of just the most recent 40 games",
        "Improved: scrollable pages support the mouse wheel, and several layout/legibility fixes",
    ],
}
