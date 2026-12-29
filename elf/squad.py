"""My team: player verdicts and suggested trades for the next round."""

import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from .coach import rank_coaches
from .db import get_meta, set_meta
from .model import (
    DOUBT_CHANCE,
    POSITIONS,
    STATUSES,
    Data,
    Params,
    Projection,
    project_round,
)

SLOTS = {"Guard": 4, "Forward": 4, "Center": 2}
FORMATIONS = ((2, 2, 1), (1, 2, 2), (2, 1, 2), (1, 3, 1), (3, 1, 1))
WEIGHTS = (1.0, 0.5, 0.25)  # a trade pays off in later rounds too, but less and less
MIN_GAIN = 1.0  # a trade must bring at least this many points per round
MAX_SAME_CLUB = 6
BEAM = 14


@dataclass
class Squad:
    """The user's saved team."""

    players: list[str]
    coach: str
    bank: float


@dataclass
class Advice:
    """Verdict on one player and replacements for them."""

    player: str
    verdict: str
    reasons: list[str]
    value: float
    price: float | None
    proj: Projection | None
    options: list[tuple[str, float, float | None]] = field(default_factory=list)


@dataclass
class Swap:
    """One trade; for a coach ``out`` and ``into`` are team codes."""

    pos: str
    out: str
    into: str
    gain: float  # difference in expected points for that slot, per round
    cost: float


@dataclass
class Plan:
    """Suggested trades for a round."""

    round: int
    advice: list[Advice] = field(default_factory=list)
    swaps: list[Swap] = field(default_factory=list)
    gain: float = 0.0
    bank_after: float = 0.0
    problems: list[str] = field(default_factory=list)
    players: list[str] = field(default_factory=list)  # the whole squad after the trades
    coach: str = ""
    steps: list[tuple[int, float]] = field(default_factory=list)  # trades used and total gain


def get_squad(con: sqlite3.Connection) -> Squad:
    """Load the saved team."""
    return Squad(
        [r["player"] for r in con.execute("SELECT player FROM squad ORDER BY rowid")],
        get_meta(con, "squad_coach"), float(get_meta(con, "squad_bank", "0")),
    )


def save_squad(con: sqlite3.Connection, squad: Squad) -> None:
    """Save the team."""
    if len(set(squad.players)) != len(squad.players):
        raise ValueError("the same player is selected twice")
    if not 0 <= squad.bank < 200:
        raise ValueError("invalid amount of remaining credits")
    with con:
        con.execute("DELETE FROM squad")
        con.executemany("INSERT INTO squad VALUES (?)", [(p,) for p in squad.players])
    set_meta(con, "squad_coach", squad.coach)
    set_meta(con, "squad_bank", str(squad.bank))


def coach_prices(con: sqlite3.Connection) -> dict[str, float]:
    """Entered coach prices per team."""
    return {r["team"]: r["price"]
            for r in con.execute("SELECT * FROM coaches WHERE price IS NOT NULL")}


def lineup_value(values: dict[str, list[float]]) -> float:
    """Best total: starting five and sixth man 100%, captain 2x, the rest 50%."""
    ordered = {p: sorted(values[p], reverse=True) for p in POSITIONS}
    best = float("-inf")
    for shape in FORMATIONS:
        start, rest = [], []
        for pos, n in zip(POSITIONS, shape, strict=True):
            start += ordered[pos][:n]
            rest += ordered[pos][n:]
        if start and rest:
            best = max(best, sum(start) + max(start) + max(rest) / 2 + sum(rest) / 2)
    return best


class Values:
    """Expected points of players and coaches in the coming rounds."""

    def __init__(self, data: Data, rnd: int, params: Params | None, horizon: int = len(WEIGHTS)):
        last = max((g.round for g in data.games), default=rnd)
        rounds = [r for r in range(rnd, rnd + horizon) if r <= last]
        total = sum(WEIGHTS[: len(rounds)])
        self.weights = [w / total for w in WEIGHTS[: len(rounds)]]
        self.now: dict[str, Projection] = {}
        self.players: list[dict[str, float]] = []
        self.coaches: list[dict[str, float]] = []
        for i, r in enumerate(rounds):
            projections = project_round(data, r, params=params)
            if i == 0:
                self.now = {p.player: p for p in projections}
            # A doubt is about this round only; later the usual role applies again.
            self.players.append({
                p.player: p.fantasy * min(1.0, p.play / DOUBT_CHANCE)
                if i and p.status == "doubt" else p.expected for p in projections
            })
            self.coaches.append({c.team: c.expected for c in rank_coaches(data, r)})

    def player(self, code: str) -> float:
        return sum(w * v.get(code, 0.0) for w, v in zip(self.weights, self.players, strict=True))

    def coach(self, team: str) -> float:
        return sum(w * v.get(team, 0.0) for w, v in zip(self.weights, self.coaches, strict=True))

    def team(self, data: Data, players: frozenset[str], coach: str) -> float:
        total = self.coach(coach)
        for w, v in zip(self.weights, self.players, strict=True):
            by_pos: dict[str, list[float]] = {p: [] for p in POSITIONS}
            for code in players:
                by_pos[data.pos[code]].append(v.get(code, 0.0))
            total += w * lineup_value(by_pos)
        return total


def _judge(data: Data, code: str, values: Values) -> tuple[str, list[str]]:
    """Replace, consider or keep, with reasons."""
    p = values.now.get(code)
    if p is None:
        status = data.statuses.get(code)
        return "replace", [f"Status: {STATUSES[status]}" if status else "Not in the rotation"]
    doubts = []
    if p.status == "doubt":
        doubts.append("Doubtful for this round")
    if p.missed:
        doubts.append(f"Games missed in a row: {p.missed}")
    if p.play < 0.8 and p.status != "doubt":
        doubts.append(f"Not used in every game: {100 * p.play:.0f}% chance of playing")
    if p.minutes < 12:
        doubts.append(f"Low minutes: about {p.minutes:.0f} min")
    if p.d_l5 <= 0.90 and p.d_season <= 0.95:
        doubts.append(f"Tough matchup ({p.opp}): L5 {p.d_l5:.2f}, season {p.d_season:.2f}")
    if p.fantasy < p.average - 2:
        doubts.append(f"Projection {p.fantasy:.0f} is below the average of {p.average:.0f}")
    return ("consider", doubts) if doubts else ("keep", p.reasons[:2])


def plan(
    con: sqlite3.Connection, data: Data, rnd: int, limit: int = 4, params: Params | None = None
) -> Plan:
    """Rate the team and find the best package of trades (players and coach together).

    Parameters
    ----------
    limit : int
        Number of trades allowed; changing the coach counts as one.
    """
    squad, result, values = get_squad(con), Plan(rnd), Values(data, rnd, params)
    owned = [p for p in squad.players if p in data.pos]
    if not owned:
        return result
    price = {p: data.price(p) for p in data.names}
    cprice = coach_prices(con)
    ranked = sorted(values.now, key=lambda p: -values.player(p))
    for code in owned:
        verdict, reasons = _judge(data, code, values)
        mine, worth = price[code], values.player(code)
        options = [
            (p, values.player(p), price[p]) for p in ranked
            if p not in owned and data.pos[p] == data.pos[code] and values.player(p) > worth
            and values.now[p].status != "doubt"
            and (mine is None or price[p] is None or price[p] <= mine + squad.bank + 1e-9)
        ][:3]
        result.advice.append(
            Advice(code, verdict, reasons, worth, mine, values.now.get(code), options)
        )
    order = {"replace": 0, "consider": 1, "keep": 2}
    result.advice.sort(key=lambda a: (order[a.verdict], a.value))

    counts = Counter(data.pos[p] for p in owned)
    if counts != Counter(SLOTS) or not squad.coach:
        result.problems.append("The team needs 4 guards, 4 forwards, 2 centers and a coach.")
        return result
    missing = [data.names[p] for p in owned if price[p] is None]
    if squad.coach not in cprice:
        missing.append(f"coach ({squad.coach})")
    if missing:
        result.problems.append("Prices missing for the trade package: " + "; ".join(missing))
        return result
    _search(data, squad, frozenset(owned), values, price, cprice, limit, result)
    return result


def _search(
    data: Data, squad: Squad, owned: frozenset[str], values: Values,
    price: dict[str, float | None], cprice: dict[str, float], limit: int, result: Plan,
) -> None:
    """Beam search with a limited number of states; the budget is checked for the whole package."""
    pool: dict[str, list[str]] = {}
    for pos in POSITIONS:
        fit = [p for p, v in values.now.items()
               if p not in owned and data.pos[p] == pos and price[p] is not None
               and v.status != "doubt" and values.player(p) > 0]
        by_value = sorted(fit, key=lambda p: -values.player(p))[:18]
        by_ratio = sorted(fit, key=lambda p: -values.player(p) / (price[p] or 1.0))[:10]
        pool[pos] = list(dict.fromkeys(by_value + by_ratio))
    if not any(pool.values()) and len(cprice) < 2:
        result.problems.append("Enter prices for at least a few candidates to build a package.")
        return
    club = {p: v.team for p, v in values.now.items()}
    start = (owned, squad.coach, round(squad.bank, 1))
    base = values.team(data, owned, squad.coach)
    states = {start[:2]: (base, start[2])}
    best = [(base, *start)]
    for _ in range(limit):
        found: dict[tuple[frozenset[str], str], tuple[float, float]] = {}
        for (players, coach), (_, bank) in states.items():
            moves = [((players - {out}) | {into}, coach, bank + price[out] - price[into])
                     for out in players & owned for into in pool[data.pos[out]]
                     if into not in players]
            if coach == squad.coach:
                moves += [(players, t, bank + cprice[coach] - p)
                          for t, p in cprice.items() if t != coach]
            for new, c, left in moves:
                if (new, c) in found:
                    continue
                clubs = Counter(club[p] for p in new if p in club)
                if clubs and max(clubs.values()) > MAX_SAME_CLUB:
                    continue
                found[(new, c)] = (values.team(data, new, c), round(left, 1))
        if not found:
            break
        ok = sorted(((v, k[0], k[1], b) for k, (v, b) in found.items() if b >= 0),
                    key=lambda s: -s[0])
        best.append(ok[0] if ok else best[-1])
        # Some slots go to more expensive states: the next trade may bring the budget back.
        debt = sorted(((v + 1.5 * b, k[0], k[1], b, v) for k, (v, b) in found.items() if b < 0),
                      key=lambda s: -s[0])[:BEAM // 2]
        states = {(p, c): (v, b) for v, p, c, b in ok[:BEAM]}
        states |= {(p, c): (v, b) for _, p, c, b, v in debt}
    # Every additional trade has to justify itself.
    chosen = best[0]
    for n, state in enumerate(best[1:], 1):
        used = len(owned - chosen[1]) + (chosen[2] != squad.coach)
        if state[0] - chosen[0] >= MIN_GAIN * (n - used):
            chosen = state
    _, players, coach, result.bank_after = chosen
    result.gain = chosen[0] - base
    # What each number of trades would bring, so the user can hold some back.
    result.steps = [(n, state[0] - base) for n, state in enumerate(best) if n]
    result.players, result.coach = sorted(players), coach
    result.swaps = swaps(data, squad, players, coach, values, price, cprice)


def swaps(
    data: Data, squad: Squad, players: frozenset[str], coach: str, values: Values,
    price: dict[str, float | None], cprice: dict[str, float],
) -> list[Swap]:
    """Trades that turn the saved team into ``players`` and ``coach``, best first."""
    owned, result = frozenset(p for p in squad.players if p in data.pos), []
    for pos in POSITIONS:
        outs = sorted((p for p in owned - players if data.pos[p] == pos), key=values.player)
        ins = sorted((p for p in players - owned if data.pos[p] == pos), key=values.player)
        result += [
            Swap(pos, o, i, values.player(i) - values.player(o), price[i] - price[o])
            for o, i in zip(outs, ins, strict=True)
        ]
    if coach != squad.coach:
        result.append(Swap("Coach", squad.coach, coach,
                           values.coach(coach) - values.coach(squad.coach),
                           cprice[coach] - cprice[squad.coach]))
    return sorted(result, key=lambda s: -s.gain)
