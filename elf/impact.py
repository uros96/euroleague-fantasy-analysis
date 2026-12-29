"""Who a team depends on, who steps in without them, and whose minutes are only borrowed.

Only for reading. Nothing here changes the projections.
"""

import copy
from dataclasses import dataclass, replace

from .model import Data, Params, Projection, View, _project_team, turns

KEY_MINUTES = 18.0  # who counts as a key player
REGULAR_MINUTES = 14.0  # whose absence can explain a teammate's minutes
WINDOW = 5  # latest team games in which an absence still matters
GAIN = 6.0  # extra minutes that count as covering for someone


@dataclass
class StandIn:
    """A teammate who gets more when the key player is out."""

    player: str
    minutes: tuple[float, float]  # with and without the key player
    points: tuple[float, float]


@dataclass
class Impact:
    """How much a team depends on one player."""

    player: str
    team: str
    pos: str
    minutes: float
    share: float  # part of the team's expected PIR
    loss: float  # estimated PIR lost per game if teammates at the position take the minutes
    cover: float  # usual minutes of the other players at the position
    stand_ins: list[StandIn]

    @property
    def thin(self) -> bool:
        """Whether the others at the position together play less than this player."""
        return self.cover < self.minutes


@dataclass
class Cover:
    """Minutes a player got while a regular at the same position was out."""

    player: str
    regular: str
    rounds: list[int]  # which of the latest rounds the regular missed
    without: float  # average minutes in those rounds
    usual: float  # average minutes when the regular plays, counting games sat out
    state: str  # the regular is "back", "doubt" or "out"


def key_players(data: Data, rnd: int, params: Params | None = None) -> list[Impact]:
    """Players with at least ``KEY_MINUTES`` who are not out, biggest share first."""
    games = data.round_games(rnd)
    if not games:
        return []
    view, turn = View(data, games[0].utc, params), turns(games)
    result = []
    for g in games:
        for team in (g.home, g.road):
            now = {p.player: p for p in _project_team(view, g, team, turn[g.local_date])}
            total = sum(max(_pir(view, p), 0.0) for p in now.values())
            for p in now.values():
                if p.base_minutes < KEY_MINUTES or not total:
                    continue
                mates = [q for q in now.values() if q.pos == p.pos and q.player != p.player]
                cover = sum(q.base_minutes * q.play for q in mates)
                rate = sum(_pir(view, q) for q in mates) / cover if cover else 0.0
                without = copy.copy(view)
                without.data = replace(data, statuses={**data.statuses, p.player: "out"})
                then = _project_team(without, g, team, turn[g.local_date])
                result.append(Impact(
                    p.player, team, p.pos, p.base_minutes, _pir(view, p) / total,
                    (view.rate(p.player) - rate) * p.base_minutes, cover, _stand_ins(now, then),
                ))
    return sorted(result, key=lambda x: -x.share)


def _pir(view: View, p: Projection) -> float:
    return view.rate(p.player) * p.base_minutes * p.play


def _stand_ins(now: dict[str, Projection], then: list[Projection]) -> list[StandIn]:
    """Up to three teammates who gain at least a minute, biggest gain first."""
    rows = [
        StandIn(q.player, (now[q.player].minutes, q.minutes),
                (now[q.player].expected, q.expected))
        for q in then if q.player in now and q.minutes - now[q.player].minutes >= 1
    ]
    return sorted(rows, key=lambda x: x.minutes[0] - x.minutes[1])[:3]


def covers(view: View) -> dict[str, Cover]:
    """Players whose recent minutes came while a regular at the same position was out."""
    data, result = view.data, {}
    for team, roster in view.rosters.items():
        games = view.team_lines.get(team, [])
        for q in roster:
            if view.base_minutes(q) < REGULAR_MINUTES:
                continue
            on = [view.minutes.get((x.game, q), 0) > 0 for x in games]
            if True not in on:
                continue
            first = on.index(True)  # before that the player was not in the team yet
            absent = [x for x, o in zip(games[first:], on[first:], strict=True) if not o]
            absent = [x for x in absent if x in games[-WINDOW:]]
            present = [x for x, o in zip(games, on, strict=True) if o]
            if len(absent) < 2 or len(present) < 3:
                continue
            status = data.statuses.get(q)
            state = status if status in ("doubt", "back", "out") else "back" if on[-1] else "out"
            for p in roster:
                if p == q or data.pos[p] != data.pos[q]:
                    continue
                without = sum(view.minutes.get((x.game, p), 0) for x in absent) / len(absent)
                usual = sum(view.minutes.get((x.game, p), 0) for x in present) / len(present)
                gain = without - usual
                if gain < GAIN or without < 10:
                    continue
                old = result.get(p)
                if old is None or gain > old.without - old.usual:
                    result[p] = Cover(p, q, [x.round for x in absent], without, usual, state)
    return result
