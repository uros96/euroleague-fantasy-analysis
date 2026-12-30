"""Captain suggestion: who starts and when to switch to another in the next turn."""

import math
from dataclasses import dataclass

from .model import Data, Projection, project_round, without_statuses

MIN_MINUTES = 15.0


@dataclass
class Step:
    """Captain in one turn; kept if they score at least ``keep_from`` points."""

    player: str
    turn: int
    expected: float
    keep_from: float
    value: float  # expected captain points from this turn on, including the option to switch


def spread(p: Projection) -> float:
    """Typical deviation of the player's fantasy points."""
    return max((p.ceiling - p.fantasy) / 1.28, 0.1)


def _best_of(mean: float, deviation: float, fallback: float) -> float:
    """Expected maximum of two: the player's score and the next captain's certain value."""
    z = (mean - fallback) / deviation
    cdf = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    pdf = math.exp(-z * z / 2) / math.sqrt(2 * math.pi)
    return fallback + (mean - fallback) * cdf + deviation * pdf


def eligible(projections: list[Projection]) -> list[Projection]:
    """Players certain to play, best projection first."""
    fit = [p for p in projections
           if p.status not in ("out", "doubt") and not p.missed and p.minutes >= MIN_MINUTES]
    return sorted(fit, key=lambda p: -p.expected)


def plan(projections: list[Projection]) -> list[Step]:
    """Captain per turn, working backwards from the last turn."""
    steps: list[Step] = []
    later = 0.0
    fit = eligible(projections)
    for turn in sorted({p.turn for p in fit}, reverse=True):
        group = [p for p in fit if p.turn == turn]
        if steps:
            best = max(group, key=lambda p: _best_of(p.expected, spread(p), later))
            value = _best_of(best.expected, spread(best), later)
        else:
            best = group[0]
            value = best.expected
        steps.append(Step(best.player, turn, best.expected, later, value))
        later = value
    return steps[::-1]


def follow(steps: list[Step], actual: dict[str, float]) -> tuple[str, float]:
    """Who would have ended up captain had the plan been followed, and their points."""
    for step in steps[:-1]:
        if actual.get(step.player, 0.0) >= step.keep_from:
            return step.player, actual.get(step.player, 0.0)
    return steps[-1].player, actual.get(steps[-1].player, 0.0)


def backtest(data: Data, rounds: list[int]) -> dict:
    """Average captain points (before doubling) for the plan and two simple rules."""
    clean = without_statuses(data)
    totals: dict[str, list[float]] = {"plan": [], "projection": [], "average": []}
    for rnd in rounds:
        actual = {p: x.fantasy for p, ls in data.player_lines.items() for x in ls
                  if x.round == rnd}
        fit = eligible(project_round(clean, rnd))
        steps = plan(fit)
        if not steps:
            continue
        totals["plan"].append(follow(steps, actual)[1])
        totals["projection"].append(actual.get(fit[0].player, 0.0))
        star = max((p for p in fit if p.games >= 4), key=lambda p: p.average, default=fit[0])
        totals["average"].append(actual.get(star.player, 0.0))
    return {k: sum(v) / len(v) if v else 0.0 for k, v in totals.items()} | {
        "n": len(totals["plan"])}
