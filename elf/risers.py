"""Players whose price is likely to rise, for growing the budget.

The game moves a price after every round by about ``(points - 1.1 * price) / 25``, in steps of 0.1.
A player who sits out loses 0.1, and no price goes below 4.0, so the cheapest can only gain.
"""

import math
from dataclasses import dataclass

from .captain import spread
from .model import (
    DNP_DROP,
    MIN_PRICE,
    Data,
    Params,
    PlayerLine,
    Projection,
    View,
    project_round,
)

ROUNDS = 3  # how far ahead the price is followed
MIN_MINUTES = 10.0
CHEAP = 6.0  # up to this price a player counts as cheap
TARGET = 0.3  # a rise worth buying for
SKEW = 0.65  # a typical game is this far below the average one, which a few big games pull up
BIG_MINUTES, BIG_POINTS = 20.0, 12.0  # a big game for a player who averages below QUIET
QUIET = 8.0
SHOOTER = 9.0  # shots per 30 minutes from which a player "shoots a lot"


def change(points: float, price: float) -> float:
    """Estimated price change after a round."""
    return (points - 1.1 * price) / 25


GOOD_GAME = 10.0  # a first good game: at least this many points...
JUMP = 5.0  # ...and this much above the earlier average
ABOVE = 3.0  # a good game within a streak
LIKELY = 2.0  # projection above the average from which a streak is more likely
KEEPS_GOING, FADES = 0.43, 0.26  # how often it continued in 2025-27


@dataclass
class Start:
    """A first good game that may be the beginning of a streak."""

    player: str
    team: str
    average: float  # before that game
    points: float
    minutes: tuple[float, float]  # average before and in that game
    proj: Projection

    @property
    def likely(self) -> bool:
        """Whether the projection has moved clearly above the earlier average."""
        return self.proj.expected - self.average >= LIKELY


def starts(data: Data, projections: list[Projection]) -> list[Start]:
    """Players whose latest game was good after an ordinary one, most promising first."""
    result = []
    for p in projections:
        lines = [x for x in data.player_lines[p.player] if x.minutes > 0]
        if len(lines) < 6 or lines[-1].game != data.team_lines[lines[-1].team][-1].game:
            continue
        *earlier, last = lines
        average = sum(x.fantasy for x in earlier) / len(earlier)
        before = sum(x.fantasy for x in earlier[:-1]) / (len(earlier) - 1)
        if last.fantasy < max(GOOD_GAME, average + JUMP) or earlier[-1].fantasy >= before + ABOVE:
            continue
        usual = sum(x.minutes for x in earlier) / len(earlier)
        result.append(Start(p.player, p.team, average, last.fantasy, (usual, last.minutes), p))
    return sorted(result, key=lambda x: x.average - x.proj.expected)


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
    shots: float  # shots per 30 minutes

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
            shots_per_30(data, player, view.player_lines[player]),
        ))
    return sorted(result, key=lambda x: -x.total)


def shots_per_30(data: Data, player: str, lines: list[PlayerLine]) -> float:
    """Shots per 30 minutes; 20 extra minutes keep a tiny sample from looking extreme."""
    known = [(x.minutes, data.details[(x.game, player)]["fga"]) for x in lines
             if (x.game, player) in data.details]
    return 30 * sum(s for _, s in known) / (sum(m for m, _ in known) + 20)


@dataclass
class Fixture:
    """An upcoming game and whether it suits the player. A note, not part of any forecast."""

    round: int
    opp: str
    home: bool
    win: float
    allowed: float  # what the opponent allows to the position (1.10 = 10% more than expected)

    @property
    def verdict(self) -> str:
        """``good``, ``hard`` or ``neutral``."""
        if self.win < 0.3 or (self.allowed <= 0.92 and not self.home):
            return "hard"
        if self.allowed >= 1.08 and (self.home or self.win >= 0.5):
            return "good"
        return "neutral"


def fixtures(data: Data, view: View, player: str, team: str, rnd: int) -> list[Fixture]:
    """The team's games in the next ``ROUNDS`` rounds from ``rnd``."""
    result = []
    for g in data.games:
        if rnd <= g.round < rnd + ROUNDS and not g.played and team in (g.home, g.road):
            home = g.home == team
            opp = g.road if home else g.home
            result.append(Fixture(g.round, opp, home, view.win_probability(team, opp, home),
                                  view.defense_factor(opp, data.pos[player])))
    return sorted(result, key=lambda x: x.round)


@dataclass
class Breakout:
    """A cheap, quiet player who has just had a big game."""

    player: str
    team: str
    round: int
    minutes: float
    points: float
    average: float  # before that game
    price: float  # after that game's round
    shots: float
    first: bool  # never had such a game before
    recent: int  # good games (BIG_POINTS or more) among the last three
    pos: str
    ahead: list[Fixture]


def breakouts(data: Data, rnd: int | None = None) -> list[Breakout]:
    """Cheap players whose latest game was big, before the price has caught up.

    Only the team's latest game counts, so an alert disappears after the next one. ``rnd`` is the
    round trades are made for; the notes on opponents start there.
    """
    finished, result, view = set(data.finished_rounds()), [], View(data)
    for player, every in data.player_lines.items():
        lines = [x for x in every if x.minutes > 0]
        price = data.price(player)
        if len(lines) < 4 or price is None or data.statuses.get(player) == "out":
            continue
        *earlier, last = lines
        if last.game != data.team_lines[last.team][-1].game:
            continue
        average = sum(x.fantasy for x in earlier) / len(earlier)
        if last.minutes < BIG_MINUTES or last.fantasy < BIG_POINTS or average >= QUIET:
            continue
        if last.round not in finished:  # the price moves only when the round ends
            price = max(MIN_PRICE, round(price + change(last.fantasy, price), 1))
        if price > CHEAP:
            continue
        first = not any(x.minutes >= BIG_MINUTES and x.fantasy >= BIG_POINTS for x in earlier)
        result.append(Breakout(player, last.team, last.round, last.minutes, last.fantasy, average,
                               price, shots_per_30(data, player, lines), first,
                               sum(x.fantasy >= BIG_POINTS for x in lines[-3:]), data.pos[player],
                               fixtures(data, view, player, last.team, rnd) if rnd else []))
    return sorted(result, key=lambda x: (-(x.shots >= SHOOTER), -x.points))
