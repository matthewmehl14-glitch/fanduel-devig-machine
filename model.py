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


def side_probs(dist, mean, spread, line):
    """(P(over), P(under)) with pushes removed. Stats are whole numbers, so lines use a continuity edge."""
    lo, hi = math.floor(line), math.ceil(line)        # over needs >= floor+1, under needs <= ceil-1
    if line == lo:                                    # whole-number line: lo == hi == line
        over_cut, under_cut = line + 1, line - 1
    else:
        over_cut, under_cut = hi, lo
    if dist == "count":
        under = _nb_cdf(under_cut, mean, spread)
        over = 1.0 - _nb_cdf(over_cut - 1, mean, spread)
    elif dist == "normal":
        sd = max(spread * mean, 0.5)
        under = _norm_cdf((under_cut + 0.5 - mean) / sd)
        over = 1.0 - _norm_cdf((over_cut - 0.5 - mean) / sd)
    else:                                             # gamma
        shape, scale = 1.0 / spread ** 2, mean * spread ** 2
        under = _gammainc_lower(shape, max(under_cut + 0.5, 0) / scale)
        over = 1.0 - _gammainc_lower(shape, max(over_cut - 0.5, 0) / scale)
    total = over + under
    if total <= 0:
        return None
    return over / total, under / total


# ------------------------------------------------------------------ projection
def project(games, sport_key, market, line):
    """games: list of (value, minutes or None), most recent first, DNPs already removed.
    Returns {"proj", "p_over", "p_under", "games", "spread", "dist"} or None when there isn't enough data."""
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
    if fam in MIN_HALF_LIFE and all(m is not None and m > 0 for m in mins):
        wm = [0.5 ** (i / MIN_HALF_LIFE[fam]) for i in range(n)]
        exp_min = sum(a * b for a, b in zip(wm, mins)) / sum(wm)
        rate = sum(a * b for a, b in zip(w, xs)) / sum(a * b for a, b in zip(w, mins))
        mean = rate * exp_min
    else:
        mean = sum(a * b for a, b in zip(w, xs)) / sw

    wmean = sum(a * b for a, b in zip(w, xs)) / sw
    var = sum(a * (b - wmean) ** 2 for a, b in zip(w, xs)) / sw * n_eff / max(n_eff - 1, 1)
    if dist == "count":
        obs = var / wmean if wmean > 0 else prior
        spread = min(max((n_eff * obs + PRIOR_STRENGTH * prior) / (n_eff + PRIOR_STRENGTH), 1.0), 3.0)
    else:
        obs = math.sqrt(var) / wmean if wmean > 0 else prior
        spread = min(max((n_eff * obs + PRIOR_STRENGTH * prior) / (n_eff + PRIOR_STRENGTH), 0.12), 1.2)

    if mean <= 0:
        p_over, p_under = 0.0, 1.0
    else:
        probs = side_probs(dist, mean, spread, line)
        if probs is None:
            return None
        p_over, p_under = probs
    lo, hi = PROB_CLAMP
    p_over = min(max(p_over, lo), hi)
    return {"proj": mean, "p_over": p_over, "p_under": 1.0 - p_over, "games": n, "spread": spread, "dist": dist}
