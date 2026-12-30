"""Log of every prediction the tool makes, graded once the games are played.

A prediction is written before the round starts and never changes afterwards. Whatever is newly
predicted anywhere in the app belongs here too, so that its worth can be checked later.
"""

import json
import math
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from . import builder, impact, lineup, risers, squad
from .coach import actual_points, rank_coaches
from .model import (
    SURE_PLAY,
    Data,
    Params,
    Projection,
    View,
    project_round,
    top,
    upside,
)

MIN_CASES = 20  # fewer graded predictions, or fewer rounds, are too early for a conclusion
MIN_ROUNDS = 4
CERTAIN = 2.5  # standard errors before a difference counts as real
TOP_RISERS = 10
FAVOURITE = 0.65  # win chance


@dataclass(frozen=True)
class Kind:
    """One type of prediction."""

    name: str
    unit: str  # "points", "minutes", "credits", "share" or "PIR"
    about: str
    others: str = ""  # who the suggestions are compared with
    cases: int = MIN_CASES


KINDS = {
    "points": Kind("Player points", "points", "Projection times the chance of playing.",
                   "players not on Picks"),
    "top": Kind("Top projections", "points", "The players to rely on, listed first on Picks."),
    "minutes": Kind("Player minutes", "minutes", "Only players who appeared."),
    "boards": Kind("Rebounder, weak rebounding opponent", "points",
                   "Marked Extra upside on Picks."),
    "opening": Kind("Teammate newly out", "points",
                    "Out for at most 2 games. Marked Extra upside on Picks."),
    "favourite": Kind("Clear favourite", "points",
                      "Win chance 65% or more. Not marked: no advantage this season."),
    "range": Kind("Floor to ceiling", "share", "The range should hold 80% of the results."),
    "regular": Kind("Plays, almost certain", "share", "Chance of playing 85% or more."),
    "uncertain": Kind("Plays, uncertain", "share", "Chance of playing under 85%."),
    "doubt": Kind("Plays, doubtful in the report", "share", "Listed as doubtful."),
    "win": Kind("Favourite wins", "share", "One case per game."),
    "captain": Kind("Captain", "points", "First choice for the whole league, before doubling.",
                    cases=8),
    "coach": Kind("Coach", "points", "The five suggested coaches.", "all coaches"),
    "trade": Kind("Trades", "points", "Points gained by the suggested trade in the first round."),
    "price": Kind("Price, next round", "credits",
                  "The ten biggest expected rises. The real change comes from the price formula.",
                  "other forecasts"),
    "price3": Kind("Price, three rounds", "credits", "The same ten players three rounds later.",
                   "other forecasts"),
    "streak": Kind("May keep going", "share",
                   "At least 2 of the next 3 games 3+ points above the earlier average.",
                   "other first good games"),
    "breakout": Kind("After a big game", "points", "Next game of the cheap players in the alert."),
    "role": Kind("New coach, new role", "share",
                 "At least half of the change in minutes lasted in the next game."),
    "cover": Kind("Stand-ins' minutes", "minutes",
                  "Players who had been filling in for an absent regular."),
    "loss": Kind("Key player out", "PIR",
                 "Team PIR versus its average with the player, first game without them."),
    "ideal": Kind("Ideal team, my budget", "points",
                  "With captain and coach, no changes between turns.", "my team", cases=8),
    "free": Kind("Ideal team, no limit", "points",
                 "With captain and coach, no changes between turns.", "my team", cases=8),
    "mine": Kind("My team", "points", "With captain and coach, no changes between turns.",
                 cases=8),
}


TRAITS = ("boards", "opening", "favourite")  # what good picks may have in common


@dataclass
class Result:
    """One graded prediction."""

    kind: str
    round: int
    name: str
    expected: float
    actual: float
    shown: bool  # suggested to the user, not only recorded for comparison
    version: str

    @property
    def miss(self) -> float:
        """Size of the error."""
        return abs(self.actual - self.expected)


@dataclass
class Total:
    """How one type of prediction has done."""

    kind: str
    n: int
    rounds: int
    expected: float
    actual: float
    margin: float | None  # uncertainty of the difference
    others: float | None
    verdict: str
    waiting: int = 0
    results: list[Result] = field(default_factory=list)

    @property
    def difference(self) -> float:
        """Actual minus expected."""
        return self.actual - self.expected


def _team(data: Data, now: dict[str, Projection], coaches: dict[str, float],
          players: list[str], chief: str) -> tuple[float, dict]:
    """Expected points of a squad in its best lineup, and what is needed to grade it."""
    entries = [lineup.entry(p, data.pos[p], now[p].turn if p in now else 3, now.get(p))
               for p in players]
    best = lineup.recommend(entries, min(e.turn for e in entries)).lineup
    expected = lineup.score(best, players, {p: x.expected for p, x in now.items()})
    return expected + coaches.get(chief, 0.0), {
        "players": players, "coach": chief, "field": best.field, "sixth": best.sixth,
        "captain": best.captain,
    }


def save(con: sqlite3.Connection, data: Data, rnd: int, now: str, version: str,
         params: Params | None = None) -> None:
    """Write everything predicted for round ``rnd``; does nothing once the round has started."""
    games = data.round_games(rnd)
    if not games or games[0].utc <= now:
        return
    projected = project_round(data, rnd, params=params)
    by_player, view = {p.player: p for p in projected}, View(data, params=params)
    rows: list[tuple[str, str, bool, dict]] = []
    for i, x in enumerate(risers.forecast(data, rnd, params)):
        content = {"team": x.team, "price": x.price}
        rows.append(("price", x.player, i < TOP_RISERS, content | {"expected": x.changes[0]}))
        if len(x.changes) == 3:
            rows.append(("price3", x.player, i < TOP_RISERS, content | {"expected": x.total}))
    for p in top(projected):
        rows.append(("top", p.player, True, {"team": p.team, "expected": p.expected}))
    for s in risers.starts(data, projected):
        rows.append(("streak", s.player, s.likely, {
            "team": s.team, "average": s.average,
            "expected": risers.KEEPS_GOING if s.likely else risers.FADES}))
    for b in risers.breakouts(data, rnd):
        if b.player in by_player:
            rows.append(("breakout", b.player, True, {
                "team": b.team, "expected": by_player[b.player].expected}))
    for r in impact.new_roles(view):
        if len(r.minutes) == 1:  # the evidence is about the game right after the first one
            rows.append(("role", r.player, True, {
                "team": r.team, "before": r.before, "first": r.minutes[0],
                "expected": impact.ROLE_LASTS[r.up]}))
    for team in view.team_lines:
        for c in view.covers(team).values():
            if p := by_player.get(c.player):
                rows.append(("cover", c.player, True, {
                    "team": p.team, "expected": p.minutes * p.play}))
    for k in impact.key_players(data, rnd, params):
        if not view.missed(k.player, k.team):
            rows.append(("loss", k.player, True, {"team": k.team, "expected": -k.loss}))
    own, chiefs = squad.get_squad(con), {c.team: c.expected for c in rank_coaches(data, rnd)}
    worth, teams = builder.squad_worth(con, data), {}
    if worth:
        teams["ideal"] = builder.ideal(con, data, rnd, worth, 1, params)[0]
        teams["mine"] = own
    teams["free"] = builder.ideal(con, data, rnd, None, 1, params)[0]
    for kind, t in teams.items():
        if not t:
            continue
        try:
            expected, content = _team(data, by_player, chiefs, list(t.players), t.coach)
        except ValueError:  # an incomplete squad
            continue
        rows.append((kind, "team", True, content | {"expected": expected}))
    with con:
        con.execute("DELETE FROM calls WHERE round=?", (rnd,))
        con.executemany(
            "INSERT OR REPLACE INTO calls VALUES (?,?,?,?,?,?,?)",
            [(rnd, kind, key, int(shown), now, version, json.dumps(content))
             for kind, key, shown, content in rows])


class _Played:
    """What really happened, by player and round."""

    def __init__(self, data: Data):
        self.data = data
        self.lines = {(p, x.team, x.round): x for p, ls in data.player_lines.items() for x in ls}
        self.teams = {(t, x.round): x for t, ls in data.team_lines.items() for x in ls}
        self.pir: dict[tuple[str, int], float] = defaultdict(float)
        for (_, team, rnd), x in self.lines.items():
            self.pir[team, rnd] += x.pir
        self.coaches = {r: actual_points(data, r)
                        for r in {x.round for ls in data.team_lines.values() for x in ls}}

    def minutes(self, player: str, team: str, rnd: int) -> float:
        x = self.lines.get((player, team, rnd))
        return x.minutes if x else 0.0

    def fantasy(self, player: str, team: str, rnd: int) -> float:
        x = self.lines.get((player, team, rnd))
        return x.fantasy if x and x.minutes > 0 else 0.0

    def price_change(self, player: str, call: dict, rounds: list[int]) -> float:
        price = call["price"]
        for r in rounds:
            if self.minutes(player, call["team"], r) > 0:
                price += risers.change(self.fantasy(player, call["team"], r), price)
            else:
                price -= risers.DNP_DROP
            price = max(price, risers.MIN_PRICE)
        return price - call["price"]

    def outcome(self, kind: str, player: str, rnd: int, call: dict) -> float | str:
        """Actual value; ``wait`` before the games are played, ``skip`` if it does not apply."""
        if kind in ("ideal", "free", "mine"):
            if rnd not in self.data.finished_rounds():
                return "wait"
            points = {p: x.fantasy for (p, _, r), x in self.lines.items()
                      if r == rnd and x.minutes > 0}
            chosen = lineup.Lineup(call["field"], call["sixth"], call["captain"])
            return (lineup.score(chosen, call["players"], points)
                    + self.coaches[rnd].get(call["coach"], 0.0))
        team = call["team"]
        rounds = list(range(rnd, rnd + (3 if kind in ("price3", "streak") else 1)))
        if any((team, r) not in self.teams for r in rounds):
            return "wait"
        if kind in ("price", "price3"):
            return self.price_change(player, call, rounds)
        if kind == "streak":
            good = [self.fantasy(player, team, r) >= call["average"] + risers.ABOVE
                    for r in rounds]
            return float(sum(good) >= 2)
        minutes = self.minutes(player, team, rnd)
        if kind == "role":
            return float((minutes - call["before"]) / (call["first"] - call["before"]) >= 0.5)
        if kind == "cover":
            return minutes
        if kind == "loss":
            before = [self.pir[team, x.round] for x in self.data.team_lines[team]
                      if x.round < rnd and self.minutes(player, team, x.round) > 0]
            return "skip" if minutes > 0 or not before else (
                self.pir[team, rnd] - sum(before) / len(before))
        return self.fantasy(player, team, rnd)


def _projections(con: sqlite3.Connection, played: _Played) -> list[Result]:
    """Grades of what every saved player projection contains."""
    versions = {r["round"]: r["version"] for r in con.execute("SELECT * FROM round_model")}
    result, games = [], set()
    for row in con.execute("SELECT * FROM predictions"):
        raw, rnd = json.loads(row["data"]), row["round"]
        p = Projection(**raw)
        team = played.teams.get((p.team, rnd))
        if not team:
            continue
        minutes = played.minutes(p.player, p.team, rnd)
        points = played.fantasy(p.player, p.team, rnd)

        def add(kind: str, name: str, expected: float, actual: float, shown: bool = True,
                rnd: int = rnd) -> None:
            result.append(Result(kind, rnd, name, expected, actual, shown, versions.get(rnd, "")))

        add("points", p.name, p.expected, points, bool(row["rank"]))
        if row["rank"]:
            has = {*upside(p), *(["favourite"] if p.win_prob >= FAVOURITE else [])}
            for trait in TRAITS:
                add(trait, p.name, p.expected, points, trait in has)
        if "play" in raw:  # not predicted before version 1.5
            kind = ("doubt" if p.status == "doubt" else
                    "regular" if p.play >= SURE_PLAY else "uncertain")
            add(kind, p.name, p.play, float(minutes > 0))
        if minutes > 0:
            add("minutes", p.name, p.minutes, minutes)
            add("range", p.name, 0.8, float(p.floor <= points <= p.ceiling))
        favourite, chance = (p.team, p.win_prob) if p.win_prob >= 0.5 else (p.opp, 1 - p.win_prob)
        game = (rnd, frozenset((p.team, p.opp)))
        if game not in games:
            games.add(game)
            won = (team.margin > 0) == (favourite == p.team)
            add("win", favourite, chance, float(won))
    return result


def _advice(con: sqlite3.Connection, played: _Played) -> list[Result]:
    """Grades of the saved captain, coach and trade suggestions."""
    versions = {r["round"]: r["version"] for r in con.execute("SELECT * FROM round_model")}
    names, result = played.data.names, []
    finished = set(played.data.finished_rounds())
    for row in con.execute("SELECT * FROM advice"):
        rnd, advice = row["round"], json.loads(row["data"])
        if rnd not in finished:
            continue
        version = versions.get(rnd, "")
        points = {p: x.fantasy for (p, _, r), x in played.lines.items()
                  if r == rnd and x.minutes > 0}
        coaches = played.coaches[rnd]
        for s in advice.get("captains", {}).get("league", [])[:1]:
            result.append(Result("captain", rnd, names[s["player"]], s["expected"],
                                 points.get(s["player"], 0.0), True, version))
        suggested = {c["team"]: c["expected"] for c in advice["coaches"]}
        for team, actual in coaches.items():
            result.append(Result("coach", rnd, team, suggested.get(team, 0.0), actual,
                                 team in suggested, version))
        for s in advice["swaps"]:
            source = coaches if s["pos"] == "Coach" else points
            label = played.data.teams if s["pos"] == "Coach" else names
            result.append(Result(
                "trade", rnd, f"{label[s['out']]} → {label[s['into']]}", s["gain"],
                source.get(s["into"], 0.0) - source.get(s["out"], 0.0), True, version))
    return result


def graded(con: sqlite3.Connection, data: Data) -> tuple[list[Result], dict[str, int]]:
    """All predictions whose games were played, and how many of each type still wait."""
    played = _Played(data)
    results, waiting = _projections(con, played) + _advice(con, played), defaultdict(int)
    for row in con.execute("SELECT * FROM calls ORDER BY round"):
        call, kind = json.loads(row["data"]), row["kind"]
        actual = played.outcome(kind, row["key"], row["round"], call)
        if actual == "wait":
            waiting[kind] += row["shown"]
        elif not isinstance(actual, str):
            name = data.names.get(row["key"], KINDS[kind].name)
            results.append(Result(kind, row["round"], name, call["expected"], actual,
                                  bool(row["shown"]), row["version"]))
    return results, dict(waiting)


def _margin(results: list[Result]) -> float | None:
    """Uncertainty of the average difference; results of one round are not independent."""
    by_round: dict[int, float] = defaultdict(float)
    mean = sum(r.actual - r.expected for r in results) / len(results)
    for r in results:
        by_round[r.round] += r.actual - r.expected - mean
    k = len(by_round)
    if k < 2:
        return None
    return CERTAIN * math.sqrt(k / (k - 1) * sum(v * v for v in by_round.values())) / len(results)


def summary(results: list[Result], waiting: dict[str, int] | None = None) -> list[Total]:
    """Expected versus actual for every type of prediction, with a careful conclusion."""
    totals = []
    mine = [r.actual for r in results if r.kind == "mine"]
    for kind, about in KINDS.items():
        group = [r for r in results if r.kind == kind]
        shown = [r for r in group if r.shown]
        wait = (waiting or {}).get(kind, 0)
        if not shown:
            totals.append(Total(kind, 0, 0, 0.0, 0.0, None, None,
                                "waiting for games" if wait else "nothing saved yet", wait))
            continue
        n, rounds = len(shown), len({r.round for r in shown})
        expected, actual = (sum(getattr(r, k) for r in shown) / n for k in ("expected", "actual"))
        rest = mine if kind in ("ideal", "free") else [
            r.actual for r in group if kind == "coach" or not r.shown]
        if kind in TRAITS:  # other picks, also compared with their projection
            rest = [r.actual - r.expected for r in group if not r.shown]
        margin = _margin(shown)
        if n < about.cases or rounds < MIN_ROUNDS or margin is None:
            verdict = "too early"
        elif abs(actual - expected) <= margin:
            verdict = "as expected"
        else:
            verdict = "we expect too much" if actual < expected else "we expect too little"
            if kind in TRAITS and actual > expected:
                verdict = "worth more weight"
        totals.append(Total(kind, n, rounds, expected, actual, margin,
                            sum(rest) / len(rest) if rest else None, verdict, wait, shown))
    return totals


def show(kind: str, value: float, signed: bool = False) -> str:
    """A value in the unit of its type."""
    if KINDS[kind].unit == "share":
        return f"{100 * value:+.0f}%" if signed else f"{100 * value:.0f}%"
    digits = 2 if KINDS[kind].unit == "credits" else 1
    return f"{value:+.{digits}f}" if signed or digits == 2 else f"{value:.{digits}f}"


def text(totals: list[Total]) -> list[str]:
    """Lines for ``elf review``."""
    return [
        f"- {KINDS[t.kind].name}: n={t.n} in {t.rounds} rounds, expected "
        f"{show(t.kind, t.expected)}, actual {show(t.kind, t.actual)}"
        + (f" (±{show(t.kind, t.margin).lstrip('+')})" if t.margin is not None else "")
        + (f", {KINDS[t.kind].others} {show(t.kind, t.others)}"
           if t.others is not None and KINDS[t.kind].others else "")
        + f"; {t.verdict}"
        for t in totals if t.n
    ]
