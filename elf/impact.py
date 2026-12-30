"""Who a team depends on, who steps in, and whose role a new coach changed. Only for reading."""

import copy
from dataclasses import dataclass, replace

from .model import Cover, Data, Params, Projection, View, _project_team, turns

KEY_MINUTES = 18.0  # who counts as a key player
NEW_COACH_GAMES = 3  # how long a coach counts as new
ROLE_CHANGE = 8.0  # minutes gained or lost in the coach's first game
ROLE_LASTS = {True: 0.77, False: 0.82}  # how often it lasted in 2025-27, gained and lost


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
class NewRole:
    """A player whose minutes changed as soon as a new coach took over."""

    player: str
    team: str
    coach: str
    round: int  # the coach's first
    before: float  # average minutes in the last five games before, counting games sat out
    sat_out: int  # how many games in a row the player had missed before
    minutes: list[float]  # in each game under the new coach

    @property
    def up(self) -> bool:
        """Whether the player got more minutes."""
        return self.minutes[0] > self.before


def new_roles(view: View) -> list[NewRole]:
    """Role changes under coaches with at most ``NEW_COACH_GAMES`` games, biggest first."""
    result = []
    for team, games in view.team_lines.items():
        names = [view.data.coaches.get((x.game, team), "") for x in games]
        since = len(names)
        while since and names[since - 1] and names[since - 1] == names[-1]:
            since -= 1
        led = len(names) - since
        # The coach before must be known, and one who only missed a few games is not new.
        if not 1 <= led <= NEW_COACH_GAMES or since < 4 or not names[since - 1] \
                or names[-1] in names[:since]:
            continue
        for p in view.rosters[team]:
            if view.data.statuses.get(p) == "out":
                continue  # the reason is known, and it is not the coach
            played = [view.minutes.get((x.game, p), 0) for x in games]
            before, after = played[max(0, since - 5):since], played[since:]
            average, now = sum(before) / len(before), sum(after) / len(after)
            first = after[0] - average
            # The change must be visible in the first game and at least half of it must last.
            if abs(first) < ROLE_CHANGE or (now - average) / first < 0.5:
                continue
            sat_out = next((i for i, m in enumerate(reversed(before)) if m > 0), len(before))
            result.append(NewRole(p, team, names[-1], games[since].round, average, sat_out, after))
    return sorted(result, key=lambda x: x.before - x.minutes[0])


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
    """The note for every player whose recent minutes came while a regular was out."""
    return {p: c for team in view.rosters for p, c in view.covers(team).items()}
