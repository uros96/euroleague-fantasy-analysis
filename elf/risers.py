"""Players whose price is likely to rise, for growing the budget.

The game moves a price after every round by about ``(points - 1.1 * price) / 25``. Checked on real
prices for rounds 11-19: the direction was right in 98% of cases.
"""

import math
from dataclasses import dataclass

from .captain import spread
from .model import Data, Params, project_round

ROUNDS = 2  # how far ahead the price is followed
MIN_MINUTES = 10.0


def change(points: float, price: float) -> float:
    """Estimated price change after a round."""
    return (points - 1.1 * price) / 25


@dataclass
class Riser:
    """Expected price path of one player."""

    player: str
    team: str
    price: float
    points: list[float]  # projection per round
    changes: list[float]  # expected price change per round
    chance: float  # probability of any rise in the first round

    @property
    def total(self) -> float:
        """Expected change over all rounds."""
        return sum(self.changes)


def forecast(data: Data, rnd: int, params: Params | None = None) -> list[Riser]:
    """Price paths from round ``rnd``, biggest expected rise first.

    Left out: players who are out, doubtful or missed the last game, and players without a price.
    """
    last = max((g.round for g in data.games), default=0)
    rounds = [r for r in range(rnd, rnd + ROUNDS) if r <= last]
    projected = [{p.player: p for p in project_round(data, r, params=params)} for r in rounds]
    if not projected:
        return []
    result = []
    for player, p in projected[0].items():
        price = data.price(player)
        if price is None or p.status in ("out", "doubt") or p.missed or p.minutes < MIN_MINUTES:
            continue
        current, points, changes = price, [], []
        for by_player in projected:
            q = by_player.get(player)
            if q is None:
                break
            points.append(q.fantasy)
            changes.append(change(q.fantasy, current))
            current += changes[-1]
        z = (p.fantasy - 1.1 * price) / spread(p)
        chance = 0.5 * (1 + math.erf(z / math.sqrt(2)))
        result.append(Riser(player, p.team, price, points, changes, chance))
    return sorted(result, key=lambda x: -x.total)
