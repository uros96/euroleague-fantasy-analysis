"""Choosing a coach: expected points from the distribution of the point difference."""

import math
from dataclasses import dataclass, field

from .model import Data, View, without_statuses

SPREAD = 12.5  # typical deviation of the point difference from the expected one
HOME_EDGE = 3.0
PRIOR_GAMES = 10  # shrinks the difference towards zero; less overrates favourites


@dataclass
class CoachPick:
    """A coach's projection for one game."""

    team: str
    opp: str
    home: bool
    turn: int
    expected: float
    win: float
    big_win: float  # win by 11+ (at least +20)
    big_loss: float  # loss by 11+ (−10 or worse)
    absent: list[str] = field(default_factory=list)


def coach_points(margin: float, overtime: bool) -> float:
    """Coach points under the official rules."""
    size = abs(margin)
    if margin > 0:
        return 10 if overtime or size <= 10 else 20 if size <= 20 else 25
    return -5 if overtime or size <= 10 else -10 if size <= 20 else -20


def _margin(view: View, team: str, opp: str, home: bool) -> float:
    def strength(t: str) -> float:
        ls = view.team_lines.get(t, [])
        return sum(x.margin for x in ls) / (len(ls) + PRIOR_GAMES)

    return strength(team) - strength(opp) + (HOME_EDGE if home else -HOME_EDGE)


def rank_coaches(data: Data, rnd: int) -> list[CoachPick]:
    """All coaches in the round, best expectation first."""
    games = data.round_games(rnd)
    if not games:
        return []
    view = View(data, games[0].utc)
    days = sorted({g.local_date for g in games})
    result = []
    for g in games:
        for team, opp in ((g.home, g.road), (g.road, g.home)):
            mean = _margin(view, team, opp, team == g.home)

            def below(x: float, mean: float = mean) -> float:
                return 0.5 * (1 + math.erf((x - mean) / SPREAD / math.sqrt(2)))

            tie = below(0.5) - below(-0.5)  # goes to overtime: +10 or −5
            small, mid = below(10.5) - below(0.5), below(20.5) - below(10.5)
            blowout = 1 - below(20.5)
            lost, lost_mid = below(-0.5) - below(-10.5), below(-10.5) - below(-20.5)
            expected = (10 * small + 20 * mid + 25 * blowout + 2.5 * tie - 5 * lost
                        - 10 * lost_mid - 20 * below(-20.5))
            absent = [
                data.names[p] for p in view.rosters[team]
                if data.statuses.get(p) == "out" and view.base_minutes(p) >= 20
                and view.missed(p, team) <= 3
            ]
            result.append(CoachPick(
                team, opp, team == g.home, days.index(g.local_date) + 1, expected,
                small + mid + blowout + tie / 2, mid + blowout, below(-10.5), absent,
            ))
    return sorted(result, key=lambda c: -c.expected)


def actual_points(data: Data, rnd: int) -> dict[str, float]:
    """Actual coach points per team in the round's played games."""
    return {
        t: coach_points(x.margin, x.scale > 1.01)
        for t, ls in data.team_lines.items() for x in ls if x.round == rnd
    }


def backtest(data: Data, rounds: list[int]) -> dict:
    """Top choice per round versus simple rules and the average of all coaches."""
    clean = without_statuses(data)
    totals: dict[str, list[float]] = {"model": [], "best_team": [], "weak_opp": [], "all": []}
    for rnd in rounds:
        points, coaches = actual_points(data, rnd), rank_coaches(clean, rnd)
        view = View(clean, data.round_games(rnd)[0].utc)

        def average(t: str, view: View = view) -> float:
            ls = view.team_lines.get(t, [])
            return sum(x.margin for x in ls) / len(ls) if ls else 0.0

        totals["model"].append(points[coaches[0].team])
        totals["best_team"].append(points[max(coaches, key=lambda c: average(c.team)).team])
        hosts = [c for c in coaches if c.home]
        totals["weak_opp"].append(points[min(hosts, key=lambda c: average(c.opp)).team])
        totals["all"].append(sum(points.values()) / len(points))
    return {k: sum(v) / len(v) if v else 0.0 for k, v in totals.items()} | {"n": len(rounds)}
