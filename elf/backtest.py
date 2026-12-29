"""Round-by-round backtest and parameter tuning, using only data available before each round."""

import itertools
import math
import random
from dataclasses import dataclass, replace

from .model import (
    BOOM,
    Data,
    Params,
    Projection,
    hidden_aces,
    pick,
    project_round,
    small_role,
    without_statuses,
)

FIRST_ROUND = 6
HIT_MARGIN = 3.0  # "broke out" = at least this many fantasy points above the average so far


@dataclass
class Sample:
    """One projection paired with its outcome."""

    round: int
    proj: Projection
    pir: float
    fantasy: float
    minutes: float
    picked: bool
    season: float  # average PIR so far, the simplest forecast

    @property
    def hit(self) -> bool:
        """Whether the player broke out above their own average."""
        return self.fantasy >= self.proj.average + HIT_MARGIN


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def collect(data: Data, rounds: list[int], params: Params | None = None) -> list[Sample]:
    """Project the given rounds and pair them with actual performances.

    Only players who really played and were projected for at least 10 minutes are included.
    """
    clean = without_statuses(data)
    actual = {(x.round, p, x.team): x for p, ls in data.player_lines.items() for x in ls}
    samples = []
    for rnd in rounds:
        projections = project_round(clean, rnd, params=params)
        start = data.round_games(rnd)[0].utc
        picked = {p.player for p in pick(projections)}
        for p in projections:
            line = actual.get((rnd, p.player, p.team))
            if line and line.minutes > 0 and p.minutes >= 10:
                before = [x.pir for x in data.player_lines[p.player]
                          if x.utc < start and x.minutes > 0]
                samples.append(Sample(rnd, p, line.pir, line.fantasy, line.minutes,
                                      p.player in picked, _mean(before)))
    return samples


def absent_picks(data: Data, rounds: list[int], params: Params | None = None) -> int:
    """How many picks did not play at all; for the user those are misses too."""
    clean = without_statuses(data)
    played = {(x.round, p) for p, ls in data.player_lines.items() for x in ls if x.minutes > 0}
    return sum((rnd, p.player) not in played
               for rnd in rounds for p in pick(project_round(clean, rnd, params=params)))


def _rmse(errors: list[float]) -> float:
    return math.sqrt(_mean([e * e for e in errors]))


def summarize(samples: list[Sample]) -> dict:
    """Compare the model with the average PIR of the last 5 games."""
    rounds = sorted({s.round for s in samples})
    per_round = []
    for rnd in rounds:
        group = [s for s in samples if s.round == rnd]
        per_round.append(
            {
                "round": rnd,
                "n": len(group),
                "model": _mean([abs(s.proj.pir - s.pir) for s in group]),
                "l5": _mean([abs(s.proj.l5 - s.pir) for s in group]),
                "picks": sum(s.picked for s in group),
                "hits": sum(s.hit for s in group if s.picked),
            }
        )
    diffs = [r["l5"] - r["model"] for r in per_round]
    rng = random.Random(1)
    boot = sorted(_mean(rng.choices(diffs, k=len(diffs))) for _ in range(2000)) if diffs else [0.0]
    picked, rest = [s for s in samples if s.picked], [s for s in samples if not s.picked]
    signals = {}
    for name in ("matchup", "role", "minutes", "pace", "cheap", "rebounder", "cold3"):
        group = [s for s in samples if name in s.proj.signals]
        if group:
            signals[name] = {
                "n": len(group),
                "hit": _mean([float(s.hit) for s in group]),
                "gain": _mean([s.fantasy - s.proj.average for s in group]),
            }
    return {
        "n": len(samples),
        "mae_model": _mean([abs(s.proj.pir - s.pir) for s in samples]),
        "mae_l5": _mean([abs(s.proj.l5 - s.pir) for s in samples]),
        "mae_l10": _mean([abs((s.proj.l10 or 0.0) - s.pir) for s in samples]),
        "mae_season": _mean([abs(s.season - s.pir) for s in samples]),
        "rmse_season": _rmse([s.season - s.pir for s in samples]),
        "rmse_model": _rmse([s.proj.pir - s.pir for s in samples]),
        "rmse_l5": _rmse([s.proj.l5 - s.pir for s in samples]),
        "rmse_l10": _rmse([(s.proj.l10 or 0.0) - s.pir for s in samples]),
        "bias": _mean([s.proj.fantasy - s.fantasy for s in samples]),
        "gain_low": boot[int(len(boot) * 0.025)],
        "gain_high": boot[int(len(boot) * 0.975)],
        "coverage": _mean([float(s.proj.floor <= s.fantasy <= s.proj.ceiling) for s in samples]),
        "picked": len(picked),
        "hit_picked": _mean([float(s.hit) for s in picked]),
        "hit_rest": _mean([float(s.hit) for s in rest]),
        "gain_picked": _mean([s.fantasy - s.proj.average for s in picked]),
        "gain_rest": _mean([s.fantasy - s.proj.average for s in rest]),
        "signals": signals,
        "rounds": per_round,
    }


def run(data: Data, params: Params | None = None) -> dict:
    """Backtest of all finished rounds from ``FIRST_ROUND``."""
    rounds = [r for r in data.finished_rounds() if r >= FIRST_ROUND]
    result = summarize(collect(data, rounds, params))
    absent = absent_picks(data, rounds, params)
    total = result["picked"] + absent
    result["hit_all"] = result["hit_picked"] * result["picked"] / total if total else 0.0
    return result | {"absent": absent, "hidden": hidden(data, rounds, params)}


def hidden(data: Data, rounds: list[int], params: Params | None = None) -> dict:
    """How often hidden aces break out; a player who does not appear counts as a miss."""
    clean = without_statuses(data)
    actual = {(x.round, p, x.team): x.fantasy for p, ls in data.player_lines.items() for x in ls}
    groups: dict[str, list[float]] = {"aces": [], "opening": [], "rest": []}
    for rnd in rounds:
        projections = project_round(clean, rnd, params=params)
        aces = {p.player for p in hidden_aces(projections)}
        for p in filter(small_role, projections):
            boom = float(actual.get((rnd, p.player, p.team), 0.0) >= BOOM)
            groups["aces" if p.player in aces else "rest"].append(boom)
            if p.player in aces and p.openings:
                groups["opening"].append(boom)
    return {k: {"n": len(v), "rate": _mean(v)} for k, v in groups.items()}


def tune(data: Data, current: Params) -> dict:
    """Look for better parameters on older rounds and check them on newer ones.

    A proposal is accepted only if it is also better on rounds not used for choosing it.
    """
    rounds = [r for r in data.finished_rounds() if r >= FIRST_ROUND]
    split = max(1, round(len(rounds) * 0.6))
    train, valid = rounds[:split], rounds[split:]

    def rmse(params: Params, rs: list[int]) -> float:
        return _rmse([s.proj.pir - s.pir for s in collect(data, rs, params)])

    best, best_score = current, rmse(current, train)
    grid = {
        "minutes_half_life": [3.0, 5.0, 8.0, 12.0],
        "rate_half_life": [8.0, 12.0, 25.0],
        "rate_prior_minutes": [50.0, 100.0, 200.0],
        "defense_weight": [0.0, 0.5, 1.0],
        "pace_weight": [0.0, 0.5, 1.0],
    }
    # Pairs of related parameters instead of a full grid: faster, and the groups barely interact.
    for keys in (("minutes_half_life",), ("rate_half_life", "rate_prior_minutes"),
                 ("defense_weight", "pace_weight")):
        for values in itertools.product(*(grid[k] for k in keys)):
            candidate = replace(best, **dict(zip(keys, values, strict=True)))
            score = rmse(candidate, train)
            if score < best_score - 1e-9:
                best, best_score = candidate, score
    old, new = (rmse(current, valid), rmse(best, valid)) if valid else (0.0, 0.0)
    return {
        "best": best, "train_rounds": train, "valid_rounds": valid,
        "valid_current": old, "valid_best": new, "accept": best != current and new < old,
    }
