"""Build the best team from scratch for a budget.

The exact problem is a knapsack with positions, formations, a captain and a club limit. Many good
starting teams are found by charging a varying price per credit, and each is then improved by
replacing one or two members at a time until nothing helps.
"""

import sqlite3
from collections import Counter
from dataclasses import dataclass, replace
from itertools import combinations

from .model import POSITIONS, Data, Params
from .squad import (
    FORMATIONS,
    MAX_SAME_CLUB,
    SLOTS,
    Plan,
    Values,
    coach_prices,
    get_squad,
    plan,
    swaps,
)

COACH = "Coach"
STARTS = 18  # starting teams improved by single replacements
FINALISTS = 3  # the best of them, improved also by pairs
RATES = [x / 20 for x in range(0, 61, 2)]  # points charged per credit


@dataclass
class Built:
    """The best team found for a budget."""

    players: list[str]
    coach: str
    value: float  # expected points: captain 2x, bench 50%, coach included
    cost: float


@dataclass(frozen=True)
class _Item:
    code: str
    pos: str
    price: int  # in tenths of a credit, so that sums are exact
    value: float
    rounds: tuple[float, ...]
    club: str = ""


Team = tuple[_Item, ...]


def _pools(data: Data, values: Values, price: dict[str, float | None],
           cprice: dict[str, float], keep: frozenset[str]) -> dict[str, list[_Item]]:
    """Candidates per slot, without those that are never worth choosing."""
    pools: dict[str, list[_Item]] = {pos: [] for pos in (*POSITIONS, COACH)}
    for p, proj in values.now.items():
        cost = price.get(p)
        if cost is None or (p not in keep and (proj.status == "doubt" or proj.missed)):
            continue
        pools[data.pos[p]].append(_Item(p, data.pos[p], round(10 * cost), values.player(p),
                                        tuple(v.get(p, 0.0) for v in values.players), proj.team))
    pools[COACH] = [
        _Item(t, COACH, round(10 * c), values.coach(t),
              tuple(v.get(t, 0.0) for v in values.coaches)) for t, c in cprice.items()
    ]
    for pos, items in pools.items():
        need = SLOTS.get(pos, 1)
        items.sort(key=lambda x: (-x.value, x.price))
        kept: list[_Item] = []
        for x in items:
            better = sum(y.price <= x.price and all(a >= b for a, b in
                                                    zip(y.rounds, x.rounds, strict=True))
                         for y in kept)
            # Two spare candidates, because the club limit can rule some out.
            if better < need + 2:
                kept.append(x)
        pools[pos] = kept
    return pools


def _lineup(team: Team, i: int) -> float:
    """Best total in round ``i``, as in ``squad.lineup_value`` but faster."""
    by: dict[str, list[float]] = {pos: [] for pos in POSITIONS}
    coach = 0.0
    for x in team:
        if x.pos == COACH:
            coach = x.rounds[i]
        else:
            by[x.pos].append(x.rounds[i])
    g, f, c = (sorted(by[pos], reverse=True) for pos in POSITIONS)
    everyone, best = sum(g) + sum(f) + sum(c), float("-inf")
    for a, b, d in FORMATIONS:
        sixth = max(g[a] if a < 4 else -99.0, f[b] if b < 4 else -99.0, c[d] if d < 2 else -99.0)
        start = sum(g[:a]) + sum(f[:b]) + sum(c[:d])
        best = max(best, (start + sixth) / 2 + max(g[0], f[0], c[0]))
    return everyone / 2 + best + coach


def _start(pools: dict[str, list[_Item]], shape: tuple[int, ...], rate: float) -> Team | None:
    """Greedy team when every credit costs ``rate`` points."""
    team: list[_Item] = []
    for pos, full in zip(POSITIONS, shape, strict=True):
        by_full = sorted(pools[pos], key=lambda x: rate * x.price / 10 - x.value)[:full]
        rest = sorted((x for x in pools[pos] if x not in by_full),
                      key=lambda x: rate * x.price / 10 - x.value / 2)[:SLOTS[pos] - full]
        if len(by_full) + len(rest) < SLOTS[pos]:
            return None
        team += by_full + rest
    return (*team, min(pools[COACH], key=lambda x: rate * x.price / 10 - x.value))


class _Climber:
    """Improves a team step by step within the budget and the club limit."""

    def __init__(self, pools: dict[str, list[_Item]], weights: list[float], budget: int):
        self.pools, self.weights, self.budget = pools, weights, budget
        self.known: dict[frozenset[str], float] = {}

    def worth(self, team: Team) -> float:
        """Expected points, averaged over the rounds."""
        key = frozenset(x.pos + x.code for x in team)
        if key not in self.known:
            self.known[key] = sum(w * _lineup(team, i) for i, w in enumerate(self.weights))
        return self.known[key]

    def allowed(self, team: Team) -> bool:
        """Whether the team fits the budget and the club limit."""
        clubs = Counter(x.club for x in team if x.club)
        return (max(clubs.values()) <= MAX_SAME_CLUB
                and sum(x.price for x in team) <= self.budget)

    def one(self, team: Team) -> Team:
        """Best single replacement, or the same team."""
        best, top = team, self.worth(team) + 1e-9
        room, used = self.budget - sum(x.price for x in team), {(x.pos, x.code) for x in team}
        for i, old in enumerate(team):
            for x in self.pools[old.pos]:
                if (x.pos, x.code) in used or x.price > room + old.price:
                    continue
                new = (*team[:i], x, *team[i + 1:])
                if self.worth(new) > top and self.allowed(new):
                    best, top = new, self.worth(new)
        return best

    def two(self, team: Team) -> Team:
        """Best replacement of two members at once, or the same team."""
        best, top = team, self.worth(team) + 1e-9
        room, used = self.budget - sum(x.price for x in team), {(x.pos, x.code) for x in team}
        free = {pos: [x for x in items if (x.pos, x.code) not in used]
                for pos, items in self.pools.items()}
        for i, j in combinations(range(len(team)), 2):
            for a in free[team[i].pos]:
                left, gain = room + team[i].price - a.price + team[j].price, a.value - team[i].value
                for b in free[team[j].pos]:
                    diff = b.value - team[j].value
                    # A slot counts between 0.5 and 2 times, so such a pair cannot help.
                    if b.price > left or b is a or (
                        2 * max(gain, diff) + min(gain, diff) / 2 <= 0
                    ):
                        continue
                    members = list(team)
                    members[i], members[j] = a, b
                    new = tuple(members)
                    if self.worth(new) > top and self.allowed(new):
                        best, top = new, self.worth(new)
        return best

    def climb(self, team: Team) -> Team:
        """Single replacements until none helps."""
        while (better := self.one(team)) != team:
            team = better
        return team

    def polish(self, team: Team) -> Team:
        """Pair and single replacements until neither helps."""
        while (better := self.two(team)) != team:
            team = self.climb(better)
        return team


def _search(pools: dict[str, list[_Item]], budget: int) -> Team | None:
    """Best team when only the average value of every candidate counts."""
    cheapest = {pos: sorted(items, key=lambda x: x.price) for pos, items in pools.items()}
    if any(len(cheapest[pos]) < n for pos, n in (*SLOTS.items(), (COACH, 1))):
        return None
    climber = _Climber(pools, [1.0], budget)
    # The cheapest team is always tried, so a possible budget never comes back empty.
    starts = {(*(x for pos, n in SLOTS.items() for x in cheapest[pos][:n]), cheapest[COACH][0])}
    starts |= {t for shape in FORMATIONS for r in RATES if (t := _start(pools, shape, r))}
    fit = sorted((t for t in starts if climber.allowed(t)), key=climber.worth, reverse=True)
    climbed = {climber.climb(t) for t in fit[:STARTS]}
    best = sorted(climbed, key=climber.worth, reverse=True)[:FINALISTS]
    return max((climber.polish(t) for t in best), key=climber.worth, default=None)


def build(
    data: Data, values: Values, price: dict[str, float | None], cprice: dict[str, float],
    budget: float, keep: frozenset[str] = frozenset(),
) -> Built | None:
    """Best team for ``budget`` credits, or ``None`` when no full team fits.

    Doubtful players and those who missed the last game are left out, unless they are in ``keep``.
    """
    pools = _pools(data, values, price, cprice, keep)
    tenths, weights = round(10 * budget), values.weights
    # The search uses each player's average over the rounds, which is much faster; the result is
    # then improved with the lineup chosen separately for every round.
    flat = {pos: [replace(x, rounds=(x.value,)) for x in items] for pos, items in pools.items()}
    team = _search(flat, tenths)
    if team and len(weights) > 1:
        full = {(x.pos, x.code): x for items in pools.values() for x in items}
        team = _Climber(pools, weights, tenths).climb(tuple(full[x.pos, x.code] for x in team))
    if not team:
        return None
    players = [x.code for x in team if x.pos != COACH]
    coach = next(x.code for x in team if x.pos == COACH)
    return Built(players, coach, values.team(data, frozenset(players), coach),
                 sum(x.price for x in team) / 10)


def ideal(
    con: sqlite3.Connection, data: Data, rnd: int, budget: float | None, horizon: int = 1,
    params: Params | None = None,
) -> tuple[Built | None, Values]:
    """Best team for a budget, looking ``horizon`` rounds ahead; ``None`` means no limit."""
    values = Values(data, rnd, params, horizon)
    price, cprice = {p: data.price(p) for p in data.names}, coach_prices(con)
    if budget is not None:
        return build(data, values, price, cprice, budget), values
    # Everyone is free here, so players without an entered price can be chosen too.
    free = {t: 0.0 for v in values.coaches[:1] for t in v}
    team = build(data, values, dict.fromkeys(price, 0.0), free, 0.0)
    if team:
        team.cost = round(sum(price[p] or 0.0 for p in team.players)
                          + cprice.get(team.coach, 0.0), 1)
    return team, values


def squad_worth(con: sqlite3.Connection, data: Data) -> float | None:
    """Prices of the saved team plus the remaining credits; ``None`` if a price is missing."""
    mine, cprice = get_squad(con), coach_prices(con)
    prices = [data.price(p) for p in mine.players] + [cprice.get(mine.coach)]
    if len(prices) != sum(SLOTS.values()) + 1 or None in prices:
        return None
    return round(sum(prices) + mine.bank, 1)


def wildcard(
    con: sqlite3.Connection, data: Data, rnd: int, params: Params | None = None
) -> Plan:
    """Trades without a limit: the whole team is rebuilt from its value and the credits left."""
    result = plan(con, data, rnd, 1, params)
    mine, budget = get_squad(con), squad_worth(con, data)
    result = replace(result, swaps=[], steps=[], gain=0.0, bank_after=mine.bank)
    if result.problems or budget is None:
        return result
    values, cprice = Values(data, rnd, params), coach_prices(con)
    price = {p: data.price(p) for p in data.names}
    owned = frozenset(mine.players)
    built = build(data, values, price, cprice, budget, owned)
    base = values.team(data, owned, mine.coach)
    if built and built.value > base:
        result.gain, result.bank_after = built.value - base, round(budget - built.cost, 1)
        result.players, result.coach = sorted(built.players), built.coach
        result.swaps = swaps(data, mine, frozenset(built.players), built.coach, values, price,
                             cprice)
    return result
