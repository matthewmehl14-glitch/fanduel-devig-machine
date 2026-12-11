"""
Manual daily summary of all bet-list plays logged so far today (0 Odds API credits).

Reads ev_plays_log.csv, filters to today's Central Time date (or --date / SUMMARY_DATE),
groups plays in priority order:
  1. 🍀 Lucky Charm Unders
  2. 🌎 Universal Sharp Unders
  3. 📈 Lucky Charm 2.0 + Strict Retail Unders
and posts a clean digest to Discord (plus prints it to stdout).

Usage:
  python daily_summary.py
  python daily_summary.py --upcoming-only
  python daily_summary.py --date 2026-12-10
"""
import argparse
import os
from datetime import datetime, timezone

import requests

from common import (
    CT, CSV_FILENAME, american_to_prob, load_rows, meets_bet_list,
    meets_lucky, meets_lucky2, meets_universal, parse_american, parse_iso,
)

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")
DIGEST_BUDGET = 3500   # max UTF-16 code units per Discord embed description (limit is 4,096)


def _short_side(r):
    return f"{'U' if r['Side'] == 'Under' else 'O'} {r['Line']} {r['Market']}"


def _odds_pct(odds):
    try:
        return f"{odds} ({american_to_prob(parse_american(odds)) * 100:.0f}%)"
    except (TypeError, ValueError, ZeroDivisionError):
        return str(odds)


def _method_word(r):
    if r.get("Method") == "fd":
        return "FD" if (r.get("Cons Edge %") or "").strip() else "FD SOLO"
    return {"both": "BOTH", "consensus": "CONS"}.get(r.get("Method"), "")


def _fmt_start(commence):
    dt = parse_iso(commence)
    if dt is None:
        return ""
    ct = dt.astimezone(CT)
    return f"{ct.strftime('%a')} {ct.strftime('%I:%M %p').lstrip('0')} CT"


def _fmt_logged(ts):
    try:
        dt = datetime.strptime((ts or "")[:19], "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return ""


def _status_badge(r, now_utc):
    res = (r.get("Result") or "").strip().upper()
    if res == "WIN":
        return f"✅ WIN ({float(r.get('Net Units') or 0):+.2f}u)"
    if res == "LOSS":
        return f"❌ LOSS ({float(r.get('Net Units') or 0):+.2f}u)"
    if res == "PUSH":
        return "➖ PUSH"
    if res == "VOID":
        return "⚪ VOID"
    start = parse_iso(r.get("Commence Time"))
    if start is not None and start <= now_utc:
        return "🔒 Started"
    return "🟢 Pregame"


def _is_upcoming(r, now_utc):
    if (r.get("Result") or "").strip().upper() in ("WIN", "LOSS", "PUSH", "VOID"):
        return False
    start = parse_iso(r.get("Commence Time"))
    return start is None or start > now_utc


def _move_bit(r):
    """Show latest observed price/line if it moved since logging."""
    last = (r.get("Last Seen Odds") or "").strip()
    close = (r.get("Close Odds") or "").strip()
    logged = (r.get("Odds") or "").strip()
    if last.startswith("line:"):
        return f" • moved to line {last[5:]}"
    latest = last or close
    if latest and logged and latest != logged:
        return f" • now {latest}"
    return ""


def _u16(text):
    return len(text.encode("utf-16-le")) // 2


def build_summary_embeds(all_rows, target_date, upcoming_only=False, now_utc=None):
    """Build Discord embed payload(s) + plain text for `target_date` (YYYY-MM-DD, CT)."""
    now_utc = now_utc or datetime.now(timezone.utc)
    now_ct = now_utc.astimezone(CT)
    day_rows = [r for r in all_rows if (r.get("Timestamp") or "")[:10] == target_date]
    bet_all = [r for r in day_rows if meets_bet_list(r)]
    bet_rows = [r for r in bet_all if _is_upcoming(r, now_utc)] if upcoming_only else bet_all

    label = datetime.strptime(target_date, "%Y-%m-%d").strftime("%a %b %-d")
    mode_tag = " (Pregame Only)" if upcoming_only else ""

    if not bet_rows:
        note = (
            f"No upcoming pregame bet-list plays left for {label} "
            f"({len(bet_all)} total bet-list play{'s' if len(bet_all) != 1 else ''} logged today)."
            if upcoming_only and bet_all
            else f"No bet-list plays logged for {label} yet ({len(day_rows)} raw rows logged)."
        )
        embed = {
            "title": f"📋 Daily Summary — {label}{mode_tag}",
            "description": note,
            "color": 0x808080,
            "footer": {"text": f"0 Odds API credits used • Generated {now_ct.strftime('%Y-%m-%d %H:%M:%S')} CT"},
        }
        return [embed], f"{embed['title']}\n{note}"

    # Priority sections (each play appears once under its first matching section)
    sort_key = lambda r: (0 if _is_upcoming(r, now_utc) else 1, r.get("Commence Time") or "", -float(r.get("Edge %") or 0))
    focus = sorted([r for r in bet_rows if meets_lucky(r)], key=sort_key)
    univ = sorted([r for r in bet_rows if not meets_lucky(r) and meets_universal(r)], key=sort_key)
    lucky2 = sorted([r for r in bet_rows if not meets_lucky(r) and not meets_universal(r) and meets_lucky2(r)], key=sort_key)

    n_lucky_all = sum(meets_lucky(r) for r in bet_rows)
    n_univ_all = sum(meets_universal(r) for r in bet_rows)
    n_lucky2_all = sum(meets_lucky2(r) for r in bet_rows)
    n_bet = len(bet_rows)
    n_pre = sum(_is_upcoming(r, now_utc) for r in bet_rows)
    n_started = sum(not _is_upcoming(r, now_utc) and (r.get("Result") or "PENDING") == "PENDING" for r in bet_rows)
    n_settled = sum((r.get("Result") or "") in ("WIN", "LOSS", "PUSH", "VOID") for r in bet_rows)

    tag_rules = [("🍀", meets_lucky), ("🌎", meets_universal), ("📈", meets_lucky2)]

    def detail(r, emoji):
        also = "".join(e for e, f in tag_rules if e != emoji and f(r))
        status = _status_badge(r, now_utc)
        logged_at = _fmt_logged(r.get("Timestamp"))
        log_bit = f" • logged {logged_at}" if logged_at else ""
        return (
            f"{emoji} **{r['Player']}** {_short_side(r)} • {status}\n"
            f"**{_odds_pct(r['Odds'])} @ {r['Bookmaker']}** • **{r['Kelly Units']}u (${r['Bet Amount']})** • "
            f"edge {float(r['Edge %']):.2f}% • {_method_word(r)}{_move_bit(r)}\n"
            f"{r['Game']} • 🕒 {_fmt_start(r['Commence Time'])}{log_bit}" + (f" • also {also}" if also else "")
        )

    entries = []
    if focus:
        entries.append((f"**🍀 LUCKY CHARM UNDERS — {len(focus)} play{'s' if len(focus) != 1 else ''}**", False))
        entries += [(detail(r, "🍀"), True) for r in focus]
    else:
        entries.append(("**🍀 No Lucky Charm plays**", False))
    if univ:
        entries.append((f"**🌎 UNIVERSAL SHARP UNDERS — {len(univ)} play{'s' if len(univ) != 1 else ''}**", False))
        entries += [(detail(r, "🌎"), True) for r in univ]
    if lucky2:
        entries.append((f"**📈 LUCKY CHARM 2.0 + STRICT RETAIL — {len(lucky2)} play{'s' if len(lucky2) != 1 else ''}**", False))
        entries += [(detail(r, "📈"), True) for r in lucky2]

    status_bits = [f"🟢 {n_pre} pregame"]
    if n_started:
        status_bits.append(f"🔒 {n_started} started")
    if n_settled:
        w = sum(r.get("Result") == "WIN" for r in bet_rows)
        l = sum(r.get("Result") == "LOSS" for r in bet_rows)
        net = sum(float(r.get("Net Units") or 0) for r in bet_rows if r.get("Result") in ("WIN", "LOSS", "PUSH"))
        status_bits.append(f"🏁 {n_settled} settled ({w}-{l}, {net:+.2f}u)")
    header = f"**{n_bet} unique bet-list play{'s' if n_bet != 1 else ''}** ({' • '.join(status_bits)})\n\n"

    pages, cur, size = [], [], _u16(header)
    for text, is_play in entries:
        sep = "\n\n"
        add = _u16(text) + len(sep)
        if cur and size + add > DIGEST_BUDGET:
            pages.append(cur)
            cur, size = [], 0
        cur.append((text, is_play, sep))
        size += add
    if cur:
        pages.append(cur)

    title_base = (
        f"📋 {label}{mode_tag} — 🍀 {n_lucky_all} Lucky • 🌎 {n_univ_all} Universal • 📈 {n_lucky2_all} Lucky 2.0"
    )
    embeds, text_parts = [], []
    first = 1
    for i, page in enumerate(pages):
        body = "".join(("" if j == 0 else sep) + text for j, (text, _, sep) in enumerate(page))
        n_plays = sum(p for _, p, _ in page)
        last = first + n_plays - 1
        part = f" (Part {i + 1}/{len(pages)})" if len(pages) > 1 else ""
        desc = (header if i == 0 else "") + body
        embeds.append({
            "title": title_base + part,
            "description": desc,
            "color": 0x2ECC71 if focus else (0x3498DB if univ else 0x9B59B6),
            "footer": {
                "text": (
                    (f"Plays {first}–{last} of {n_bet} • " if n_plays else "")
                    + f"0 credits used • Generated {now_ct.strftime('%Y-%m-%d %H:%M:%S')} CT"
                )
            },
        })
        text_parts.append(f"{title_base}{part}\n{desc}")
        first = last + 1 if n_plays else first
    return embeds, "\n\n".join(text_parts)


def run():
    parser = argparse.ArgumentParser(description="Post a daily summary of bet-list plays to Discord.")
    parser.add_argument("--date", default=os.environ.get("SUMMARY_DATE", "").strip(),
                        help="Date in YYYY-MM-DD (Central Time). Defaults to today.")
    parser.add_argument("--upcoming-only", action="store_true",
                        default=os.environ.get("UPCOMING_ONLY", "").strip().lower() in ("1", "true", "yes"),
                        help="Only include games that have not started yet.")
    parser.add_argument("--csv", default=CSV_FILENAME, help="Path to play log CSV.")
    parser.add_argument("--dry-run", action="store_true", help="Print summary without posting to Discord.")
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    target_date = args.date or now_utc.astimezone(CT).strftime("%Y-%m-%d")
    rows = load_rows(args.csv)
    embeds, plain = build_summary_embeds(rows, target_date, upcoming_only=args.upcoming_only, now_utc=now_utc)
    print(plain)

    if args.dry_run or not DISCORD_WEBHOOK_URL:
        if not args.dry_run and not DISCORD_WEBHOOK_URL:
            print("\n(DISCORD_WEBHOOK_URL not set; printed locally only.)")
        return

    for i, embed in enumerate(embeds, 1):
        try:
            resp = requests.post(DISCORD_WEBHOOK_URL, json={"embeds": [embed]}, timeout=10)
            if resp.status_code >= 300:
                print(f"Discord rejected summary part {i}: {resp.status_code} {resp.text[:200]}")
        except requests.RequestException as e:
            print(f"Discord error: {e}")


if __name__ == "__main__":
    run()
