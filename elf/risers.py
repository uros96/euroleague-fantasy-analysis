"""Players whose price is likely to rise, for growing the budget.

The game moves a price after every round by about ``(points - 1.1 * price) / 25``, in steps of 0.1.
A player who sits out loses 0.1, and no price goes below 4.0, so the cheapest can only gain.
"""

import math
from dataclasses import dataclass

from .captain import spread
from .model import DNP_DROP, MIN_PRICE, Data, Params, View, project_round

ROUNDS = 3  # how far ahead the price is followed
MIN_MINUTES = 10.0
CHEAP = 6.0  # up to this price a player counts as cheap
TARGET = 0.3  # a rise worth buying for
SKEW = 0.65  # a typical game is this far below the average one, which a few big games pull up


def change(points: float, price: float) -> float:
    """Estimated price change after a round."""
    return (points - 1.1 * price) / 25


@dataclass
class Riser:
    """Expected price path of one player."""

    player: str
    team: str
    price: float
    points: list[float]  # projection per round, if the player plays
    changes: list[float]  # expected price change per round, including the chance of sitting out
    plays: float  # chance of appearing, from the team's recent games
    chance: float  # probability of any rise in the first round
    target: float  # probability of rising by at least TARGET over all rounds

    @property
    def total(self) -> float:
        """Expected change over all rounds."""
        return sum(self.changes)


def rise_chance(points: list[float], price: float, deviation: float, plays: float,
                rise: float) -> float:
    """Probability that the price is at least ``rise`` higher after the given rounds."""
    total, mean = 0.0, sum(points) / len(points) - SKEW - 1.1 * price
    for n in range(1, len(points) + 1):
        out = len(points) - n
        # Rounding means half a step less is enough; at the floor sitting out costs nothing.
        lost = min(DNP_DROP * out, max(price - MIN_PRICE, 0.0))
        needed = 25 * (rise - 0.05 + lost)
        z = (n * mean - needed) / (deviation * math.sqrt(n))
        share = math.comb(len(points), n) * plays**n * (1 - plays) ** out
        total += share * 0.5 * (1 + math.erf(z / math.sqrt(2)))
    return total


def forecast(data: Data, rnd: int, params: Params | None = None) -> list[Riser]:
    """Price paths from round ``rnd``, biggest expected rise first.

    Left out: players who are out, doubtful or missed the last game, and players without a price.
    """
    last = max((g.round for g in data.games), default=0)
    rounds = [r for r in range(rnd, rnd + ROUNDS) if r <= last]
    if not rounds or not data.round_games(rnd):
        return []
    # The start of the first round is the cut for all of them: later games are not known yet.
    start = data.round_games(rnd)[0].utc
    projected = [{p.player: p for p in project_round(data, r, start, params)} for r in rounds]
    view = View(data, start, params)
    result = []
    for player, p in projected[0].items():
        price = data.price(player)
        if price is None or p.status in ("out", "doubt") or p.missed or p.minutes < MIN_MINUTES:
            continue
        plays = view.played_share(player, p.team)
        current, points, changes = price, [], []
        for by_player in projected:
            q = by_player.get(player)
            if q is None:
                break
            points.append(q.fantasy)
            expected = plays * change(q.fantasy, current) - (1 - plays) * DNP_DROP
            changes.append(max(expected, MIN_PRICE - current))
            current += changes[-1]
        result.append(Riser(
            player, p.team, price, points, changes, plays,
            rise_chance(points[:1], price, spread(p), plays, 0.1),
            rise_chance(points, price, spread(p), plays, TARGET),
        ))
    return sorted(result, key=lambda x: -x.total)
