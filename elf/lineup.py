"""Lineup for the round and what to change between turns.

Between turns, only players who have not played yet may come on or become captain. A player moved
to the bench keeps half of the points, so a change pays off when the starter scored less than the
replacement is expected to score.
"""

import random
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import combinations

from . import captain
from .model import POSITIONS, Projection
from .squad import DOUBT_CHANCE, FORMATIONS, SLOTS

SAMPLES = 120
MIN_GAIN = 0.3  # smaller expected gains are not worth a change


@dataclass(frozen=True)
class Entry:
    """A squad player during the round."""

    code: str
    pos: str
    turn: int
    mean: float
    spread: float
    points: float | None = None  # known once the game is over
    proj: Projection | None = field(default=None, compare=False)

    @property
    def value(self) -> float:
        """Actual points if known, otherwise the expected ones."""
        return self.mean if self.points is None else self.points


@dataclass
class Lineup:
    """Starting five, sixth man and captain; everyone else is on the bench."""

    field: list[str]
    sixth: str
    captain: str


@dataclass
class Watch:
    """When to replace a starter after their game."""

    player: str
    into: str
    below: float


@dataclass
class Change:
    """Recommended lineup before a turn, compared with the current one."""

    lineup: Lineup
    off: list[str] = field(default_factory=list)  # to the bench
    on: list[str] = field(default_factory=list)  # from the bench
    gain: float = 0.0
    captain_limit: float | None = None  # the captain who has played is kept from this score
    watch: list[Watch] = field(default_factory=list)


def entry(code: str, pos: str, turn: int, proj: Projection | None,
          points: float | None = None) -> Entry:
    """Build an entry; a player without a projection is not expected to play."""
    if proj is None:
        return Entry(code, pos, turn, 0.0, 0.1, points)
    chance = DOUBT_CHANCE if proj.status == "doubt" else 1.0
    return Entry(code, pos, turn, proj.fantasy * chance, captain.spread(proj), points, proj)


def problem(positions: dict[str, str], lineup: Lineup) -> str:
    """Why the lineup is not valid under the rules, or an empty string."""
    count = Counter(positions.get(p) for p in lineup.field)
    if len(set(lineup.field)) != 5 or tuple(count[p] for p in POSITIONS) not in FORMATIONS:
        return "the starting five must be 2-2-1, 1-2-2, 2-1-2, 1-3-1 or 3-1-1 (G-F-C)"
    if lineup.sixth not in positions or lineup.sixth in lineup.field:
        return "choose one sixth man outside the starting five"
    if lineup.captain not in lineup.field:
        return "the captain must be in the starting five"
    return ""


def score(lineup: Lineup, players: list[str], points: dict[str, float]) -> float:
    """Fantasy points of the ten players in this lineup, without the coach."""
    full = {*lineup.field, lineup.sixth}
    total = sum(points.get(p, 0.0) * (1.0 if p in full else 0.5) for p in players)
    return total + points.get(lineup.captain, 0.0)


@lru_cache(maxsize=64)
def all_lineups(
    entries: tuple[Entry, ...], on_field: frozenset[str], sixth: str
) -> list[tuple[frozenset[str], str]]:
    """All lineups still reachable: whoever has played can only stay or go to the bench."""
    result = []
    by_pos = {
        pos: [e.code for e in entries
              if e.pos == pos and (e.points is None or e.code in on_field)]
        for pos in POSITIONS
    }
    sixths = [e.code for e in entries if e.points is None or e.code == sixth]
    for shape in FORMATIONS:
        for g in combinations(by_pos["Guard"], shape[0]):
            for f in combinations(by_pos["Forward"], shape[1]):
                for c in combinations(by_pos["Center"], shape[2]):
                    five = frozenset(g + f + c)
                    result += [(five, s) for s in sixths if s not in five]
    return result


Key = tuple[frozenset[str], str]


@lru_cache(maxsize=64)
def _scores(
    entries: tuple[Entry, ...], on_field: frozenset[str], sixth: str, turn: int, samples: int
) -> tuple[dict[Key, float], dict[Key, float]]:
    """Expected points of the six full-value players when later changes are allowed.

    The key is what is fixed once the turn is over: who of those who have played is on the floor.
    Results of the turn are sampled, and the best lineup reachable afterwards is taken each time.
    """
    options = all_lineups(entries, on_field, sixth)
    current = {e.code for e in entries if e.points is None and e.turn == turn}
    fixed = _fixed(entries, turn)
    keyed = [(five, s, _key(five, s, fixed)) for five, s in options]
    keys = list(dict.fromkeys(k for *_, k in keyed))
    reachable = {
        d: [k for k in keys if k[0] <= d[0] and k[1] in ("", d[1])] for d in keys
    }
    total = dict.fromkeys(keys, 0.0)
    rng = random.Random(1)
    noise: list[list[float]] = []
    for _ in range(samples // 2):
        draw = [rng.gauss(0, 1) for _ in entries]
        noise += [draw, [-x for x in draw]]
    for draw in noise:
        value = {e.code: e.value + (z * e.spread if e.code in current else 0.0)
                 for e, z in zip(entries, draw, strict=True)}
        best = dict.fromkeys(keys, float("-inf"))
        for five, s, k in keyed:
            v = value[s] + sum(value[p] for p in five)
            if v > best[k]:
                best[k] = v
        for d in keys:
            total[d] += max(best[k] for k in reachable[d])
    mean = {e.code: e.value for e in entries}
    return ({k: v / len(noise) for k, v in total.items()},
            {(five, s): mean[s] + sum(mean[p] for p in five) for five, s in options})


def _fixed(entries: tuple[Entry, ...], turn: int) -> set[str]:
    """Players who will have played once ``turn`` is over, so they cannot come on again."""
    return {e.code for e in entries if e.points is not None or e.turn == turn}


def _key(five: frozenset[str], sixth: str, fixed: set[str]) -> Key:
    return five & fixed, sixth if sixth in fixed else ""


def _choose_captain(
    entries: list[Entry], lineup: Lineup | None
) -> tuple[str, float, float | None]:
    """Captain, the gain from switching and the score from which a played captain is kept."""
    steps = captain.plan([e.proj for e in entries if e.points is None and e.proj])
    by = {e.code: e for e in entries}
    now = by.get(lineup.captain) if lineup else None
    if now and now.points is not None:
        if not steps or now.points >= steps[0].value:
            return now.code, 0.0, steps[0].value if steps else None
        return steps[0].player, steps[0].value - now.points, steps[0].value
    if steps:
        gain = max(0.0, steps[0].value - now.mean) if now and now.code != steps[0].player else 0.0
        return steps[0].player, gain, None
    if now:
        return now.code, 0.0, None
    free = [e for e in entries if e.points is None]
    return max(free or entries, key=lambda e: e.value).code, 0.0, None


def recommend(
    entries: list[Entry], turn: int, lineup: Lineup | None = None, samples: int = SAMPLES
) -> Change:
    """Best lineup before ``turn``, reachable from the current one.

    Parameters
    ----------
    lineup : Lineup | None
        Lineup in force; ``None`` before the round, when everything is still free.

    Raises
    ------
    ValueError
        When the squad is not complete.
    """
    if Counter(e.pos for e in entries) != Counter(SLOTS):
        raise ValueError("the lineup needs a full squad of 4 guards, 4 forwards and 2 centers")
    group = tuple(sorted(entries, key=lambda e: e.code))
    on_field = frozenset(lineup.field if lineup else ())
    sixth = lineup.sixth if lineup else ""
    scores, means = _scores(group, on_field, sixth, turn, samples)
    fixed = _fixed(group, turn)
    leader, captain_gain, limit = _choose_captain(entries, lineup)
    allowed = [o for o in means if leader in o[0]]
    if not allowed:  # the captain cannot come on in any allowed formation
        leader, captain_gain = lineup.captain if lineup else leader, 0.0
        allowed = [o for o in means if leader in o[0]] or list(means)

    def rank(o: Key) -> tuple[float, float]:
        return round(scores[_key(*o, fixed)], 6), means[o]

    chosen, gain = max(allowed, key=rank), 0.0
    old = (on_field, sixth)
    if lineup and old in means:
        gain = (rank(chosen)[0] - rank(old)[0]) / 2
        idle = max(means[o] for o in allowed) - means[old]
        if leader in on_field and gain < MIN_GAIN and idle / 2 < MIN_GAIN:
            chosen, gain = old, 0.0
    code = {e.code: e for e in entries}
    five = sorted(chosen[0], key=lambda p: (POSITIONS.index(code[p].pos), -code[p].value))
    before, after = {*on_field, sixth}, {*chosen[0], chosen[1]}
    result = Change(Lineup(five, chosen[1], leader), captain_limit=limit)
    if lineup:
        result.off = sorted(before - after)
        result.on = sorted(after - before)
        result.gain = max(0.0, gain) + captain_gain
    result.watch = _watch(code, means, chosen, turn)
    return result


def watch(entries: list[Entry], turn: int, lineup: Lineup) -> list[Watch]:
    """Replacement limits for the players of ``turn`` in the lineup in force."""
    group = tuple(sorted(entries, key=lambda e: e.code))
    chosen = (frozenset(lineup.field), lineup.sixth)
    _, means = _scores(group, *chosen, turn, 2)
    return _watch({e.code: e for e in entries}, means, chosen, turn)


def _watch(
    code: dict[str, Entry], means: dict[Key, float], chosen: Key, turn: int
) -> list[Watch]:
    """For each player of the coming turn: below which score to replace them, and with whom."""
    fixed = _fixed(tuple(code.values()), turn)
    floor, sixth = _key(*chosen, fixed)
    later = [o for o in means if o[0] & fixed <= floor and _key(*o, fixed)[1] in ("", sixth)]
    result = []
    for p in (*chosen[0], chosen[1]):
        if code[p].points is not None or code[p].turn != turn:
            continue
        kept = [o for o in later if p in o[0] or p == o[1]]
        without = [o for o in later if p not in o[0] and p != o[1]]
        if not kept or not without:
            continue
        stay, leave = max(kept, key=means.__getitem__), max(without, key=means.__getitem__)
        # Only someone who plays later can come on, preferably at the same position.
        new = {*leave[0], leave[1]} - {*chosen[0], chosen[1]} - fixed
        limit = means[leave] - (means[stay] - code[p].mean)
        if new and limit > 0:
            into = max(new, key=lambda x: (code[x].pos == code[p].pos, code[x].mean))
            result.append(Watch(p, into, limit))
    return sorted(result, key=lambda w: -w.below)
