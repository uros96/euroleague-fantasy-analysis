"""Play a round many times with two versions of the team, to compare them.

Players that both versions share score the same in both, so only the difference matters. After
every turn the lineup and the captain are changed by the same rules as on the Lineup page, but
using only the scores known by then.
"""

import random
from collections import Counter
from dataclasses import dataclass

from . import captain, lineup
from .model import Projection
from .squad import DOUBT_CHANCE, SLOTS

RUNS = 1500


@dataclass
class Option:
    """Result of one version of the team over all simulated rounds."""

    players: list[str]
    mean: float
    low: float  # one round in ten is worse than this
    high: float  # one round in ten is better than this
    lineup: lineup.Lineup


@dataclass
class Comparison:
    """Two versions played through the same simulated rounds."""

    a: Option
    b: Option
    a_wins: float
    b_wins: float
    low: float  # range of the difference B minus A, 80% of rounds
    high: float

    @property
    def gain(self) -> float:
        """Average points of B minus A."""
        return self.b.mean - self.a.mean


class _Version:
    """One squad with its opening lineup and the changes allowed later."""

    def __init__(self, players: list[str], pos: dict[str, str], proj: dict[str, Projection]):
        last = max((p.turn for p in proj.values()), default=1)
        self.entries = [
            lineup.entry(p, pos[p], proj[p].turn if p in proj else last, proj.get(p))
            for p in players
        ]
        self.players = players
        self.turns = sorted({e.turn for e in self.entries})
        self.start = lineup.recommend(self.entries, self.turns[0]).lineup
        self.steps = captain.plan([proj[p] for p in players if p in proj])
        self.mean = {e.code: e.mean for e in self.entries}
        self.turn = {e.code: e.turn for e in self.entries}
        everything = lineup.all_lineups(tuple(self.entries), frozenset(), "")
        self.options = [(five, sixth, (*five, sixth)) for five, sixth in everything]

    def play(self, points: dict[str, float]) -> float:
        """Points of the ten players when the lineup is managed between turns."""
        now = self.start
        for turn in self.turns[1:]:
            played = {p for p, t in self.turn.items() if t < turn}
            leader = self._captain(now.captain, turn, points)
            known = {p: points[p] if p in played else self.mean[p] for p in self.players}
            field, sixth = frozenset(now.field), now.sixth
            old = known[sixth] + sum(known[p] for p in field)
            best, top = None, float("-inf")
            for five, last, six in self.options:
                value = sum(map(known.__getitem__, six))
                if value > top and leader in five and all(
                    p not in played or p in field for p in five
                ) and (last not in played or last == sixth):
                    best, top = (five, last), value
            if best is None:  # the next captain does not fit into any allowed lineup
                continue
            if (leader != now.captain) or (top - old) / 2 >= lineup.MIN_GAIN:
                now = lineup.Lineup(list(best[0]), best[1], leader)
        return lineup.score(now, self.players, points)

    def _captain(self, current: str, turn: int, points: dict[str, float]) -> str:
        ahead = [s for s in self.steps if s.turn >= turn]
        if not ahead or self.turn[current] >= turn or points[current] >= ahead[0].value:
            return current
        return ahead[0].player


def compare(
    a: list[str], b: list[str], pos: dict[str, str], projections: list[Projection],
    coach_a: float = 0.0, coach_b: float = 0.0, runs: int = RUNS,
) -> Comparison:
    """Simulate the round with squads ``a`` and ``b``.

    Raises
    ------
    ValueError
        When either squad is not 4 guards, 4 forwards and 2 centers.
    """
    for name, squad in (("A", a), ("B", b)):
        count = Counter(pos[p] for p in squad)
        if len(set(squad)) != len(squad):
            raise ValueError(f"option {name} has the same player twice")
        if count != Counter(SLOTS):
            got = ", ".join(f"{count[k]} {k.lower()}s" for k in SLOTS)
            raise ValueError(f"with option {name} the team would have {got}; "
                             "it needs 4 guards, 4 forwards and 2 centers")
    proj = {p.player: p for p in projections}
    versions = _Version(a, pos, proj), _Version(b, pos, proj)
    rng, everyone = random.Random(1), sorted({*a, *b})
    totals: tuple[list[float], list[float]] = ([], [])
    for _ in range(runs):
        points = {}
        for p in everyone:
            z, chance = rng.gauss(0, 1), rng.random()
            x = proj.get(p)
            plays = x and (x.status != "doubt" or chance < DOUBT_CHANCE)
            points[p] = x.fantasy + z * captain.spread(x) if x and plays else 0.0
        for version, total, coach in zip(versions, totals, (coach_a, coach_b), strict=True):
            total.append(version.play(points) + coach)
    diff = [y - x for x, y in zip(*totals, strict=True)]
    result = [
        Option(v.players, sum(t) / runs, *_range(t), v.start)
        for v, t in zip(versions, totals, strict=True)
    ]
    return Comparison(*result, sum(d < -0.05 for d in diff) / runs,
                      sum(d > 0.05 for d in diff) / runs, *_range(diff))


def _range(values: list[float]) -> tuple[float, float]:
    ordered = sorted(values)
    return ordered[len(ordered) // 10], ordered[-1 - len(ordered) // 10]
