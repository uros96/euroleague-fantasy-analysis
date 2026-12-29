"""Trends per team: what it scores and allows by position, and how coaches do.

Only for reading. Nothing here feeds the projections, which already use the defense factors.
"""

from dataclasses import dataclass

from .coach import actual_points
from .model import POSITIONS, Data, TeamLine, View

HIGH, LOW = 1.10, 0.90
COACH_MARGIN = 3.0  # coach points above the league average for that venue


@dataclass
class Cell:
    """One team at one position, on one side of the ball."""

    season: float  # versus what is expected against those opponents (1.20 = 20% more)
    last5: float
    pir: float  # raw PIR per 40 minutes
    rank: int = 0  # 1 = most

    @property
    def state(self) -> str:
        """Whether a strong or weak trend still holds in the last five games."""
        if self.season >= HIGH:
            return "holds" if self.last5 >= 1.0 else "fading"
        if self.season <= LOW:
            return "holds" if self.last5 <= 1.0 else "fading"
        return ""


@dataclass
class Record:
    """Coach points in a set of games."""

    games: int = 0
    wins: int = 0
    average: float = 0.0


@dataclass
class Matchup:
    """An attack and a defense at one position that point the same way."""

    team: str
    opp: str
    pos: str
    attack: Cell
    defense: Cell
    home: bool

    @property
    def strength(self) -> float:
        """Combined factor of the two sides."""
        return self.attack.season * self.defense.season


@dataclass
class CoachMatchup:
    """A coach who does well at this venue against a team that concedes a lot there."""

    team: str
    opp: str
    home: bool
    own: Record
    conceded: Record


def _value(line: TeamLine, pos: str) -> float:
    return line.pos_pir[pos] / line.scale


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def attack_factor(view: View, team: str, pos: str, last: int = 0) -> float:
    """PIR a team's position produces versus what those opponents usually allow to it."""
    scored = expected = 0.0
    for line in view.team_lines.get(team, [])[-last:]:
        others = [_value(view.by_game[(x.game, x.opp)], pos)
                  for x in view.team_lines[line.opp] if x.game != line.game]
        if others:
            scored += _value(line, pos)
            expected += _mean(others)
    return scored / expected if expected > 0 else 1.0


def table(view: View) -> dict[str, dict[str, dict[str, Cell]]]:
    """``table[side][team][position]`` where side is ``attack`` or ``defense``."""
    result: dict[str, dict[str, dict[str, Cell]]] = {"attack": {}, "defense": {}}
    for team, lines in view.team_lines.items():
        result["attack"][team] = {
            p: Cell(attack_factor(view, team, p), attack_factor(view, team, p, 5),
                    _mean([_value(x, p) for x in lines]))
            for p in POSITIONS
        }
        result["defense"][team] = {
            p: Cell(view.defense_factor(team, p), view.defense_factor(team, p, last=5),
                    _mean([_value(view.by_game[(x.game, x.opp)], p) for x in lines]))
            for p in POSITIONS
        }
    for side in result.values():
        for p in POSITIONS:
            for i, team in enumerate(sorted(side, key=lambda t: -side[t][p].season)):
                side[team][p].rank = i + 1
    return result


def _record(points: list[float]) -> Record:
    return Record(len(points), sum(x > 0 for x in points), _mean(points))


def coaches(data: Data) -> dict[str, dict[str, dict[str, Record]]]:
    """``result[team][who][venue]``: the team's coach, and coaches who played against it.

    The venue is always the venue of the coach whose points are counted.
    """
    raw: dict[str, dict[str, dict[str, list[float]]]] = {}
    cache: dict[int, dict[str, float]] = {}
    for g in data.games:
        points = cache.setdefault(g.round, actual_points(data, g.round))
        for team, opp, venue in ((g.home, g.road, "home"), (g.road, g.home, "road")):
            if not g.played or team not in points:
                continue
            for key, who in ((team, "own"), (opp, "against")):
                slot = raw.setdefault(key, {"own": {}, "against": {}})[who]
                for v in (venue, "all"):
                    slot.setdefault(v, []).append(points[team])
    return {
        team: {who: {v: _record(slot.get(v, [])) for v in ("home", "road", "all")}
               for who, slot in sides.items()}
        for team, sides in raw.items()
    }


def league_coach_average(records: dict, venue: str) -> float:
    """Average coach points at a venue across the league."""
    own = [r["own"][venue] for r in records.values()]
    games = sum(x.games for x in own)
    return sum(x.average * x.games for x in own) / games if games else 0.0


def matchups(data: Data, cells: dict, rnd: int) -> tuple[list[Matchup], list[Matchup]]:
    """Double signals of a round: both sides high (hot) or both low (cold)."""
    hot, cold = [], []
    for g in data.round_games(rnd):
        for team, opp in ((g.home, g.road), (g.road, g.home)):
            for p in POSITIONS:
                if team not in cells["attack"] or opp not in cells["defense"]:
                    continue
                a, d = cells["attack"][team][p], cells["defense"][opp][p]
                item = Matchup(team, opp, p, a, d, g.home == team)
                if a.season >= HIGH and d.season >= HIGH:
                    hot.append(item)
                elif a.season <= LOW and d.season <= LOW:
                    cold.append(item)
    return sorted(hot, key=lambda m: -m.strength), sorted(cold, key=lambda m: m.strength)


def coach_matchups(data: Data, records: dict, rnd: int) -> list[CoachMatchup]:
    """Coaches for whom both their own and the opponent's record at this venue are good."""
    result = []
    for g in data.round_games(rnd):
        for team, opp, venue in ((g.home, g.road, "home"), (g.road, g.home, "road")):
            if team not in records or opp not in records:
                continue
            own, conceded = records[team]["own"][venue], records[opp]["against"][venue]
            limit = league_coach_average(records, venue) + COACH_MARGIN
            if own.average >= limit and conceded.average >= limit:
                result.append(CoachMatchup(team, opp, venue == "home", own, conceded))
    return sorted(result, key=lambda m: -(m.own.average + m.conceded.average))


def history(data: Data, first: int = 8) -> list[dict]:
    """What a position scored in the next game, after a signal known before the round.

    ``own`` compares with that team's average at the position up to then, ``league`` with the
    league average: a strong attack can score a lot without beating its own high average.
    """
    names = ("Both high", "Only the defense high", "Only the attack high", "Both low", "All cases")
    ratios: dict[str, list[tuple[float, float]]] = {name: [] for name in names}
    for rnd in data.finished_rounds():
        if rnd < first:
            continue
        games = data.round_games(rnd)
        view = View(data, games[0].utc)
        cells = table(view)
        league = {p: _mean([c[p].pir for c in cells["attack"].values()]) for p in POSITIONS}
        for g in games:
            for team, opp in ((g.home, g.road), (g.road, g.home)):
                line = next((x for x in data.team_lines.get(team, []) if x.game == g.code), None)
                if not line or team not in cells["attack"] or opp not in cells["defense"]:
                    continue
                for p in POSITIONS:
                    a, d = cells["attack"][team][p], cells["defense"][opp][p]
                    if a.pir <= 0:
                        continue
                    value = _value(line, p)
                    ratio = (value / a.pir, value / league[p])
                    ratios["All cases"].append(ratio)
                    if a.season >= HIGH and d.season >= HIGH:
                        ratios["Both high"].append(ratio)
                    elif d.season >= HIGH:
                        ratios["Only the defense high"].append(ratio)
                    elif a.season >= HIGH:
                        ratios["Only the attack high"].append(ratio)
                    elif a.season <= LOW and d.season <= LOW:
                        ratios["Both low"].append(ratio)
    return [{"name": k, "n": len(v),
             "own": _mean([x[0] for x in v]), "league": _mean([x[1] for x in v]),
             "above": _mean([float(x[1] > 1) for x in v])} for k, v in ratios.items()]
