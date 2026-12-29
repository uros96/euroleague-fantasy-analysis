"""The maths: defense factors, pace, minutes and projections.

Everything is computed from a ``View`` that only sees games before a given moment, so the same code
serves both the picks and the backtest without leaking data from the future.
"""

import math
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace

# Bump on every change to the maths or the pick criteria and note the reason in ALGORITHM_LOG.md.
MODEL_VERSION = "1.6"
POSITIONS = ("Guard", "Forward", "Center")
MIN_PRICE = 4.0  # the game never goes below this
FRESH = 2  # missed games after which an absent teammate is no longer news
SURE_PLAY = 0.85  # from this chance of appearing a player counts as certain to play
DNP_DROP = 0.1  # price lost for a round the player sits out
MAX_MINUTES = 30.0  # upper limit for minutes gained through redistribution
WIN_BONUS = 0.1
STATUSES = {"out": "out", "doubt": "doubtful", "back": "returning"}
SMALL_ROLE = 15.0  # average minutes up to which a role counts as "small"
BOOM = 15.0  # fantasy points that count as a breakout game
PLAY_HALF_LIFE = 1.0  # games; the latest ones say the most about who the coach uses
PLAY_PRIOR = 0.5  # weight of the season share next to the recent games
OPENING_ODDS = 2.0  # odds of appearing double when a regular at the same position is newly out
OPENING_MINUTES = 14.0  # who counts as such a regular
DOUBT_CHANCE = 0.5
REGULAR_MINUTES = 14.0  # whose absence can explain a teammate's minutes
COVER_WINDOW = 5  # latest team games in which an absence still matters
COVER_GAIN = 6.0  # extra minutes that count as covering for someone
COVER_CUT = 0.3  # how far a stand-in goes back to the usual minutes once the regular is back
BOOM_MINUTES = 21.0  # average minutes small-role players got when they broke out


@dataclass(frozen=True)
class Params:
    """Model parameters; changed with the ``tune`` command."""

    minutes_half_life: float = 8.0  # about 10 games in practice; shorter is worse in the backtest
    absence_half_life: float = 3.0  # how quickly teammates take over an absent player's minutes
    home_edge: float = 0.4  # fantasy points added at home and taken off away
    missed_penalty: float = 1.3  # after missing the team's last game
    absence_share: float = 0.25  # share of the absent player's minutes that heirs really get
    rate_half_life: float = 12.0
    rate_prior_minutes: float = 100.0
    defense_prior_games: float = 8.0
    defense_weight: float = 0.5
    pace_weight: float = 1.0


@dataclass(frozen=True)
class TeamLine:
    """A team's performance in one game."""

    game: int
    round: int
    utc: str
    opp: str
    home: bool
    scale: float  # duration / 40 min
    pts: float
    margin: float
    poss: float  # possessions per 40 minutes
    pos_pir: dict[str, float]


@dataclass(frozen=True)
class PlayerLine:
    """A player's performance in one game."""

    game: int
    round: int
    utc: str
    team: str
    minutes: float
    pir: float
    won: bool

    @property
    def fantasy(self) -> float:
        """Fantasy points: PIR, with a 10% bonus for a win."""
        return self.pir * (1 + WIN_BONUS * self.won)


@dataclass(frozen=True)
class Game:
    """A scheduled game."""

    code: int
    round: int
    utc: str
    local_date: str
    home: str
    road: str
    played: bool


@dataclass
class Data:
    """All data from the database, in memory."""

    games: list[Game]
    teams: dict[str, str]
    team_lines: dict[str, list[TeamLine]]
    player_lines: dict[str, list[PlayerLine]]
    names: dict[str, str]
    pos: dict[str, str]
    prices: dict[str, tuple[float, int]]
    statuses: dict[str, str]
    moved: dict[str, str] = field(default_factory=dict)  # player -> new club
    details: dict[tuple[int, str], dict] = field(default_factory=dict)  # (game, player)
    confirmed: frozenset[str] = frozenset()  # players the user marked as playing
    coaches: dict[tuple[int, str], str] = field(default_factory=dict)  # (game, team) -> name

    def round_games(self, rnd: int) -> list[Game]:
        """Games of one round, by tip-off time."""
        return [g for g in self.games if g.round == rnd]

    def next_round(self) -> int | None:
        """First round that has unplayed games (postponed games are skipped)."""
        by_round: dict[int, list[Game]] = defaultdict(list)
        for g in self.games:
            by_round[g.round].append(g)
        for rnd in sorted(by_round):
            left = sum(not g.played for g in by_round[rnd])
            later_started = any(g.played for r, gs in by_round.items() if r > rnd for g in gs)
            if left and not later_started:
                return rnd
        return None

    def finished_rounds(self) -> list[int]:
        """Rounds whose games have all been played and loaded."""
        loaded = {line.game for lines in self.team_lines.values() for line in lines}
        rounds: dict[int, bool] = {}
        for g in self.games:
            rounds[g.round] = rounds.get(g.round, True) and g.played and g.code in loaded
        return sorted(r for r, done in rounds.items() if done)

    def price(self, player: str) -> float | None:
        """Entered price, moved by the estimated change for every round played since then."""
        if player not in self.prices:
            return None
        price, since = self.prices[player]
        lines = self.player_lines.get(player, [])
        by_round: dict[int, float] = defaultdict(float)
        for line in lines:
            if line.minutes > 0:
                by_round[line.round] += line.fantasy
        for rnd in self.finished_rounds():
            if rnd <= since or not lines:
                continue
            if rnd in by_round:
                price = max(MIN_PRICE, round(price + (by_round[rnd] - 1.1 * price) / 25, 1))
            elif any(x.round == rnd for x in self.team_lines.get(lines[-1].team, [])):
                price = max(MIN_PRICE, round(price - DNP_DROP, 1))  # the club played without him
        return price


def load(con: sqlite3.Connection) -> Data:
    """Load the database into memory. The fantasy position overrides the API position."""
    pos = {r["code"]: r["api_pos"] for r in con.execute("SELECT * FROM players")}
    prices: dict[str, tuple[float, int]] = {}
    for r in con.execute("SELECT * FROM fantasy"):
        if r["pos"]:
            pos[r["player"]] = r["pos"]
        if r["price"] is not None:
            prices[r["player"]] = (r["price"], r["price_round"])
    games = [
        Game(r["code"], r["round"], r["utc"], r["local_date"], r["home"], r["road"],
             bool(r["played"]))
        for r in con.execute("SELECT * FROM games ORDER BY utc, code")
    ]
    by_code = {g.code: g for g in games}
    raw = {(r["game"], r["team"]): r for r in con.execute("SELECT * FROM team_lines")}
    pos_pir: dict[tuple[int, str], dict[str, float]] = defaultdict(
        lambda: dict.fromkeys(POSITIONS, 0.0)
    )
    player_lines: dict[str, list[PlayerLine]] = defaultdict(list)
    for r in con.execute("SELECT * FROM player_lines"):
        g, key = by_code[r["game"]], (r["game"], r["team"])
        pos_pir[key][pos[r["player"]]] += r["pir"]
        won = raw[key]["pts"] > raw[(r["game"], raw[key]["opp"])]["pts"]
        player_lines[r["player"]].append(
            PlayerLine(g.code, g.round, g.utc, r["team"], r["secs"] / 60, r["pir"], won)
        )
    team_lines: dict[str, list[TeamLine]] = defaultdict(list)
    for (code, team), r in raw.items():
        g, scale = by_code[code], r["secs"] / 2400
        poss = (r["fga"] - r["oreb"] + r["tov"] + 0.44 * r["fta"]) / scale
        margin = r["pts"] - raw[(code, r["opp"])]["pts"]
        team_lines[team].append(
            TeamLine(code, g.round, g.utc, r["opp"], g.home == team, scale, r["pts"], margin,
                     poss, pos_pir[(code, team)])
        )
    for lines in (*player_lines.values(), *team_lines.values()):
        lines.sort(key=lambda x: (x.utc, x.game))
    last_team = {p: ls[-1].team for p, ls in player_lines.items()}
    reported = con.execute("SELECT * FROM injuries").fetchall()
    # Manual entry takes priority; "ok" means the player plays regardless of the report.
    statuses = {r["player"]: r["status"] for r in reported}
    manual = {r["player"]: r["status"] for r in con.execute("SELECT * FROM status")}
    statuses |= manual
    moved = {r["player"]: r["club"] for r in reported}
    listed = set(moved)
    for r in con.execute("SELECT * FROM cleared"):
        p, club = r["player"], r["club"]
        if p in listed or p not in player_lines or player_lines[p][-1].utc > r["removed"]:
            continue  # listed again, or has had a game since
        moved[p] = club
        # If the club has played without the player, being off the report meant nothing.
        waiting = not any(x.utc > r["removed"] for x in team_lines.get(club, []))
        if r["status"] and (waiting or r["status"] == "out"):
            statuses.setdefault(p, r["status"])
    details = {(r["game"], r["player"]): dict(r) for r in con.execute("SELECT * FROM details")}
    coaches = {(r["game"], r["team"]): r["name"]
               for r in con.execute("SELECT * FROM game_coaches WHERE name!=''")}
    return Data(
        details=details,
        coaches=coaches,
        games=games,
        teams={r["code"]: r["name"] for r in con.execute("SELECT * FROM teams")},
        team_lines=dict(team_lines),
        player_lines=dict(player_lines),
        names={r["code"]: r["name"] for r in con.execute("SELECT * FROM players")},
        pos=pos,
        prices=prices,
        statuses={p: s for p, s in statuses.items() if s != "ok"},
        confirmed=frozenset(p for p, s in manual.items() if s == "ok"),
        moved={
            p: club for p, club in moved.items() if p in last_team and last_team[p] != club
        },
    )


def _decayed(values: list[float], half_life: float) -> list[float]:
    """Weights for a chronological series: the last game counts 1, then it decays."""
    n = len(values)
    return [0.5 ** ((n - 1 - i) / half_life) for i in range(n)]


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


@dataclass
class Projection:
    """One player's projection for one game, with reasons."""

    player: str
    name: str
    team: str
    opp: str
    home: bool
    pos: str
    turn: int
    round: int
    utc: str
    base_minutes: float
    minutes: float
    rate: float  # PIR per minute
    defense: float
    pace: float
    win_prob: float
    pir: float
    fantasy: float
    floor: float
    ceiling: float
    average: float  # season average of fantasy points
    l5: float  # average PIR over the last 5
    games: int
    confidence: str
    d_l3: float
    d_l5: float
    d_season: float
    missed: int
    status: str = ""
    price: float | None = None
    signals: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    alternatives: list[str] = field(default_factory=list)
    score: float = 0.0
    l10: float | None = None  # average PIR over the last 10
    season_minutes: float = 0.0
    openings: list[str] = field(default_factory=list)  # who ahead of the player is not playing
    fresh: list[str] = field(default_factory=list)  # openings at most FRESH games old
    potential: float = 0.0  # points if the player got BOOM_MINUTES minutes
    trend: float | None = None  # L3 minus L10; informational only, not used in the projection
    play: float = 1.0  # chance of appearing at all; ``fantasy`` assumes the player does

    @property
    def expected(self) -> float:
        """Points to count on: the projection times the chance of appearing."""
        return self.fantasy * self.play

    def to_dict(self) -> dict:
        """Form stored in the database."""
        return asdict(self)


@dataclass(frozen=True)
class Cover:
    """Minutes a player got while a regular at the same position was out."""

    player: str
    regular: str
    rounds: list[int]  # which of the latest rounds the regular missed
    without: float  # average minutes in those rounds
    usual: float  # average minutes when the regular plays, counting games sat out
    state: str  # the regular is "back", "doubt" or "out"


class View:
    """A slice of the data: only games that started before ``before``."""

    def __init__(self, data: Data, before: str | None = None, params: Params | None = None):
        self.data = data
        self.params = params or Params()
        cut = before or "9999"
        self.team_lines = {
            t: kept for t, ls in data.team_lines.items() if (kept := [x for x in ls if x.utc < cut])
        }
        self.player_lines = {
            p: kept
            for p, ls in data.player_lines.items()
            if (kept := [x for x in ls if x.utc < cut])
        }
        self.by_game = {
            (x.game, t): x for t, ls in self.team_lines.items() for x in ls
        }
        self.minutes = {
            (x.game, p): x.minutes for p, ls in self.player_lines.items() for x in ls
        }
        self.league_pace = _mean([x.poss for ls in self.team_lines.values() for x in ls]) or 72.0
        self.rosters: dict[str, list[str]] = defaultdict(list)
        for p, ls in self.player_lines.items():
            self.rosters[data.moved.get(p, ls[-1].team)].append(p)
        self.pos_rate = self._position_rates()
        self.lineups: dict[tuple[int, str], list[str]] = defaultdict(list)
        for p, ls in self.player_lines.items():
            for x in ls:
                self.lineups[(x.game, x.team)].append(p)
        self._weak_boards: set[str] | None = None
        self._factors: dict[tuple[str, str, int, bool], float] = {}
        self._covers: dict[str, list[Cover]] = {}

    def _position_rates(self) -> dict[str, float]:
        pir, mins = defaultdict(float), defaultdict(float)
        for p, ls in self.player_lines.items():
            for x in ls:
                pir[self.data.pos[p]] += x.pir
                mins[self.data.pos[p]] += x.minutes
        return {p: pir[p] / mins[p] if mins[p] else 0.4 for p in POSITIONS}

    def defense_factor(self, team: str, pos: str, last: int = 0, per_poss: bool = False) -> float:
        """How much PIR a team allows to a position versus expected (1.20 = 20% more).

        Parameters
        ----------
        team : str
            The defending team.
        pos : str
            Position of the opposing players.
        last : int
            Number of most recent games; 0 means the whole season.
        per_poss : bool
            Per possession instead of per 40 minutes (projections, so pace is not counted twice).
        """
        key = (team, pos, last, per_poss)
        if key in self._factors:
            return self._factors[key]

        def value(x: TeamLine) -> float:
            return x.pos_pir[pos] / x.scale / (x.poss if per_poss else 1.0)

        allowed = expected = 0.0
        for d in self.team_lines.get(team, [])[-last:]:
            others = [value(x) for x in self.team_lines[d.opp] if x.game != d.game]
            if others:
                allowed += value(self.by_game[(d.game, d.opp)])
                expected += _mean(others)
        result = allowed / expected if expected > 0 else 1.0
        self._factors[key] = result
        return result

    def pace(self, team: str) -> float:
        """A team's average number of possessions per 40 minutes."""
        return _mean([x.poss for x in self.team_lines.get(team, [])]) or self.league_pace

    def expected_pace(self, a: str, b: str) -> float:
        """Expected pace of the game."""
        return self.pace(a) * self.pace(b) / self.league_pace

    def win_probability(self, team: str, opp: str, home: bool) -> float:
        """Rough win probability from average point difference and home court."""

        def strength(t: str) -> float:
            ls = self.team_lines.get(t, [])
            return sum(x.margin for x in ls) / (len(ls) + 5)

        edge = strength(team) - strength(opp) + (3.5 if home else -3.5)
        return 0.5 * (1 + math.erf(edge / 11.5 / math.sqrt(2)))

    def base_minutes(self, player: str) -> float:
        """Expected minutes: weighted average of the games the player appeared in."""
        mins = [x.minutes for x in self.player_lines.get(player, []) if x.minutes > 0]
        if not mins:
            return 0.0
        w = _decayed(mins, self.params.minutes_half_life)
        return sum(a * b for a, b in zip(w, mins, strict=True)) / sum(w)

    def missed(self, player: str, team: str) -> int:
        """How many of the team's latest games in a row the player did not appear in."""
        count = 0
        for x in reversed(self.team_lines.get(team, [])):
            if self.minutes.get((x.game, player), 0) > 0:
                break
            count += 1
        return count

    def played_share(self, player: str, team: str) -> float:
        """Share of the team's recent (weighted) games in which the player appeared.

        When an injured player has been out for long, teammates have already taken over the minutes.
        """
        games = self.team_lines.get(team, [])
        w = _decayed([0.0] * len(games), self.params.absence_half_life)
        on = [self.minutes.get((x.game, player), 0) > 0 for x in games]
        return sum(a for a, o in zip(w, on, strict=True) if o) / sum(w) if w else 0.0

    def play_chance(self, player: str, team: str, opening: bool = False) -> float:
        """Chance that the coach uses the player, from how often they have appeared lately.

        Parameters
        ----------
        opening : bool
            A regular at the same position is newly out, which doubles the odds.
        """
        if player in self.data.confirmed:
            return 1.0
        # After a transfer only the games for the previous club say anything.
        club = team if player not in self.data.moved else self.player_lines[player][-1].team
        on = [self.minutes.get((x.game, player), 0) > 0 for x in self.team_lines.get(club, [])]
        on = on[next((i for i, o in enumerate(on) if o), len(on)):]
        status = self.data.statuses.get(player)
        if status in ("doubt", "back"):
            # The latest absence is an injury, so the role before it is what counts.
            while on and not on[-1]:
                on.pop()
            role = sum(on) / len(on) if on else 0.0
            return role * (DOUBT_CHANCE if status == "doubt" else 1.0)
        if not on:
            return 0.0
        w = _decayed([0.0] * len(on), PLAY_HALF_LIFE)
        season = sum(on) / len(on)
        recent = sum(a for a, o in zip(w, on, strict=True) if o)
        chance = (recent + PLAY_PRIOR * season) / (sum(w) + PLAY_PRIOR)
        base = self.base_minutes(player)
        if on[-1]:
            # A regular who is back was injured or rested, so the absence says nothing.
            chance += (1 - chance) * min(max((base - 18) / 2, 0.0), 1.0)
        # Someone used only for a few minutes is the first one left out.
        chance *= min(1.0, 0.5 + 0.05 * base)
        if opening:
            chance = chance * OPENING_ODDS / (1 - chance + chance * OPENING_ODDS)
        return chance

    def covers(self, team: str) -> dict[str, Cover]:
        """Players of a team whose recent minutes came while a regular was out."""
        if team not in self._covers:
            self._covers[team] = self._find_covers(team)
        result: dict[str, Cover] = {}
        for c in self._covers[team]:
            status = self.data.statuses.get(c.regular)
            c = replace(c, state=status) if status in STATUSES else c
            old = result.get(c.player)
            if old is None or c.without - c.usual > old.without - old.usual:
                result[c.player] = c
        return result

    def _find_covers(self, team: str) -> list[Cover]:
        """All such pairs, judged only from who played; statuses are applied later."""
        games, roster, result = self.team_lines.get(team, []), self.rosters[team], []

        def average(player: str, part: list[TeamLine]) -> float:
            return _mean([self.minutes.get((x.game, player), 0) for x in part])

        for q in roster:
            on = [self.minutes.get((x.game, q), 0) > 0 for x in games]
            if True not in on or self.base_minutes(q) < REGULAR_MINUTES:
                continue
            present = [x for x, o in zip(games, on, strict=True) if o]
            first = max(on.index(True), len(games) - COVER_WINDOW)  # not yet in the team before
            absent = [x for x, o in zip(games[first:], on[first:], strict=True) if not o]
            if len(absent) < 2 or len(present) < 3:
                continue
            for p in roster:
                if p == q or self.data.pos[p] != self.data.pos[q]:
                    continue
                without, usual = average(p, absent), average(p, present)
                if without >= 10 and without - usual >= COVER_GAIN:
                    result.append(Cover(p, q, [x.round for x in absent], without, usual,
                                        "back" if on[-1] else "out"))
        return result

    def redistribute(
        self, team: str, absent: list[str], returning: list[str]
    ) -> tuple[dict[str, float], dict[str, dict[str, float]]]:
        """Teammates' minutes when someone is out or returning.

        Returns
        -------
        tuple
            Minutes per player and, for each, who they came from (+) or go to (−).
        """
        active = [p for p in self.rosters[team] if p not in absent]
        minutes = {p: self.base_minutes(p) for p in active if self.missed(p, team) < 2}
        source: dict[str, dict[str, float]] = defaultdict(dict)
        for p, c in self.covers(team).items():
            # Someone only now returning is handled at the end.
            if c.state == "back" and p in minutes and c.regular not in (*absent, *returning):
                loss = COVER_CUT * max(minutes[p] - c.usual, 0.0)
                minutes[p] -= loss
                source[p][c.regular] = -loss
        base = dict(minutes)
        for out in absent:
            pool = self.base_minutes(out) * self.played_share(out, team)
            pool *= self.params.absence_share
            left = pool
            weights = self._heirs(team, out, list(minutes))
            for _ in range(6):  # the excess above the limit goes to the others
                room = {p: max(MAX_MINUTES, base[p]) - minutes[p] for p in weights}
                open_ = {p: w for p, w in weights.items() if room[p] > 0.01}
                total = sum(open_.values())
                if left < 0.05 or not total:
                    break
                given = {p: min(left * w / total, room[p]) for p, w in open_.items()}
                for p, extra in given.items():
                    minutes[p] += extra
                    source[p][out] = source[p].get(out, 0.0) + extra
                left -= sum(given.values())
        for back in returning:
            need = self.base_minutes(back) * (1 - self.played_share(back, team))
            same = [p for p in minutes if p != back and self.data.pos[p] == self.data.pos[back]]
            total = sum(minutes[p] for p in same)
            for p in same:
                loss = min(minutes[p] * 0.6, need * minutes[p] / total) if total else 0.0
                minutes[p] -= loss
                source[p][back] = -loss
        return minutes, source

    def _heirs(self, team: str, out: str, mates: list[str]) -> dict[str, float]:
        """Who takes the minutes: games without the player first, otherwise the same position."""
        games = self.team_lines.get(team, [])
        without = [x.game for x in games if self.minutes.get((x.game, out), 0) <= 0]
        with_ = [x.game for x in games if self.minutes.get((x.game, out), 0) > 0]
        if len(without) >= 2 and len(with_) >= 2:
            gains = {}
            for p in mates:
                a = [m for g in without if (m := self.minutes.get((g, p), 0)) > 0]
                b = [m for g in with_ if (m := self.minutes.get((g, p), 0)) > 0]
                if len(a) >= 2 and len(b) >= 2 and _mean(a) - _mean(b) > 1:
                    gains[p] = _mean(a) - _mean(b)
            if gains:
                return gains
        same = {p: self.base_minutes(p) for p in mates if self.data.pos[p] == self.data.pos[out]}
        return same or {p: self.base_minutes(p) for p in mates}

    def rate(self, player: str) -> float:
        """PIR per minute, weighted towards recent games and shrunk to the position average."""
        ls = [x for x in self.player_lines.get(player, []) if x.minutes > 0]
        w = _decayed([0.0] * len(ls), self.params.rate_half_life)
        prior = self.params.rate_prior_minutes
        pir = sum(a * x.pir for a, x in zip(w, ls, strict=True))
        mins = sum(a * x.minutes for a, x in zip(w, ls, strict=True))
        return (pir + prior * self.pos_rate[self.data.pos[player]]) / (mins + prior)

    def _spread(self, ls: list[PlayerLine], fantasy: float) -> float:
        """Standard deviation of fantasy points, shrunk towards what is typical for that level."""
        typical = 4.5 + 0.28 * max(fantasy, 0)
        values = [x.fantasy for x in ls]
        mean = _mean(values)
        ss = sum((v - mean) ** 2 for v in values)
        return math.sqrt((ss + 10 * typical**2) / (max(len(values) - 1, 0) + 10))

    def weak_rebounding(self) -> set[str]:
        """The five teams whose opponents collect the most rebounds."""
        if self._weak_boards is None:
            allowed: dict[str, list[float]] = defaultdict(list)
            for team, lines in self.team_lines.items():
                for x in lines:
                    reb = [self.data.details[(x.game, p)]["reb"]
                           for p in self.lineups.get((x.game, x.opp), [])
                           if (x.game, p) in self.data.details]
                    if reb:
                        allowed[team].append(sum(reb))
            top = sorted(allowed, key=lambda t: -_mean(allowed[t]))[:5]
            self._weak_boards = set(top)
        return self._weak_boards

    def extra_signals(self, p: "Projection") -> list[tuple[str, str]]:
        """Signals that are only tracked, they do not change the projection or the picks."""
        ls = [x for x in self.player_lines[p.player] if x.minutes > 0]
        rows = [(x, self.data.details.get((x.game, p.player))) for x in ls]
        rows = [(x, d) for x, d in rows if d]
        if len(rows) < 5:
            return []
        result = []
        reb30 = 30 * sum(d["reb"] for _, d in rows) / sum(x.minutes for x, _ in rows)
        if reb30 >= 7 and p.opp in self.weak_rebounding():
            result.append(("rebounder", f"Rebounder against weak rebounding: {reb30:.1f} per 30"))

        def accuracy(part: list) -> tuple[float, float]:
            tried = sum(d["fg3a"] for _, d in part)
            return (sum(d["fg3m"] for _, d in part) / tried if tried else 0.0), tried

        (season, threes), (recent, tried) = accuracy(rows), accuracy(rows[-3:])
        shots = sum(d["fga"] for _, d in rows)
        if tried and shots and threes / shots >= 0.5 and recent <= season - 0.10:
            result.append(("cold3", f"Caution, cold from three: {recent:.0%} in the last 3, "
                                    f"season {season:.0%}"))
        return result

    def project(self, player: str, game: Game, turn: int, minutes: float) -> Projection:
        """One player's projection for a given game and minutes."""
        d, prm = self.data, self.params
        ls = [x for x in self.player_lines[player] if x.minutes > 0]
        team = d.moved.get(player, self.player_lines[player][-1].team)
        home = game.home == team
        opp = game.road if home else game.home
        pos = d.pos[player]
        n = len(self.team_lines.get(opp, []))
        raw = self.defense_factor(opp, pos, per_poss=True)
        defense = 1 + (raw - 1) * n / (n + prm.defense_prior_games) * prm.defense_weight
        pace = 1 + (self.expected_pace(team, opp) / self.pace(team) - 1) * prm.pace_weight
        rate = self.rate(player)
        win = self.win_probability(team, opp, home)
        missed = self.missed(player, team)
        bonus = prm.home_edge if home else -prm.home_edge
        bonus -= prm.missed_penalty if missed else 0.0
        pir = rate * minutes * defense * pace + bonus / (1 + WIN_BONUS * win)
        fantasy = pir * (1 + WIN_BONUS * win)
        sd = self._spread(ls, fantasy)
        recent = [x.minutes for x in ls[-8:]]
        mean_min = _mean(recent)
        cv = (
            math.sqrt(_mean([(m - mean_min) ** 2 for m in recent])) / mean_min if mean_min else 1.0
        )
        base = self.base_minutes(player)
        points = (len(ls) >= 8) + (cv < 0.25) + (mean_min >= 15) - (abs(minutes - base) >= 4)
        points -= 2 * (missed > 0) + 3 * (d.statuses.get(player) in ("doubt", "back"))
        return Projection(
            player=player, name=d.names[player], team=team, opp=opp, home=home, pos=pos,
            turn=turn, round=game.round, utc=game.utc, base_minutes=base, minutes=minutes,
            rate=rate, defense=defense, pace=pace, win_prob=win, pir=pir, fantasy=fantasy,
            floor=fantasy - 1.28 * sd, ceiling=fantasy + 1.28 * sd,
            average=_mean([x.fantasy for x in ls]), l5=_mean([x.pir for x in ls[-5:]]),
            games=len(ls),
            confidence="high" if points >= 3 else "medium" if points >= 1 else "low",
            d_l3=self.defense_factor(opp, pos, 3), d_l5=self.defense_factor(opp, pos, 5),
            d_season=self.defense_factor(opp, pos), missed=missed,
            status=d.statuses.get(player, ""), price=d.price(player),
            season_minutes=_mean([x.minutes for x in ls]),
            potential=rate * max(BOOM_MINUTES, minutes) * defense * pace * (1 + WIN_BONUS * win),
            l10=_mean([x.pir for x in ls[-10:]]),
            trend=_mean([x.pir for x in ls[-3:]]) - _mean([x.pir for x in ls[-10:]]),
        )


def turns(games: list[Game]) -> dict[str, int]:
    """Turn number for each date in the round."""
    return {day: i + 1 for i, day in enumerate(sorted({g.local_date for g in games}))}


def project_round(
    data: Data, rnd: int, before: str | None = None, params: Params | None = None
) -> list[Projection]:
    """Projections for all players in the round, with signals, ordered by score.

    Parameters
    ----------
    before : str | None
        Only games before this moment are visible; defaults to the start of the round.
    """
    games = data.round_games(rnd)
    if not games:
        return []
    view = View(data, before or games[0].utc, params)
    turn_of = turns(games)
    out: list[Projection] = []
    for g in games:
        for team in (g.home, g.road):
            out += _project_team(view, g, team, turn_of[g.local_date])
    out.sort(key=lambda p: -p.score)
    return out


def _project_team(view: View, g: Game, team: str, turn: int) -> list[Projection]:
    data = view.data
    roster = view.rosters[team]
    absent = [p for p in roster if data.statuses.get(p) == "out"]
    # A player who moved to another club leaves minutes behind.
    absent += [
        p for p, new in data.moved.items()
        if new != team and p in view.player_lines and view.player_lines[p][-1].team == team
    ]
    doubtful = [p for p in roster if data.statuses.get(p) == "doubt"]
    returning = [p for p in roster if data.statuses.get(p) == "back"]
    minutes, source = view.redistribute(team, absent, returning)
    for p in doubtful + returning:
        minutes.setdefault(p, view.base_minutes(p))
    opened = {
        data.pos[q] for q in absent
        if view.base_minutes(q) >= OPENING_MINUTES
        and view.missed(q, view.player_lines[q][-1].team) == 0
    }
    result = []
    for p, mins in minutes.items():
        if mins <= 0:
            continue
        proj = view.project(p, g, turn, mins)
        proj.play = view.play_chance(p, team, data.pos[p] in opened)
        _add_signals(view, proj, source.get(p, {}))
        proj.openings = _openings(view, team, p, absent)
        proj.fresh = _openings(view, team, p, absent, FRESH)
        result.append(proj)
    # Both variants for doubtful players: the main projection assumes they play, this is the other.
    for q in doubtful:
        alt, _ = view.redistribute(team, [*absent, q], returning)
        for proj in result:
            gain = alt.get(proj.player, 0) - proj.minutes
            if proj.player != q and gain >= 2:
                other = view.project(proj.player, g, turn, alt[proj.player])
                proj.alternatives.append(
                    f"If {data.names[q]} is out: {other.minutes:.0f} min, "
                    f"about {other.fantasy:.0f} points"
                )
    return result


def _openings(view: View, team: str, player: str, absent: list[str], limit: int = 6) -> list[str]:
    """Rotation players at the same position who are not playing and so leave room.

    After ``limit`` missed games the rotation has settled, so it is no longer a new opening.
    """
    data, result = view.data, []
    for q in dict.fromkeys([*absent, *view.rosters[team]]):
        if q == player or data.pos[q] != data.pos[player] or view.base_minutes(q) < 18:
            continue
        missed = view.missed(q, team)
        if q in absent:
            if missed <= limit:
                result.append(f"{data.names[q]} {'has left' if q in data.moved else 'is out'}")
        elif data.statuses.get(q) == "doubt" and limit > FRESH:  # may still play
            result.append(f"{data.names[q]} is doubtful")
        elif q not in data.statuses and 1 <= missed <= limit:
            result.append(f"{data.names[q]} missed {missed}")
    return result


def small_role(p: Projection) -> bool:
    """A small-role player who is currently in the rotation."""
    return p.season_minutes <= SMALL_ROLE and p.games >= 3 and p.missed <= 1


def hidden_aces(projections: list[Projection], limit: int = 12) -> list[Projection]:
    """Small role but high PIR per minute (top third), by potential times the chance of playing.

    An opening is only a label: in the backtest it did not raise the chance of a breakout.
    """
    small = [p for p in projections if small_role(p)]
    if not small:
        return []
    threshold = sorted(p.rate for p in small)[int(len(small) * 2 / 3)]
    good = [p for p in small if p.rate >= threshold and p.status not in ("out", "doubt")]
    return sorted(good, key=lambda p: -p.potential * p.play)[:limit]


def _add_signals(view: View, p: Projection, source: dict[str, float]) -> None:
    """Add signals, reasons and the ranking score."""
    names = view.data.names
    opp = view.data.teams.get(p.opp, p.opp)
    gained = {q: m for q, m in source.items() if m > 0}
    lost = {q: -m for q, m in source.items() if m < 0}
    for signal, reason in view.extra_signals(p):
        p.signals.append(signal)
        p.reasons.append(reason)
    if p.d_l5 >= 1.10 and p.d_season >= 1.05:
        p.signals.append("matchup")
        p.reasons.append(
            f"{opp} defends {p.pos.lower()}s poorly: L5 {p.d_l5:.2f}, season {p.d_season:.2f}"
        )
    if sum(gained.values()) >= 3:
        p.signals.append("role")
        who = ", ".join(names[q] for q in gained)
        p.reasons.append(f"New role, out: {who} (+{sum(gained.values()):.0f} min)")
    played = [x.minutes for x in view.player_lines[p.player] if x.minutes > 0]
    trend = _mean(played[-3:]) - _mean(played)
    if len(played) >= 5 and trend >= 3:
        p.signals.append("minutes")
        p.reasons.append(f"Minutes rising: L3 {_mean(played[-3:]):.0f}, season {_mean(played):.0f}")
    if p.pace >= 1.03:
        p.signals.append("pace")
        p.reasons.append(f"Fast game: +{(p.pace - 1) * 100:.0f}% possessions versus their average")
    if p.price is not None and p.price <= 8 and trend >= 2 and p.d_season >= 1.05:
        p.signals.append("cheap")
        p.reasons.append(f"Cheap option: {p.price:.1f} cr")
    if sum(lost.values()) >= 2:
        who = ", ".join(names[q] for q in lost)
        be = "is" if len(lost) == 1 else "are"
        p.reasons.append(f"Caution, {who} {be} back (−{sum(lost.values()):.0f} min)")
    if p.missed:
        p.reasons.append(f"Caution, games missed in a row: {p.missed}")
    if p.status:
        p.reasons.append(f"Status: {STATUSES[p.status]}")
    # T1 has a fallback so the ceiling matters, later turns need a safe floor. A "breakout" is
    # a projection above the player's own average.
    edge = p.ceiling if p.turn == 1 else p.floor
    p.score = 0.6 * p.fantasy + 0.4 * edge + (p.fantasy - p.average)


def pick(projections: list[Projection], per_pos: int = 5) -> list[Projection]:
    """Picks: the best per position in each turn, only with at least one real signal."""
    counts: dict[tuple[int, str], int] = defaultdict(int)
    result = []
    for p in projections:
        # Rising minutes and pace alone bring no edge in the backtest, so they only supplement.
        strong = {"matchup", "role", "cheap"} & set(p.signals)
        key = (p.turn, p.pos)
        if not strong or p.minutes < 14 or p.missed or p.status == "doubt":
            continue
        if p.fantasy <= p.average:  # not expected to beat the player's own average
            continue
        if counts[key] < per_pos:
            counts[key] += 1
            result.append(p)
    return result


def upside(p: Projection) -> dict[str, str]:
    """What good picks have had in common, with a reason. Not used in the projection."""
    found = {}
    if "rebounder" in p.signals:
        found["boards"] = "a rebounder against a team that rebounds poorly"
    if p.fresh:
        found["opening"] = "; ".join(p.fresh)
    return found


def top(projections: list[Projection], per_pos: int = 3) -> list[Projection]:
    """The players to rely on: most expected points per position and turn, signal or not.

    Anyone listed as doubtful or returning, or unlikely to play, is left out.
    """
    counts: dict[tuple[int, str], int] = defaultdict(int)
    result = []
    for p in sorted(projections, key=lambda p: (p.turn, -p.expected)):
        if p.status or p.play < SURE_PLAY:
            continue
        if counts[p.turn, p.pos] < per_pos:
            counts[p.turn, p.pos] += 1
            result.append(p)
    return result


def without_statuses(data: Data) -> Data:
    """Copy without today's statuses, transfers and prices (they do not apply to past rounds)."""
    return replace(data, statuses={}, moved={}, prices={}, confirmed=frozenset())
