"""Player-prop projection model (NBA, NHL, NFL).

Shadow only: it is logged next to each play and shown in Discord, but it never changes which plays
are logged, staked or put on the bet list.

How a projection is built, from the player's own ESPN game log (most recent games first):
  1. Opportunity: expected minutes (NBA) or time on ice (NHL), a recency-weighted average that
     reacts faster than the rate does, so role changes show up quickly. NFL has no snap or route
     data in the game log, so NFL projects per game.
  2. Rate: the stat per minute (NBA/NHL), recency weighted (exponential, half-life in games).
  3. Mean = rate x expected minutes (or the weighted per-game average for NFL).
  4. Spread: the player's own game-to-game variation, shrunk toward a typical value for the market
     so a handful of games can't produce a wild number.
  5. Distribution -> probability:
       counts (rebounds, assists, threes, SOG, saves, receptions, attempts, NHL points) -> negative
       binomial (Poisson when the player is no streakier than Poisson);
       NBA points / PR / PRA and NFL pass yards -> normal;
       NFL rush and receiving yards -> gamma (right-skewed: a long play blows up the total).
     Probabilities exclude pushes, the same way devigged market prices do.

Pure math only: no network calls, so it can be tested offline. scanner.py feeds it the games.
"""
import math

# (family, market) -> (distribution, prior). Prior is variance/mean for counts, sd/mean otherwise.
SPEC = {
    ("basketball", "Points"): ("normal", 0.32),
    ("basketball", "Rebounds"): ("count", 1.25),
    ("basketball", "Assists"): ("count", 1.30),
    ("basketball", "Threes"): ("count", 1.35),
    ("basketball", "Points Rebounds"): ("normal", 0.28),
    ("basketball", "Points Rebounds Assists"): ("normal", 0.26),
    ("icehockey", "Points"): ("count", 1.05),
    ("icehockey", "Assists"): ("count", 1.00),
    ("icehockey", "Shots On Goal"): ("count", 1.20),
    ("icehockey", "Total Saves"): ("count", 1.80),
    ("americanfootball", "Pass Yds"): ("normal", 0.30),
    ("americanfootball", "Pass Attempts"): ("count", 1.50),
    ("americanfootball", "Rush Yds"): ("gamma", 0.55),
    ("americanfootball", "Rush Attempts"): ("count", 1.50),
    ("americanfootball", "Reception Yds"): ("gamma", 0.65),
    ("americanfootball", "Receptions"): ("count", 1.15),
}
MODEL_SPORTS = {"basketball_nba": "basketball", "icehockey_nhl": "icehockey", "americanfootball_nfl": "americanfootball"}
HALF_LIFE = {"basketball": 10, "icehockey": 12, "americanfootball": 5}     # games, for the rate
MIN_HALF_LIFE = {"basketball": 4, "icehockey": 5}                           # games, for minutes / TOI
MIN_GAMES = {"basketball": 5, "icehockey": 6, "americanfootball": 3}
MAX_GAMES = {"basketball": 30, "icehockey": 30, "americanfootball": 17}
PRIOR_STRENGTH = 8      # games' worth of weight the market-typical spread gets
PROB_CLAMP = (0.02, 0.98)
MODEL_VERSION = "v2"

# Live settings (backtest_model.py tests every combination; flip these if it shows a version is better).
USE_HURDLE = True       # NFL rush/receiving yards: chance of a zero (or negative) game, then a gamma for the rest
USE_SPLIT_VAR = False   # NBA/NHL: build the spread from minutes variance + per-minute rate variance separately
# Hurdle: typical share of games at <= 0 yards for the players who get these props, and its weight in games
HURDLE_PRIOR = {"Reception Yds": 0.06, "Rush Yds": 0.05}
HURDLE_PRIOR_STRENGTH = 4


def family(sport_key):
    return MODEL_SPORTS.get(sport_key)


def supports(sport_key, market):
    fam = family(sport_key)
    return bool(fam) and (fam, market) in SPEC


# ------------------------------------------------------------------ distributions
def _norm_cdf(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _nb_cdf(k, mean, phi):
    """P(X <= k) for a negative binomial with this mean and variance/mean ratio (Poisson if phi ~ 1)."""
    if k < 0:
        return 0.0
    if mean <= 0:
        return 1.0
    if phi <= 1.0001:
        pmf = math.exp(-mean)
        total = pmf
        for i in range(1, int(k) + 1):
            pmf *= mean / i
            total += pmf
        return min(total, 1.0)
    r = mean / (phi - 1.0)
    p = r / (r + mean)
    pmf = math.exp(r * math.log(p))
    total = pmf
    for i in range(int(k)):
        pmf *= (i + r) / (i + 1) * (1.0 - p)
        total += pmf
    return min(total, 1.0)


def _gammainc_lower(a, x):
    """Regularized lower incomplete gamma P(a, x)."""
    if x <= 0:
        return 0.0
    gln = math.lgamma(a)
    if x < a + 1.0:                                   # series
        ap, s, d = a, 1.0 / a, 1.0 / a
        for _ in range(500):
            ap += 1.0
            d *= x / ap
            s += d
            if abs(d) < abs(s) * 1e-12:
                break
        return s * math.exp(-x + a * math.log(x) - gln)
    b, c, d = x + 1.0 - a, 1.0 / 1e-300, 1.0 / (x + 1.0 - a)   # continued fraction
    h = d
    for i in range(1, 500):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = 1e-300 if abs(d) < 1e-300 else d
        c = b + an / c
        c = 1e-300 if abs(c) < 1e-300 else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return 1.0 - math.exp(-x + a * math.log(x) - gln) * h


def _cuts(line):
    """Whole-number stats: over needs >= over_cut, under needs <= under_cut; on a whole-number line the
    line itself is a push."""
    if line == math.floor(line):
        return int(line) + 1, int(line) - 1
    return math.ceil(line), math.floor(line)


def side_probs_raw(dist, mean, spread, line, p0=0.0):
    """(P(over), P(under), P(push)) before any normalization or clamp. p0 = hurdle chance of <= 0 (gamma only)."""
    over_cut, under_cut = _cuts(line)
    if dist == "count":
        under = _nb_cdf(under_cut, mean, spread)
        over = 1.0 - _nb_cdf(over_cut - 1, mean, spread)
    elif dist == "normal":
        sd = max(spread * mean, 0.5)
        under = _norm_cdf((under_cut + 0.5 - mean) / sd)
        over = 1.0 - _norm_cdf((over_cut - 0.5 - mean) / sd)
    else:                                             # gamma, optionally with a hurdle at zero
        pos_mean = mean / (1.0 - p0) if p0 < 1 else 0.0
        if pos_mean <= 0:
            under, over = 1.0, 0.0
        else:
            shape, scale = 1.0 / spread ** 2, pos_mean * spread ** 2
            cdf = lambda t: p0 + (1.0 - p0) * _gammainc_lower(shape, t / scale) if t > 0 else p0
            under = cdf(under_cut + 0.5) if under_cut >= 0 else 0.0
            over = 1.0 - cdf(over_cut - 0.5)
    under, over = max(under, 0.0), max(over, 0.0)
    return over, under, max(1.0 - over - under, 0.0)


def side_probs(dist, mean, spread, line, p0=0.0):
    """(P(over), P(under)) with pushes removed: the scale devigged market prices use."""
    over, under, _ = side_probs_raw(dist, mean, spread, line, p0)
    total = over + under
    if total <= 0:
        return None
    return over / total, under / total


def expected_value(p_win, p_push, decimal_odds):
    """EV per 1 unit staked, with pushes refunded (not counted as losses)."""
    return p_win * decimal_odds + p_push - 1.0


# ------------------------------------------------------------------ projection
def _wmean(w, xs):
    return sum(a * b for a, b in zip(w, xs)) / sum(w)


def _wvar(w, xs):
    m = _wmean(w, xs)
    sw = sum(w)
    n_eff = sw ** 2 / sum(a * a for a in w)
    return sum(a * (b - m) ** 2 for a, b in zip(w, xs)) / sw * n_eff / max(n_eff - 1, 1)


def project(games, sport_key, market, line, hurdle=None, split_var=None):
    """games: list of (value, minutes or None), most recent first, DNPs already removed.
    hurdle / split_var default to USE_HURDLE / USE_SPLIT_VAR (the backtest passes them explicitly).
    Returns None when there isn't enough data, else a dict with:
      proj, p_over, p_under (pushes removed, clamped; these two always add to 1),
      p_over_raw, p_under_raw, p_push (unclamped), games, n_eff, spread, dist, p0, minutes, version."""
    hurdle = USE_HURDLE if hurdle is None else hurdle
    split_var = USE_SPLIT_VAR if split_var is None else split_var
    fam = family(sport_key)
    spec = SPEC.get((fam, market)) if fam else None
    if not spec or line is None:
        return None
    dist, prior = spec
    games = [(float(v), m) for v, m in games if v is not None][:MAX_GAMES[fam]]
    n = len(games)
    if n < MIN_GAMES[fam]:
        return None
    xs = [v for v, _ in games]
    w = [0.5 ** (i / HALF_LIFE[fam]) for i in range(n)]
    sw = sum(w)
    n_eff = sw ** 2 / sum(x * x for x in w)

    mins = [m for _, m in games]
    has_min = fam in MIN_HALF_LIFE and all(m is not None and m > 0 for m in mins)
    exp_min = None
    if has_min:
        wm = [0.5 ** (i / MIN_HALF_LIFE[fam]) for i in range(n)]
        exp_min = _wmean(wm, mins)
        rate = sum(a * b for a, b in zip(w, xs)) / sum(a * b for a, b in zip(w, mins))
        mean = rate * exp_min
    else:
        mean = _wmean(w, xs)

    # spread: variance of the stat, either straight from past totals (v1) or built from
    # minutes variance and per-minute rate variance (split): Var(Y) = M^2 Var(R) + R^2 Var(M) + Var(R) Var(M)
    if split_var and has_min:
        rates = [x / m for x, m in zip(xs, mins)]
        var_r, var_m = _wvar(w, rates), _wvar(wm, mins)
        var = exp_min ** 2 * var_r + rate ** 2 * var_m + var_r * var_m
        base = mean
    else:
        var = _wvar(w, xs)
        base = _wmean(w, xs)

    p0 = 0.0
    if dist == "gamma" and hurdle:
        obs0 = _wmean(w, [1.0 if x <= 0 else 0.0 for x in xs])
        pr0 = HURDLE_PRIOR.get(market, 0.05)
        p0 = (n_eff * obs0 + HURDLE_PRIOR_STRENGTH * pr0) / (n_eff + HURDLE_PRIOR_STRENGTH)
        pos = [(a, x) for a, x in zip(w, xs) if x > 0]
        if len(pos) >= 3:                              # spread of the non-zero games only
            pw, px = [a for a, _ in pos], [x for _, x in pos]
            var, base = _wvar(pw, px), _wmean(pw, px)

    if dist == "count":
        obs = var / base if base > 0 else prior
        spread = min(max((n_eff * obs + PRIOR_STRENGTH * prior) / (n_eff + PRIOR_STRENGTH), 1.0), 3.0)
    else:
        obs = math.sqrt(var) / base if base > 0 else prior
        spread = min(max((n_eff * obs + PRIOR_STRENGTH * prior) / (n_eff + PRIOR_STRENGTH), 0.12), 1.2)

    if mean <= 0:
        over_raw, under_raw, push = 0.0, 1.0, 0.0
    else:
        over_raw, under_raw, push = side_probs_raw(dist, mean, spread, line, p0)
    total = over_raw + under_raw
    if total <= 0:
        return None
    lo, hi = PROB_CLAMP
    p_over = min(max(over_raw / total, lo), hi)
    return {"proj": mean, "p_over": p_over, "p_under": 1.0 - p_over,
            "p_over_raw": over_raw, "p_under_raw": under_raw, "p_push": push,
            "games": n, "n_eff": n_eff, "spread": spread, "dist": dist, "p0": p0,
            "minutes": exp_min, "version": MODEL_VERSION + ("h" if p0 else "") + ("s" if split_var and has_min else "")}
