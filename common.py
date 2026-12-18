"""
Shared helpers for scanner.py and grader.py.

Keeping the CSV schema, odds math and name matching in one place means the
scanner and grader can never drift out of sync with each other.
"""
import csv
import os
import re
import tempfile
import unicodedata
from datetime import datetime, timezone
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")

CSV_FILENAME = "ev_plays_log.csv"
# Dollars per unit for NEW plays. History: $25 until ~Oct 30, $35 Nov 2 - Dec 13, $15 from Dec 14 2026.
# Each row stores the dollars actually staked in "Bet Amount"; the grader's dollar figures use that, so
# changing this never rewrites past results.
UNIT_SIZE = 15.00

FIELDNAMES = [
    "Timestamp", "Sport", "Event ID", "Commence Time", "Game", "Market", "Player",
    "Side", "Line", "Bookmaker", "Odds", "True Prob %", "Edge %", "Kelly Units",
    "Bet Amount", "Fair Books", "Close Odds", "Close Fair %", "CLV %",
    "Result", "Net Units", "Actual",
    # side-by-side test columns
    "Method", "FD Edge %", "Cons Edge %", "Close FD Fair %", "CLV FD %",
    # when the closing-line snapshot was last taken (UTC); the last pre-game scan is the close
    "Close Time",
    # shadow "study" weights (Novig 7, DK 1.4, FanDuel 1, Caesars 0.5; BetMGM/theScore off).
    # Tracking only: never used to pick, stake, star or mark a play.
    "Study Fair %", "Study Edge %", "Study Books", "Study Close Fair %", "Study CLV %",
    # calibration: True Prob % corrected by how far off the scanner has been for this book group (Novig / retail)
    # + side (sport + side before Dec 18). Since Dec 18 Cal Prob % sets the stake.
    "Cal Prob %", "Cal Edge %",
    "Last Seen Odds",   # steam tracker: price (or "line:X") at your book the last time it was checked
    # recent form for rule plays: games on your side of the line in the player's last 10 games ("6/10")
    "L10 Hits", "L10 Avg",
    # Novig exchange close (sharpest benchmark) + which scanner setup logged the row
    "Novig Close Fair %", "Novig CLV %", "Scanner Version",
    "Bet Link",   # the link the Odds API returned for this play (betslip, market or game page)
    "Bet Sids",   # the book's own event / market / selection ids (for building app betslip links)
    # shadow projection model (model.py): projected stat, win probability for the logged side,
    # edge at the logged odds, games used. Tracking only: never used to pick, stake or list a play.
    "Model Proj", "Model Prob %", "Model Edge %", "Model Games",
    # Pinnacle shadow test (Nov 29): live fair price is back to the Nov 25 weights (no Pinnacle). These
    # columns price the same play WITH Pinnacle at weight 3. "Pin Posted" = Y when Pinnacle had a line.
    # WithPin Method is blank when the play wouldn't have qualified with Pinnacle. Tracking only.
    "Pin Posted", "WithPin Method", "WithPin Prob %", "WithPin Edge %", "WithPin Cons Edge %", "WithPin Fair Books",
    # 🏃 Chase (Nov 29 - Dec 17, retired Dec 18): kept so older rows keep their values; new rows leave them blank.
    "Chase", "Chase Detail", "FD Move Pts", "Novig Move Pts", "Book Move Pts",
    # Which selection logic + settings logged the row (scanner.SELECTION_CONFIG). Changes only when what gets
    # logged or staked changes, unlike "Scanner Version", which also moved for rule-only and Discord-only edits.
    "Selection Config",
    # Batch 2 (Dec 18) staking. "Kelly Units" / "Bet Amount" = the stake from Cal Prob % (0.00 = tracked, not bet).
    # "Raw Kelly Units" = what the old raw-probability Kelly would have staked on the same play.
    # "Skip Reason" = why a play got no stake: "gate: ..." (structural check), "stake: ..." (no calibrated edge),
    # "superseded: ..." (tracked first, re-logged later with a stake; reports skip it so the play counts once).
    # "FD Lag Pts" = how far Novig moved against the side while FanDuel's price sat unchanged (win-% pts).
    "Raw Kelly Units", "Skip Reason", "FD Lag Pts",
]
PIN_SHADOW_FILE = "pinnacle_shadow.csv"   # plays that ONLY qualify with Pinnacle (never logged, never on the bet list)
GRADED = {"WIN", "LOSS", "PUSH", "VOID"}

# ---------------------------------------------------------------- betting rule
# The plays you actually bet: FD-method plays (FD, SOLO, BOTH) with edge >= 5.5%.
# Tracked in the grader only from RULE_START forward, so it's judged on new data.
RULE_MIN_EDGE = 5.5          # percent, compared with the logged "Edge %"
RULE_METHODS = {"fd", "both"}
RULE_START = "2026-10-11"    # first scan date (Central) that counts toward the rule's record


def meets_rule(row):
    try:
        edge = float(row.get("Edge %") or 0)
    except ValueError:
        return False
    return row.get("Method") in RULE_METHODS and edge >= RULE_MIN_EDGE


# ---------------------------------------------------------------- candidate rule (tracking only)
# Tracked side by side with the betting rule from CANDIDATE_START forward. Not starred, not bet.
CANDIDATE_MIN_EDGE = 4.0     # FD edge, percent
CANDIDATE_MIN_CONS = 1.5     # consensus edge, percent (must be present)
CANDIDATE_START = "2026-10-15"


def meets_candidate(row):
    """FD disagreed (FD-method play the consensus priced but didn't flag), edge >= 4%, cons edge >= 1.5%."""
    if row.get("Method") != "fd" or not (row.get("Cons Edge %") or "").strip():
        return False
    try:
        edge = float(row.get("Edge %") or 0)
        cons = float(row.get("Cons Edge %"))
    except ValueError:
        return False
    return edge >= CANDIDATE_MIN_EDGE and cons >= CANDIDATE_MIN_CONS


# ---------------------------------------------------------------- rule 3 (tracking only)
# 🎯 FD plays only (not BOTH) with FD edge 4-8% and odds from -150 to +100. Not starred, not bet.
R3_METHODS = {"fd"}
R3_MIN_EDGE = 4.0            # FD edge, percent (inclusive)
R3_MAX_EDGE = 8.0            # FD edge, percent (inclusive)
R3_MIN_ODDS = -150           # American odds (inclusive): -150 ... -100, +100
R3_MAX_ODDS = 100
R3_START = "2026-10-20"      # live tracking starts
R3_BACKTEST_FROM = "2026-10-05"


def meets_rule3(row):
    if row.get("Method") not in R3_METHODS:
        return False
    try:
        edge = float(row.get("FD Edge %") or row.get("Edge %") or 0)
        odds = float(str(row.get("Odds") or "").replace("+", "").strip())
    except ValueError:
        return False
    if not (R3_MIN_EDGE <= edge <= R3_MAX_EDGE):
        return False
    # American odds skip the gap between -100 and +100, so "between -150 and +100" means
    # -150 <= odds <= -100, or odds of +100 exactly.
    return (R3_MIN_ODDS <= odds <= -100) or (100 <= odds <= R3_MAX_ODDS)


# ---------------------------------------------------------------- moderate dogs (tracking only)
# Odds +126 to +150 with logged edge in the 3.5-4.5% or 6-8% buckets (same buckets as the
# grader's ROI-by-edge table: lower bound included, upper excluded). Any method, current
# scanner only (rows with an Event ID). Not starred, not bet.
DOGS_MIN_ODDS = 126
DOGS_MAX_ODDS = 150
DOGS_EDGE_BANDS = [(3.5, 4.5), (6.0, 8.0)]


def meets_dogs(row):
    if not (row.get("Event ID") or "").strip():
        return False
    try:
        edge = float(row.get("Edge %") or 0)
        odds = float(str(row.get("Odds") or "").replace("+", "").strip())
    except ValueError:
        return False
    if not (DOGS_MIN_ODDS <= odds <= DOGS_MAX_ODDS):
        return False
    return any(lo <= edge < hi for lo, hi in DOGS_EDGE_BANDS)


# ---------------------------------------------------------------- rule 5 (tracking only)
# Novig bets on 🎯 FD plays (method exactly "fd") at odds -120 to -100. Any sport, market or side;
# no extra edge filter beyond what the scanner already requires to log a play. Not starred, not bet.
R5_BOOK = "Novig"
R5_METHODS = {"fd"}
R5_MIN_ODDS = -120           # American odds, inclusive
R5_MAX_ODDS = -100
R5_START = "2026-10-21"      # live tracking starts
R5_BACKTEST_FROM = "2026-10-05"


def meets_rule5(row):
    if row.get("Method") not in R5_METHODS or (row.get("Bookmaker") or "").strip() != R5_BOOK:
        return False
    try:
        odds = float(str(row.get("Odds") or "").replace("+", "").strip())
    except ValueError:
        return False
    return R5_MIN_ODDS <= odds <= R5_MAX_ODDS


# ---------------------------------------------------------------- unders (tracking only)
# Unders on 🎯 FD disagreed plays only (method "fd" AND the consensus priced the prop, so not SOLO,
# not BOTH, not CONS), logged edge 3.00% <= edge < 5.00%, odds -149 to +125,
# excluding the Assists, Total Saves and Threes markets. Current scanner only (rows with an
# Event ID). Not starred, not bet.
UNDERS_METHODS = {"fd"}
UNDERS_MIN_EDGE = 3.0        # inclusive
UNDERS_MAX_EDGE = 5.0        # exclusive
UNDERS_MIN_ODDS = -149       # American odds, inclusive: -149 ... -100, +100 ... +125
UNDERS_MAX_ODDS = 125
UNDERS_EXCLUDE_MARKETS = {"Assists", "Total Saves", "Threes",                  # exact names
                          "Rebounds", "Points Rebounds", "Points Rebounds Assists",
                          "Points Assists", "Rebounds Assists"}                # rebounds + combo stats (Oct 31)
UNDERS_START = "2026-10-31"  # live tracking starts (rule revised Oct 31: no rebounds/combos)
UNDERS_BACKTEST_FROM = "2026-10-05"


def meets_unders(row):
    if not (row.get("Event ID") or "").strip():
        return False
    if row.get("Method") not in UNDERS_METHODS:
        return False
    if not (row.get("Cons Edge %") or "").strip():
        return False  # FD SOLO: the consensus couldn't price it
    if (row.get("Side") or "").strip().lower() != "under":
        return False
    if (row.get("Market") or "").strip() in UNDERS_EXCLUDE_MARKETS:
        return False
    try:
        edge = float(row.get("Edge %") or 0)
        odds = float(str(row.get("Odds") or "").replace("+", "").strip())
    except ValueError:
        return False
    if not (UNDERS_MIN_EDGE <= edge < UNDERS_MAX_EDGE):
        return False
    # American odds skip the gap between -100 and +100.
    return (UNDERS_MIN_ODDS <= odds <= -100) or (100 <= odds <= UNDERS_MAX_ODDS)


# ---------------------------------------------------------------- hope (tracking only)
# Every Under (any sport, any method) plus NFL Receptions and Rush Yds Overs; no NFL Reception Yds
# on either side; logged edge 4.5% to 7.0% (both inclusive). Current scanner only (rows with an
# Event ID). Not starred, not bet.
HOPE_MIN_EDGE = 4.5
HOPE_MAX_EDGE = 7.0
HOPE_NFL_OVER_MARKETS = {"Receptions", "Rush Yds"}
HOPE_NFL_CUT_MARKETS = {"Reception Yds"}
HOPE_START = "2026-10-30"    # live tracking starts
HOPE_BACKTEST_FROM = "2026-10-05"


def meets_hope(row):
    if not (row.get("Event ID") or "").strip():
        return False
    nfl = row.get("Sport") == "americanfootball_nfl"
    market = (row.get("Market") or "").strip()
    if nfl and market in HOPE_NFL_CUT_MARKETS:
        return False
    try:
        edge = float(row.get("Edge %") or 0)
    except ValueError:
        return False
    if not (HOPE_MIN_EDGE <= edge <= HOPE_MAX_EDGE):
        return False
    side = (row.get("Side") or "").strip().lower()
    if side == "under":
        return True
    return nfl and side == "over" and market in HOPE_NFL_OVER_MARKETS


# ---------------------------------------------------------------- cha ching (tracking only)
# Two parts, one rule:
#   NBA: Points Unders at -105 or longer (-105 ... -100, or any plus price)
#   NHL: any Under where the scanner's Kelly stake ("Kelly Units") is 1.0u or more, except Total Saves
# Any method. Current scanner only (rows with an Event ID). Not starred, not bet.
CHA_NBA_MARKET = "Points"
CHA_NBA_MIN_ODDS = -105      # American; "-105 or longer" = -105 and anything paying more
CHA_NHL_MIN_KELLY = 1.0      # units
CHA_NHL_EXCLUDE_MARKETS = {"Total Saves"}   # removed Nov 3 (lost in 3 of 4 backtest weeks)
CHA_START = "2026-11-03"     # live tracking starts
CHA_BACKTEST_FROM = "2026-10-05"


def meets_chaching(row):
    if not (row.get("Event ID") or "").strip():
        return False
    if (row.get("Side") or "").strip().lower() != "under":
        return False
    sport = row.get("Sport")
    try:
        if sport == "basketball_nba":
            odds = float(str(row.get("Odds") or "").replace("+", "").strip())
            return (row.get("Market") or "").strip() == CHA_NBA_MARKET and odds >= CHA_NBA_MIN_ODDS
        if sport == "icehockey_nhl":
            if (row.get("Market") or "").strip() in CHA_NHL_EXCLUDE_MARKETS:
                return False
            return float(row.get("Kelly Units") or 0) >= CHA_NHL_MIN_KELLY
    except ValueError:
        return False
    return False


# ---------------------------------------------------------------- calienta (tracking only)
# Two parts, one rule:
#   NHL: Shots On Goal Unders, logged edge >= 4%, method BOTH (FD dropped Nov 29: 29-40, -13.5u live)
#   NBA: Points Unders, method BOTH (any edge the scanner logs, any odds)
# Current scanner only (rows with an Event ID). Not starred, not bet.
CAL_NHL_MARKET = "Shots On Goal"
CAL_NHL_MIN_EDGE = 4.0
CAL_NHL_METHODS = {"both"}
CAL_NBA_MARKET = "Points"
CAL_NBA_METHODS = {"both"}
CAL_START = "2026-11-07"     # live tracking starts
CAL_BACKTEST_FROM = "2026-10-05"


def meets_calienta(row):
    if not (row.get("Event ID") or "").strip():
        return False
    if (row.get("Side") or "").strip().lower() != "under":
        return False
    sport, market, method = row.get("Sport"), (row.get("Market") or "").strip(), row.get("Method")
    if sport == "icehockey_nhl":
        try:
            edge = float(row.get("Edge %") or 0)
        except ValueError:
            return False
        return market == CAL_NHL_MARKET and method in CAL_NHL_METHODS and edge >= CAL_NHL_MIN_EDGE
    if sport == "basketball_nba":
        return market == CAL_NBA_MARKET and method in CAL_NBA_METHODS
    return False


# ---------------------------------------------------------------- WTF (tracking only)
# "Configuration A": sport-specific windows on odds, hours before start, method and edge.
# Either side (Overs and Unders). Hours before start = Commence Time (UTC) minus Timestamp (Central).
#   NHL: no Total Saves | odds -139..+139 | found <=3h or >=9h before start | fd or both | edge 5.0-7.5%
#   NBA: no Assists     | odds +100..+199 | found 9-12h before start        | fd or consensus | edge 4.5-7.5%
#   NFL:                | odds -139..+139 | found 3-6h before start         | fd or consensus | edge >= 4.0%
# All bounds inclusive. Not starred, not bet.
WTF_START = "2026-11-07"     # live tracking starts
WTF_BACKTEST_FROM = "2026-10-15"


def hours_before_start(row):
    """Hours between when a play was logged (Central) and game start (UTC). None if unknown."""
    try:
        logged = datetime.strptime((row.get("Timestamp") or "")[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CT)
    except ValueError:
        return None
    start = parse_iso(row.get("Commence Time"))
    return (start - logged).total_seconds() / 3600 if start else None


def meets_wtf(row):
    sport, market, method = row.get("Sport"), (row.get("Market") or "").strip(), row.get("Method")
    if sport not in ("icehockey_nhl", "basketball_nba", "americanfootball_nfl"):
        return False
    try:
        odds = float(str(row.get("Odds") or "").replace("+", "").strip())
        edge = float(row.get("Edge %") or "")
    except ValueError:
        return False
    h = hours_before_start(row)
    if h is None:
        return False
    if sport == "icehockey_nhl":
        return (market != "Total Saves" and -139 <= odds <= 139 and (h <= 3.0 or h >= 9.0)
                and method in ("fd", "both") and 5.0 <= edge <= 7.5)
    if sport == "basketball_nba":
        return (market != "Assists" and 100 <= odds <= 199 and 9.0 <= h <= 12.0
                and method in ("fd", "consensus") and 4.5 <= edge <= 7.5)
    return -139 <= odds <= 139 and 3.0 <= h <= 6.0 and method in ("fd", "consensus") and edge >= 4.0


# ---------------------------------------------------------------- 🍀 Lucky Charm
# Tightened Dec 3: Unders only, no time-of-day windows, unified -139..+139 odds cap.
# Tightened Dec 6: NFL requires consensus pricing (Cons Edge % filled, blocking NFL FD SOLO).
# Step 1  Sharp consensus: if Fair Books lists 3+ books, at least 2 must be sharp
#         (FanDuel, DraftKings, Novig, Pinnacle). 1-2 book fair lines pass.
# Step 2  fd guardrail: for Method "fd", Cons Edge % (if filled) >= 2.0 and Study Edge % (if filled) >= 2.0.
#         Dec 18: at Novig the Cons Edge % must be filled (see CONS_REQUIRED_BOOKS).
# Step 3  Unders only, no Total Saves, odds -139..+139 (inclusive).
# NBA: no Rebounds or Threes; edge >= 4.5%
# NHL: Shots On Goal; edge 4.0-7.5%
# NFL: any market; fd or consensus; Cons Edge % required (no FD SOLO); edge 3.5-7.5%
LUCKY_SHARP_BOOKS = {"FanDuel", "DraftKings", "Novig", "Pinnacle"}
LUCKY_FLOOR = 2.0            # Step 2 floor for Cons Edge % and Study Edge %, percent
LUCKY_MIN_ODDS = -139        # American odds, inclusive
LUCKY_MAX_ODDS = 139
LUCKY_START = "2026-11-07"   # live tracking starts (Dec 3: Unders only, no time win; Dec 6: no NFL FD SOLO)
LUCKY_BACKTEST_FROM = "2026-10-15"

# Books where an "fd" play must ALSO have a consensus price (Cons Edge % filled) to pass the fd guardrail.
# At Novig a blank Cons Edge % means the consensus refused to price the prop, almost always because Novig's own
# line and FanDuel's disagree by more than MAX_ANCHOR_GAP (4 pts): the sharp exchange already disagrees with
# FanDuel. Retail books keep the old behavior (blank passes) because retail FD SOLO plays have held up.
CONS_REQUIRED_BOOKS = {"Novig"}


def _fd_guardrail_ok(row):
    """fd guardrail. Method "fd": Cons Edge % and Study Edge % (when filled) must be >= LUCKY_FLOOR, and at
    CONS_REQUIRED_BOOKS the Cons Edge % must be filled. Every other method passes."""
    if (row.get("Method") or "").strip() != "fd":
        return True
    if (row.get("Bookmaker") or "").strip() in CONS_REQUIRED_BOOKS and not (row.get("Cons Edge %") or "").strip():
        return False
    for col in ("Cons Edge %", "Study Edge %"):
        v = (row.get(col) or "").strip()
        if v:
            try:
                if float(v) < LUCKY_FLOOR:
                    return False
            except ValueError:
                return False
    return True


def meets_lucky(row):
    if not (row.get("Event ID") or "").strip():
        return False
    sport, market, method = row.get("Sport"), (row.get("Market") or "").strip(), (row.get("Method") or "").strip()
    side = (row.get("Side") or "").strip().lower()
    if not method or side != "under":
        return False
    if sport not in ("basketball_nba", "icehockey_nhl", "americanfootball_nfl"):
        return False
    try:
        odds = parse_american(row.get("Odds"))
        edge = float(row.get("Edge %") or "")
    except (TypeError, ValueError):
        return False
    if not ((LUCKY_MIN_ODDS <= odds <= -100) or (100 <= odds <= LUCKY_MAX_ODDS)):
        return False
    # Step 1: sharp consensus
    books = [b.strip() for b in (row.get("Fair Books") or "").split(",") if b.strip()]
    if len(books) >= 3 and sum(b in LUCKY_SHARP_BOOKS for b in books) < 2:
        return False
    # Step 2: fd guardrail
    if not _fd_guardrail_ok(row):
        return False
    # Step 3: clean markets (Unders only, no time-of-day windows)
    if market == "Total Saves":
        return False
    if sport == "basketball_nba":
        return market not in ("Rebounds", "Threes") and edge >= 4.5
    if sport == "icehockey_nhl":
        return market == "Shots On Goal" and 4.0 <= edge <= 7.5
    return (bool((row.get("Cons Edge %") or "").strip())
            and method in ("fd", "consensus") and 3.5 <= edge <= 7.5)


# ---------------------------------------------------------------- gemini (tracking only)
# NHL / NBA / NFL only.
# Kill:  NBA Rebounds, Threes and Assists (any book); FD edge above 7.0% (logged Edge % if no FD edge);
#        NBA plays at Novig logged 3 to 9 hours before tip.
# Keep:  NFL Unders and NFL Rush Yds (either side); NHL Shots On Goal Unders; NBA Points Unders and
#        NBA Points Rebounds (either side); plus any other play at DraftKings or BetMGM.
GEM_MAX_EDGE = 7.0
GEM_NBA_KILL_MARKETS = {"Rebounds", "Threes", "Assists"}
GEM_NOVIG_NBA_BLOCK = (3.0, 9.0)   # hours before tip, lower bound included, upper excluded
GEM_OPEN_BOOKS = {"DraftKings", "BetMGM"}
GEM_START = "2026-11-12"     # live tracking starts
GEM_BACKTEST_FROM = "2026-10-16"


def meets_gemini(row):
    if not (row.get("Event ID") or "").strip():
        return False
    sport, market, book = row.get("Sport"), (row.get("Market") or "").strip(), (row.get("Bookmaker") or "").strip()
    side = (row.get("Side") or "").strip()
    if sport not in ("icehockey_nhl", "basketball_nba", "americanfootball_nfl"):
        return False
    nba = sport == "basketball_nba"
    if nba and market in GEM_NBA_KILL_MARKETS:
        return False
    try:
        fd = (row.get("FD Edge %") or "").strip()
        edge = float(fd) if fd else float(row.get("Edge %") or "")
    except ValueError:
        return False
    if edge > GEM_MAX_EDGE:
        return False
    if nba and book == "Novig":
        h = hours_before_start(row)
        if h is not None and GEM_NOVIG_NBA_BLOCK[0] <= h < GEM_NOVIG_NBA_BLOCK[1]:
            return False
    if sport == "americanfootball_nfl" and (side == "Under" or market == "Rush Yds"):
        return True
    if sport == "icehockey_nhl" and market == "Shots On Goal" and side == "Under":
        return True
    if nba and ((market == "Points" and side == "Under") or market == "Points Rebounds"):
        return True
    return book in GEM_OPEN_BOOKS


# ---------------------------------------------------------------- PJ (🏀)
# Three pieces that won in every stretch of the log (Oct 15–31, Nov 1–12, Nov 13–16), flat 1u:
#   1) NHL Shots On Goal, either side, when the method is BOTH or the odds are -111 to -149
#   2) NBA BetMGM Unders, any stat
#   3) NFL Receptions Unders, FD method
PJ_START = "2026-11-17"            # live tracking starts
PJ_BACKTEST_FROM = "2026-10-15"
PJ_FAV_ODDS = (-149, -111)         # inclusive


def meets_pj(row):
    if not (row.get("Event ID") or "").strip():
        return False
    sport, market = row.get("Sport"), (row.get("Market") or "").strip()
    side, book = (row.get("Side") or "").strip(), (row.get("Bookmaker") or "").strip()
    method = (row.get("Method") or "").strip()
    if not method:
        return False
    if sport == "icehockey_nhl" and market == "Shots On Goal":
        if method == "both":
            return True
        try:
            odds = parse_american(row.get("Odds"))
        except (TypeError, ValueError):
            return False
        return odds is not None and PJ_FAV_ODDS[0] <= odds <= PJ_FAV_ODDS[1]
    if sport == "basketball_nba" and book == "BetMGM" and side == "Under":
        return True
    if sport == "americanfootball_nfl" and market == "Receptions" and side == "Under" and method == "fd":
        return True
    return False


# ---------------------------------------------------------------- 'Merica (🇺🇸)
# Four groups, any book, any method, flat 1u:
#   NHL Shots On Goal + Total Saves Unders • NFL Receptions Unders • NBA Threes Unders • NBA Points Overs
MERICA_START = "2026-11-18"        # live tracking starts
MERICA_BACKTEST_FROM = "2026-10-15"


def meets_merica(row):
    if not (row.get("Event ID") or "").strip() or not (row.get("Method") or "").strip():
        return False
    sport, market, side = row.get("Sport"), (row.get("Market") or "").strip(), (row.get("Side") or "").strip()
    if sport == "icehockey_nhl":
        return side == "Under" and market in ("Shots On Goal", "Total Saves")
    if sport == "americanfootball_nfl":
        return side == "Under" and market == "Receptions"
    if sport == "basketball_nba":
        return (side == "Under" and market == "Threes") or (side == "Over" and market == "Points")
    return False


# ---------------------------------------------------------------- study weights (shadow)
# "The study agrees" = the study-weight edge is at least the scanner's own minimum edge.
STUDY_AGREE_EDGE = 3.5   # percent


# ---------------------------------------------------------------- shared sharp/book helpers
RETAIL_BOOKS = {"DraftKings", "BetMGM", "Caesars", "FanDuel"}
BETTABLE_BOOK_NAMES = RETAIL_BOOKS | {"Novig"}
ACTIVE_SPORTS = {"basketball_nba", "icehockey_nhl", "americanfootball_nfl"}


def _passes_sharp_guardrails(row):
    """Step 1 (sharp consensus: >=2 sharp books if Fair Books lists 3+) and
    Step 2 (fd guardrail, see _fd_guardrail_ok)."""
    books = [b.strip() for b in (row.get("Fair Books") or "").split(",") if b.strip()]
    if len(books) >= 3 and sum(b in LUCKY_SHARP_BOOKS for b in books) < 2:
        return False
    return _fd_guardrail_ok(row)


def _odds_in_range(odds, lo, hi):
    """American odds range check skipping the non-existent (-100, +100) gap."""
    return (lo <= odds <= -100) or (100 <= odds <= hi)


# ---------------------------------------------------------------- Strict Retail Unders (helper)
# Soft retail books (DraftKings, BetMGM, Caesars, FanDuel), Unders only, NBA/NHL/NFL,
# odds -150..+139, logged edge <= 8.0%, sharp consensus + fd floor >= 2.0%, no NFL FD SOLO.
STRICT_RETAIL_MIN_ODDS = -150
STRICT_RETAIL_MAX_ODDS = 139
STRICT_RETAIL_MAX_EDGE = 8.0


def meets_strict_retail_unders(row):
    if not (row.get("Event ID") or "").strip():
        return False
    sport = row.get("Sport")
    method = (row.get("Method") or "").strip()
    side = (row.get("Side") or "").strip().lower()
    book = (row.get("Bookmaker") or "").strip()
    if not method or side != "under" or sport not in ACTIVE_SPORTS or book not in RETAIL_BOOKS:
        return False
    try:
        odds = parse_american(row.get("Odds"))
        edge = float(row.get("Edge %") or "")
    except (TypeError, ValueError):
        return False
    if not _odds_in_range(odds, STRICT_RETAIL_MIN_ODDS, STRICT_RETAIL_MAX_ODDS):
        return False
    if edge > STRICT_RETAIL_MAX_EDGE:
        return False
    if sport == "americanfootball_nfl" and not (row.get("Cons Edge %") or "").strip():
        return False
    return _passes_sharp_guardrails(row)


# ---------------------------------------------------------------- 🌎 Universal Sharp Unders
# Single unified rule across NBA / NHL / NFL and bettable books (Novig + Retail):
#   Universal gate: Unders only • sharp consensus • fd floor >= 2.0% • no NFL FD SOLO
#   Retail lane (DK / BetMGM / Caesars / FanDuel): any market • odds -150..+139 • edge <= 8.0%
#   Novig lane: exclude Rebounds / Threes / Total Saves • odds -139..+139 • edge 4.5-7.5%
UNIVERSAL_NOVIG_EXCLUDE = {"Rebounds", "Threes", "Total Saves"}
UNIVERSAL_NOVIG_MIN_ODDS = -139
UNIVERSAL_NOVIG_MAX_ODDS = 139
UNIVERSAL_NOVIG_MIN_EDGE = 4.5
UNIVERSAL_NOVIG_MAX_EDGE = 7.5
UNIVERSAL_START = "2026-12-11"
UNIVERSAL_BACKTEST_FROM = "2026-10-15"


def meets_universal(row):
    if not (row.get("Event ID") or "").strip():
        return False
    sport = row.get("Sport")
    market = (row.get("Market") or "").strip()
    method = (row.get("Method") or "").strip()
    side = (row.get("Side") or "").strip().lower()
    book = (row.get("Bookmaker") or "").strip()
    if not method or side != "under" or sport not in ACTIVE_SPORTS or book not in BETTABLE_BOOK_NAMES:
        return False
    if sport == "americanfootball_nfl" and not (row.get("Cons Edge %") or "").strip():
        return False
    if not _passes_sharp_guardrails(row):
        return False
    try:
        odds = parse_american(row.get("Odds"))
        edge = float(row.get("Edge %") or "")
    except (TypeError, ValueError):
        return False
    if book in RETAIL_BOOKS:
        return (_odds_in_range(odds, STRICT_RETAIL_MIN_ODDS, STRICT_RETAIL_MAX_ODDS)
                and edge <= STRICT_RETAIL_MAX_EDGE)
    return (_odds_in_range(odds, UNIVERSAL_NOVIG_MIN_ODDS, UNIVERSAL_NOVIG_MAX_ODDS)
            and UNIVERSAL_NOVIG_MIN_EDGE <= edge <= UNIVERSAL_NOVIG_MAX_EDGE
            and market not in UNIVERSAL_NOVIG_EXCLUDE)


# ---------------------------------------------------------------- 📈 Lucky Charm 2.0 + Strict Retail Unders
# Combines Lucky Charm Unders (bettable books) OR Strict Retail Unders.
LUCKY2_START = "2026-12-11"
LUCKY2_BACKTEST_FROM = "2026-10-15"


def meets_lucky2(row):
    if (row.get("Bookmaker") or "").strip() not in BETTABLE_BOOK_NAMES:
        return False
    return meets_lucky(row) or meets_strict_retail_unders(row)


# ---------------------------------------------------------------- retired rules (kept for backwards compatibility)
RETAIL_MIN_ODDS = -150
RETAIL_MAX_ODDS = 130
RETAIL_MAX_EDGE = 8.0
RETAIL_START = "2026-11-26"
RETAIL_BACKTEST_FROM = "2026-10-15"


def meets_retail(row):
    if not (row.get("Event ID") or "").strip() or not (row.get("Method") or "").strip():
        return False
    if (row.get("Bookmaker") or "").strip() not in RETAIL_BOOKS:
        return False
    try:
        odds = parse_american(row.get("Odds"))
        edge = float(row.get("Edge %") or "")
    except (TypeError, ValueError):
        return False
    if not _odds_in_range(odds, RETAIL_MIN_ODDS, RETAIL_MAX_ODDS):
        return False
    if edge > RETAIL_MAX_EDGE:
        return False
    side = (row.get("Side") or "").strip().lower()
    if side == "under":
        return True
    if side == "over":
        st = safe_float(row.get("Study Edge %"))
        return st is not None and st >= STUDY_AGREE_EDGE
    return False


CORE_UNDER_MARKETS = {
    "icehockey_nhl": {"Shots On Goal"},
    "basketball_nba": {"Points", "Points Rebounds", "Points Rebounds Assists"},
    "americanfootball_nfl": {"Receptions"},
}
CORE_UNDERS_START = "2026-12-03"
CORE_UNDERS_BACKTEST_FROM = "2026-10-15"


def meets_core_unders(row):
    if not (row.get("Event ID") or "").strip():
        return False
    if (row.get("Side") or "").strip().lower() != "under":
        return False
    if (row.get("Method") or "").strip() != "both":
        return False
    return (row.get("Market") or "").strip() in CORE_UNDER_MARKETS.get(row.get("Sport"), set())


# ---------------------------------------------------------------- master bet-list gate
# Active 3-rule roster (Dec 11): 🍀 Lucky Charm Unders, 🌎 Universal Sharp Unders,
# and 📈 Lucky Charm 2.0 + Strict Retail Unders.
# Pinnacle shadow remains tracking-only until TRACKING_MIN_GRADED (150+) graded plays.
TRACKING_MIN_GRADED = 150


def is_staked(row):
    """True when the scanner recommended a stake. Every row before Dec 18 was staked; since then a play with no
    calibrated stake is logged with Kelly Units 0.00 and stays off the bet list."""
    return safe_float(row.get("Kelly Units"), 0.0) > 0


def is_superseded(row):
    """A tracked (unstaked) row that was re-logged later with a stake; reports skip it so the play counts once."""
    return (row.get("Skip Reason") or "").startswith("superseded")


def skip_kind(row):
    """Short category for why a play wasn't staked ("staked" when it was)."""
    reason = (row.get("Skip Reason") or "").strip()
    if is_staked(row) and not reason:
        return "staked"
    if reason.startswith(("gate: Novig", "gate: no fresh Novig")):
        return "Novig gate"
    if reason.startswith("gate: FanDuel"):
        return "FD lag gate"
    if reason.startswith("stake:"):
        return "no calibrated edge"
    if reason.startswith("superseded"):
        return "superseded"
    return "other"


def meets_bet_list(row):
    """A rule play that also carries a stake (since Dec 18 a play with no calibrated stake is tracked only)."""
    return is_staked(row) and (meets_lucky(row) or meets_universal(row) or meets_lucky2(row))


# ---------------------------------------------------------------- calibration
# The scanner's win chances run a few points high, and the miss depends on the book: all-time, Novig plays came in
# 3.3 pts under prediction and retail plays 0.7 (recent windows differ, which is why this refits every scan).
# Every scan refits a correction from the last CAL_WINDOW_DAYS of graded plays: for each book group (Novig /
# retail) and side, (actual win rate - predicted), pulled toward that book group's gap, and the book group toward
# the overall gap, when the group is small (weight n / (n + CAL_SHRINK)).
# Since Dec 18 (batch 2) the calibrated probability sets the stake. Plays blocked by a structural gate are left out
# of the fit: they can't be staked, so they shouldn't move it.
CAL_WINDOW_DAYS = 28
CAL_SHRINK = 40              # plays; how strongly small groups lean on their parent group
CAL_MIN_EDGE = 3.5           # a play "passes calibration" at Cal Edge % >= this
CAL_TRACK_START = "2026-11-11"
CAL_MAX_CUT = 8.0            # pts; calibration only ever LOWERS a probability, by at most this much. A hot streak
                             # never raises stakes above the raw estimate, and a thin window can't zero everything
EXCHANGE_BOOKS = {"Novig"}   # calibrated as their own group


def cal_group(row):
    return "Novig" if (row.get("Bookmaker") or "").strip() in EXCHANGE_BOOKS else "Retail"


def _cal_excluded(row):
    """Rows that must not shape the calibration: gated or superseded rows, and (before Dec 18, when gates weren't
    logged) Novig fd plays the consensus refused to price, which the Novig agreement gate blocks now."""
    reason = (row.get("Skip Reason") or "").strip()
    if reason.startswith(("gate:", "superseded")):
        return True
    pre_batch2 = not (row.get("Raw Kelly Units") or "").strip()
    return (pre_batch2 and (row.get("Bookmaker") or "").strip() in EXCHANGE_BOOKS
            and (row.get("Method") or "").strip() == "fd" and not (row.get("Cons Edge %") or "").strip())


def fit_calibration(rows, today_iso):
    """Returns {"global": pts, "Novig": pts, "Retail": pts, (group, side): pts, "_n": {...}} in percentage points
    of win chance (actual minus predicted, clamped to [-CAL_MAX_CUT, 0]; negative = the scanner ran high)."""
    from datetime import date, timedelta as _td
    end = date.fromisoformat(today_iso)
    start = (end - _td(days=CAL_WINDOW_DAYS)).isoformat()
    use = []
    for r in rows:
        d = (r.get("Timestamp") or "")[:10]
        if not (start <= d < today_iso) or r.get("Result") not in ("WIN", "LOSS") or not r.get("Method"):
            continue
        if _cal_excluded(r):
            continue
        try:
            p = float(r.get("True Prob %") or "")
        except ValueError:
            continue
        use.append((cal_group(r), (r.get("Side") or "").strip(), p, 100.0 if r["Result"] == "WIN" else 0.0))
    cal = {"global": 0.0, "_n": {}}
    if not use:
        return cal
    # the overall gap is shrunk toward 0 too, so a near-empty window can't produce a huge correction
    glob = len(use) / (len(use) + CAL_SHRINK) * sum(w - p for _, _, p, w in use) / len(use)
    cal["global"] = glob
    by_group, by_key = {}, {}
    for grp, side, p, w in use:
        by_group.setdefault(grp, []).append(w - p)
        by_key.setdefault((grp, side), []).append(w - p)
    for grp, gaps in by_group.items():
        n = len(gaps)
        wt = n / (n + CAL_SHRINK)
        cal[grp] = wt * (sum(gaps) / n) + (1 - wt) * glob
        cal["_n"][grp] = n
    for key, gaps in by_key.items():
        n = len(gaps)
        wt = n / (n + CAL_SHRINK)
        cal[key] = wt * (sum(gaps) / n) + (1 - wt) * cal[key[0]]
        cal["_n"][key] = n
    for k in [k for k in cal if k != "_n"]:              # pool first, then clamp to [-CAL_MAX_CUT, 0]
        cal[k] = max(-CAL_MAX_CUT, min(0.0, cal[k]))
    return cal


def calibrated_prob_edge(row, cal):
    """(calibrated prob %, calibrated edge %) for a row, or (None, None)."""
    try:
        p = float(row.get("True Prob %") or "")
        odds = float(str(row.get("Odds") or "").replace("+", "").strip())
    except ValueError:
        return None, None
    grp = cal_group(row)
    adj = cal.get((grp, (row.get("Side") or "").strip()), cal.get(grp, cal.get("global", 0.0)))
    cp = min(98.0, max(2.0, p + adj))
    dec = odds / 100 + 1 if odds > 0 else 100 / -odds + 1
    return cp, (cp / 100 * dec - 1) * 100


def passes_calibration(row):
    try:
        return float(row.get("Cal Edge %") or "") >= CAL_MIN_EDGE
    except ValueError:
        return False


# ---------------------------------------------------------------- odds math
def american_to_prob(odds):
    odds = float(odds)
    if odds < 0:
        return -odds / (-odds + 100)
    return 100 / (odds + 100)


def american_to_decimal(odds):
    odds = float(odds)
    if odds > 0:
        return odds / 100 + 1
    return 100 / -odds + 1


def prob_to_american(prob):
    if prob is None or prob <= 0 or prob >= 1:
        return "N/A"
    if prob >= 0.5:
        return str(int(round(-100 * prob / (1 - prob))))
    return f"+{int(round(100 * (1 - prob) / prob))}"


def fmt_american(odds):
    odds = int(round(float(odds)))
    return f"+{odds}" if odds > 0 else str(odds)


def parse_american(s):
    return float(str(s).replace("+", "").strip())


def safe_float(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- time
def parse_iso(s):
    """Parse Odds API / ESPN / CSV timestamps. Naive values are treated as UTC."""
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- names
def normalize_name(name):
    if not name:
        return ""
    name = unicodedata.normalize("NFKD", str(name)).encode("ASCII", "ignore").decode("utf-8")
    name = name.lower()
    name = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", name)
    name = re.sub(r"[^a-z\s]", "", name)
    return " ".join(name.split())


def similarity(a, b):
    return SequenceMatcher(None, a, b).ratio()


def _first_names_compatible(a, b):
    # "nic"/"nicolas", "cam"/"cameron", or a near-identical spelling.
    # Rejects look-alikes such as "jalen"/"jaylin" (ratio ~0.73).
    return a.startswith(b) or b.startswith(a) or similarity(a, b) >= 0.8


def match_name(target, candidates):
    """
    Return the candidate that is the same person as `target`, or None.

    Exact normalized match always wins. Otherwise last names must match
    (or nearly), first names must be compatible, and the best match must be
    clearly better than the runner-up. Ambiguity returns None rather than
    guessing, because a wrong match is worse than a missed one.
    """
    tn = normalize_name(target)
    if not tn:
        return None
    tparts = tn.split()
    qualified = []
    for c in candidates:
        cn = normalize_name(c)
        if not cn:
            continue
        if cn == tn or cn.replace(" ", "") == tn.replace(" ", ""):
            return c  # also catches "Gilgeous-Alexander" vs "Gilgeous Alexander", "P.J." vs "PJ"
        cparts = cn.split()
        if len(tparts) < 2 or len(cparts) < 2:
            continue
        last_ok = tparts[-1] == cparts[-1] or similarity(tparts[-1], cparts[-1]) >= 0.85
        if last_ok and _first_names_compatible(tparts[0], cparts[0]):
            qualified.append((similarity(tn, cn), c))
    if not qualified:
        return None
    qualified.sort(key=lambda x: x[0], reverse=True)
    if len(qualified) > 1 and qualified[0][0] - qualified[1][0] < 0.05:
        return None
    return qualified[0][1]


# ---------------------------------------------------------------- csv
def load_rows(path=CSV_FILENAME):
    """Load the play log, migrating any older layout to FIELDNAMES.
    Old '=== RUN ===' separator rows are dropped."""
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return []
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            player = (r.get("Player") or "").strip()
            game = (r.get("Game") or "").strip()
            if not player or player.startswith("---") or game.startswith("==="):
                continue
            row = {k: (r.get(k) or "").strip() for k in FIELDNAMES}
            if row["Result"] not in GRADED:
                row["Result"] = "PENDING"
            if not row["Net Units"]:
                row["Net Units"] = "0.00"
            rows.append(row)
    return rows


def save_rows(rows, path=CSV_FILENAME):
    """Atomic write: a crash mid-write can't leave a half-written log."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def event_scope(row):
    """The game a logged play belongs to, for de-duplication: its Odds API Event ID, so a rematch on another
    date (same 'Away @ Home' text) counts as a separate game. Rows from before Event IDs were logged
    (Oct 1-5) fall back to game + scan date."""
    ev = (row.get("Event ID") or "").strip()
    if ev:
        return ev
    return f"{(row.get('Game') or '').strip().lower()}|{(row.get('Timestamp') or '')[:10]}"


def play_key(game, market, player, side, line, event=""):
    """Identity of one play. Pass `event` (an Event ID, see event_scope) so rematches stay apart: without it a
    play in an earlier meeting of the same two teams blocks the same player and line in every later meeting."""
    line_f = safe_float(line)
    line_s = f"{line_f:g}" if line_f is not None else str(line).strip()
    return (
        str(event).strip(),
        str(game).strip().lower(),
        str(market).strip().lower(),
        normalize_name(player),
        str(side).strip().lower(),
        line_s,
    )


# ---------------------------------------------------------------- Pinnacle shadow test
def withpin_view(row):
    """The row as the scanner would have logged it WITH Pinnacle in the fair price, for running the rule
    checks in that world. Returns the row itself when Pinnacle didn't post (same in both worlds), or None
    when the play wouldn't have been logged with Pinnacle."""
    if (row.get("Pin Posted") or "").strip() != "Y":
        return row
    if not (row.get("WithPin Method") or "").strip():
        return None
    v = dict(row)
    v["Method"] = row["WithPin Method"]
    v["True Prob %"] = row.get("WithPin Prob %", "")
    v["Edge %"] = row.get("WithPin Edge %", "")
    v["Cons Edge %"] = row.get("WithPin Cons Edge %", "")
    v["Fair Books"] = row.get("WithPin Fair Books", "")
    return v
