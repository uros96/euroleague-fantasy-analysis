"""Shared logic for the web and the command line: picks, reports, imports, messages."""

import csv
import io
import json
import os
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from . import calls, captain, lineup, risers, squad
from .backtest import HIT_MARGIN
from .coach import actual_points, rank_coaches
from .db import get_meta, set_meta
from .model import (
    BOOM,
    MODEL_VERSION,
    Data,
    Params,
    Projection,
    hidden_aces,
    load,
    pick,
    project_round,
    small_role,
    turns,
    without_statuses,
)
from .names import name_key

SLOT_POSITIONS = ("Guard", "Forward", "Center")
GAME_EXPIRES = 5  # hours after tip-off without a result: the game was postponed
POS_ALIASES = {
    "g": "Guard", "guard": "Guard",
    "f": "Forward", "forward": "Forward",
    "c": "Center", "center": "Center",
}


def now_utc() -> str:
    """Current time in the API's format."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_params(con: sqlite3.Connection) -> Params:
    """Saved model parameters, or the defaults."""
    known = {f.name for f in fields(Params)}  # older versions may have saved others
    saved = json.loads(get_meta(con, "params", "{}"))
    return Params(**{k: v for k, v in saved.items() if k in known})


def save_params(con: sqlite3.Connection, params: Params) -> None:
    """Save the model parameters."""
    set_meta(con, "params", json.dumps(asdict(params)))


def current(con: sqlite3.Connection) -> tuple[Data, int | None, list[Projection]]:
    """The data, the next round and all projections for it."""
    data = load(con)
    rnd = data.next_round()
    return data, rnd, project_round(data, rnd, params=get_params(con)) if rnd else []


def snapshot(con: sqlite3.Connection, rnd: int, projections: list[Projection]) -> None:
    """Save the picks for the report. Games that have started no longer change."""
    now = now_utc()
    ranks = {p.player: i + 1 for i, p in enumerate(pick(projections))}
    aces = {p.player: i + 1 for i, p in enumerate(hidden_aces(projections))}
    frozen = {
        r["player"]
        for r in con.execute("SELECT player, data FROM predictions WHERE round=?", (rnd,))
        if json.loads(r["data"])["utc"] <= now
    }
    with con:
        if any(p.utc > now for p in projections):
            con.execute("INSERT OR REPLACE INTO round_model VALUES (?,?,?)",
                        (rnd, MODEL_VERSION, json.dumps(asdict(get_params(con)))))
        for r in con.execute("SELECT player FROM predictions WHERE round=?", (rnd,)).fetchall():
            if r["player"] not in frozen:
                con.execute(
                    "DELETE FROM predictions WHERE round=? AND player=?", (rnd, r["player"])
                )
        for p in projections:
            if p.player not in frozen and p.utc > now:
                con.execute(
                    "INSERT INTO predictions (round, player, created, rank, data, hidden) "
                    "VALUES (?,?,?,?,?,?)",
                    (rnd, p.player, now, ranks.get(p.player), json.dumps(p.to_dict()),
                     aces.get(p.player)),
                )


def trade_round(data: Data) -> int | None:
    """Round that trades are now made for: the next one that has not started."""
    rnd = data.next_round()
    if rnd and data.round_games(rnd)[0].utc <= now_utc():
        rnd = rnd + 1 if data.round_games(rnd + 1) else None
    return rnd


def captain_plans(
    con: sqlite3.Connection, data: Data, rnd: int
) -> dict[str, list[captain.Step]]:
    """Captain plan for my team (if entered) and for the whole league."""
    projections = project_round(data, rnd, params=get_params(con))
    mine = set(squad.get_squad(con).players)
    return {
        "mine": captain.plan([p for p in projections if p.player in mine]),
        "league": captain.plan(projections),
    }


def snapshot_advice(con: sqlite3.Connection) -> None:
    """Save the coach choices and suggested trades; they are fixed once the round starts.

    The lineup is also saved here, before every turn.
    """
    data = load(con)
    snapshot_lineup(con, data)
    rnd = trade_round(data)
    if not rnd:
        return
    p = squad.plan(con, data, rnd, params=get_params(con))
    content = {
        "coaches": [asdict(c) for c in rank_coaches(data, rnd)[:5]],
        "my_coach": squad.get_squad(con).coach,
        "swaps": [asdict(s) for s in p.swaps],
        "captains": {k: [asdict(s) for s in v] for k, v in captain_plans(con, data, rnd).items()},
    }
    with con:
        con.execute("INSERT OR REPLACE INTO advice VALUES (?,?,?)",
                    (rnd, now_utc(), json.dumps(content)))
    calls.save(con, data, rnd, now_utc(), MODEL_VERSION, get_params(con))


def _grade_advice(con: sqlite3.Connection, data: Data, rnd: int) -> dict | None:
    """How the suggested coaches and trades turned out."""
    row = con.execute("SELECT data FROM advice WHERE round=?", (rnd,)).fetchone()
    points = actual_points(data, rnd)
    if not row or not points:
        return None
    advice = json.loads(row["data"])
    fantasy = {p: x.fantasy for p, ls in data.player_lines.items() for x in ls if x.round == rnd}
    swaps = []
    for s in advice["swaps"]:
        source = points if s["pos"] == "Coach" else fantasy
        name = data.teams if s["pos"] == "Coach" else data.names
        out, into = source.get(s["out"], 0.0), source.get(s["into"], 0.0)
        swaps.append({"out": name[s["out"]], "into": name[s["into"]], "out_points": out,
                      "in_points": into, "gain": into - out})
    captains = {}
    for scope, raw in advice.get("captains", {}).items():
        steps = [captain.Step(**s) for s in raw]
        if steps:
            final, scored = captain.follow(steps, fantasy)
            captains[scope] = {
                "steps": [{"name": data.names[s.player], "turn": s.turn, "expected": s.expected,
                           "keep_from": s.keep_from, "points": fantasy.get(s.player, 0.0)}
                          for s in steps],
                "final": data.names[final], "points": scored,
            }
    best = max(points, key=lambda t: points[t])
    return {
        "lineup": _grade_lineup(con, rnd, fantasy),
        "captains": captains,
        "coaches": [{"team": c["team"], "opp": c["opp"], "expected": c["expected"],
                     "points": points.get(c["team"])} for c in advice["coaches"]],
        "my_coach": advice["my_coach"], "my_points": points.get(advice["my_coach"]),
        "average": sum(points.values()) / len(points), "best": best,
        "best_points": points[best], "swaps": swaps,
    }


def _diagnose(p: Projection, minutes: float, fantasy: float) -> str:
    """Main cause of a miss: minutes or output per minute."""
    per_min = p.fantasy / p.minutes if p.minutes else 0.0
    by_minutes = (minutes - p.minutes) * per_min
    by_rate = (fantasy - p.fantasy) - by_minutes
    if abs(fantasy - p.fantasy) < 4:
        return "close to projection"
    if abs(by_minutes) >= abs(by_rate):
        return f"minutes: {p.minutes:.0f} → {minutes:.0f}"
    return "output per minute " + ("above" if by_rate > 0 else "below") + " expectation"


def report(con: sqlite3.Connection, data: Data, rnd: int) -> dict:
    """Round report: what hit, what missed and why.

    If picks were not saved before the round, they are rebuilt only from data available back then.
    """
    rows = con.execute("SELECT * FROM predictions WHERE round=?", (rnd,)).fetchall()
    if rows:
        projections = [Projection(**json.loads(r["data"])) for r in rows]
        picked = {r["player"] for r in rows if r["rank"]}
        # Picks saved before hidden aces were introduced do not have that flag.
        aces = {r["player"] for r in rows if r["hidden"]}
    else:
        projections = project_round(without_statuses(data), rnd, params=get_params(con))
        picked = {p.player for p in pick(projections)}
        aces = {p.player for p in hidden_aces(projections)}
    lines = {
        (p, x.team): x for p, ls in data.player_lines.items() for x in ls if x.round == rnd
    }
    done = {g.code for g in data.round_games(rnd) if g.played}
    loaded = {x.game for ls in data.team_lines.values() for x in ls}
    teams_done = {
        t for g in data.round_games(rnd) if g.code in done & loaded for t in (g.home, g.road)
    }
    items, misses, hidden, small = [], [], [], []
    for p in projections:
        if p.team not in teams_done:
            continue
        line = lines.get((p.player, p.team))
        minutes = line.minutes if line else 0.0
        fantasy = line.fantasy if line else 0.0
        item = {
            "p": p, "minutes": minutes, "fantasy": fantasy, "gain": fantasy - p.average,
            "hit": minutes > 0 and fantasy >= p.average + HIT_MARGIN,
            "why": _diagnose(p, minutes, fantasy) if minutes else "did not play",
            "pir": line.pir if line else 0.0,
        }
        item["boom"] = fantasy >= BOOM
        item["verdict"] = (
            "good" if item["hit"] else "solid" if minutes and item["gain"] >= 0 else "bad"
        )
        if p.player in aces:
            hidden.append(item)
        elif small_role(p):
            small.append(item)
        if p.player in picked:
            items.append(item)
        elif minutes and p.minutes >= 10:
            misses.append(item)
    pool = items + misses
    played = [i for i in pool if i["minutes"] and i["p"].minutes >= 10]
    accuracy = {"n": len(played)}
    for key, value in (("model", lambda p: p.pir), ("l5", lambda p: p.l5),
                       ("l10", lambda p: p.l10 or 0.0)):
        errors = [abs(value(i["p"]) - i["pir"]) for i in played]
        accuracy[key] = sum(errors) / len(errors) if errors else 0.0
    model = con.execute("SELECT * FROM round_model WHERE round=?", (rnd,)).fetchone()
    signals = {}
    for name in ("matchup", "role", "minutes", "pace", "cheap", "rebounder", "cold3"):
        group = [i for i in pool if name in i["p"].signals and i["minutes"]]
        if group:
            signals[name] = (sum(i["hit"] for i in group), len(group),
                             sum(i["gain"] for i in group) / len(group))
    items.sort(key=lambda i: -i["gain"])
    return {
        "round": rnd,
        "version": model["version"] if model and rows else "",
        "params": json.loads(model["params"]) if model and rows else {},
        "accuracy": accuracy,
        "advice": _grade_advice(con, data, rnd),
        "saved": bool(rows),
        "complete": rnd in data.finished_rounds(),
        "items": items,
        "missed": sorted((i for i in misses if i["hit"]), key=lambda i: -i["gain"])[:10],
        "hits": sum(i["hit"] for i in items),
        "rest_rate": sum(i["hit"] for i in misses) / len(misses) if misses else 0.0,
        "mae": sum(abs(i["fantasy"] - i["p"].fantasy) for i in items) / len(items)
        if items else 0.0,
        "signals": signals,
        "hidden": sorted(hidden, key=lambda i: -i["fantasy"]),
        "hidden_hits": sum(i["boom"] for i in hidden),
        "small_rate": sum(i["boom"] for i in small) / len(small) if small else 0.0,
        "small_missed": sorted((i for i in small if i["boom"]), key=lambda i: -i["fantasy"]),
    }


def save_reports(con: sqlite3.Connection) -> list[int]:
    """Permanently save reports for rounds that have picks. Returns the rounds written.

    The last round is refreshed because of later stat corrections; older ones stay unchanged.
    """
    data = load(con)
    done = data.finished_rounds()
    last = max(done, default=0)
    stored = {r["round"]: r["complete"] for r in con.execute("SELECT round, complete FROM reports")}
    written = []
    for r in con.execute("SELECT DISTINCT round FROM predictions ORDER BY round").fetchall():
        rnd = r["round"]
        # A round with a postponed game is stored as incomplete and completed once it is played.
        if rnd > last or (rnd != last and rnd in stored and stored[rnd] == (rnd in done)):
            continue
        result = report(con, data, rnd)
        with con:
            con.execute("INSERT OR REPLACE INTO reports VALUES (?,?,?,?)",
                        (rnd, now_utc(), int(result["complete"]),
                         json.dumps(result, default=lambda p: p.to_dict())))
        written.append(rnd)
    return written


def saved_reports(con: sqlite3.Connection) -> list[dict]:
    """All saved reports, by round."""
    result = []
    for row in con.execute("SELECT data FROM reports ORDER BY round"):
        r = json.loads(row["data"])
        for part in ("items", "missed", "hidden", "small_missed"):
            for i in r[part]:
                i["p"] = Projection(**i["p"])
        result.append(r)
    return result


def by_version(reports: list[dict]) -> list[dict]:
    """Overall performance per algorithm version."""
    result = []
    for version in sorted({r["version"] for r in reports}):
        group = [r for r in reports if r["version"] == version]
        items = [i for r in group for i in r["items"]]
        n = sum(r["accuracy"]["n"] for r in group)
        result.append({
            "version": version or "?",
            "rounds": [r["round"] for r in group],
            "picks": len(items),
            **{v: sum(i["verdict"] == v for i in items) for v in ("good", "solid", "bad")},
            "gain": sum(i["gain"] for i in items) / len(items) if items else 0.0,
            "hidden": sum(len(r["hidden"]) for r in group),
            "hidden_hits": sum(r["hidden_hits"] for r in group),
            **{k: sum(r["accuracy"][k] * r["accuracy"]["n"] for r in group) / n if n else 0.0
               for k in ("model", "l5", "l10")},
        })
    return result


def review(con: sqlite3.Connection) -> str:
    """Overview of the saved rounds, for discussing changes to the algorithm."""
    reports = saved_reports(con)
    if not reports:
        return "No saved reports yet (the first is written once a round with picks finishes)."
    notes = {r["round"]: r["text"] for r in con.execute("SELECT * FROM notes")}
    out = ["# Totals per algorithm version"]
    for v in by_version(reports):
        out.append(
            f"- v{v['version']}, rounds {v['rounds']}: {v['picks']} picks, good {v['good']}, "
            f"solid {v['solid']}, bad {v['bad']}, {v['gain']:+.1f} on average versus own "
            f"average; MAE model {v['model']:.2f}, L5 {v['l5']:.2f}, L10 {v['l10']:.2f}; "
            f"aces 15+ {v['hidden_hits']}/{v['hidden']}"
        )
    lines = calls.text(calls.summary(*calls.graded(con, load(con))))
    out += ["\n# Every type of prediction, expected versus actual", *lines]
    for r in reversed(reports):
        state = "" if r["complete"] else " (incomplete)"
        out.append(f"\n# Round {r['round']}{state}, v{r['version'] or '?'}")
        out.append(f"Picks broke out {r['hits']}/{len(r['items'])}, others {r['rest_rate']:.0%}")
        for i in r["items"]:
            p = i["p"]
            out.append(
                f"- [{i['verdict']}] {p.name} {p.team}-{p.opp} T{p.turn}: {i['fantasy']:.1f}, "
                f"projection {p.fantasy:.1f}, average {p.average:.1f}, min {p.minutes:.0f}→"
                f"{i['minutes']:.0f}, signals {'+'.join(p.signals)}; {i['why']}"
            )
        for title, key in (("Hidden aces", "hidden"), ("Broke out but not on the aces list",
                           "small_missed"), ("Missed breakouts", "missed")):
            names = [f"{i['p'].name} {i['fantasy']:.1f} ({i['minutes']:.0f} min)" for i in r[key]]
            out.append(f"{title}: {', '.join(names) or 'none'}")
        if r.get("advice"):
            a = r["advice"]
            out.append("Coaches (expected → actual): " + ", ".join(
                f"{c['team']} {c['expected']:+.0f}→{c['points']}" for c in a["coaches"])
                + f"; average of all {a['average']:+.1f}, best {a['best']} {a['best_points']:+.0f}"
                + (f", mine {a['my_coach']} {a['my_points']}" if a["my_coach"] else ""))
            for scope, c in a.get("captains", {}).items():
                chain = ", ".join(f"T{s['turn']} {s['name']} {s['expected']:.0f}→{s['points']:.1f}"
                                  for s in c["steps"])
                out.append(f"Captain ({'my team' if scope == 'mine' else 'whole league'}): {chain};"
                           f" in the end {c['final']} {c['points']:.1f}")
            if a.get("lineup"):
                x = a["lineup"]
                out.append(f"Lineup{' (assumed)' if x['assumed'] else ''}: opening "
                           f"{x['opening']:.1f} → after changes {x['final']:.1f} "
                           f"({x['gain']:+.1f})")
            out += [f"Trade {s['out']} ({s['out_points']:.1f}) → {s['into']} "
                    f"({s['in_points']:.1f}): {s['gain']:+.1f}" for s in a["swaps"]]
        out.append("Signals (broke out/total, average): " + ", ".join(
            f"{k} {s[0]}/{s[1]} {s[2]:+.1f}" for k, s in r["signals"].items()))
        if r["round"] in notes:
            out.append(f"Note: {notes[r['round']]}")
    return "\n".join(out)


def set_fantasy(
    con: sqlite3.Connection, data: Data, player: str, pos: str | None, price: float | None
) -> None:
    """Save the fantasy position and the price valid after the last finished round."""
    if price is not None and not 0 < price < 100:
        raise ValueError(f"invalid price: {price}")
    last = max(data.finished_rounds(), default=0)
    with con:
        _store_price(con, last, player, pos, price, "manual")


def _store_price(
    con: sqlite3.Connection, rnd: int, player: str, pos: str | None, price: float | None,
    source: str,
) -> None:
    """Current price plus a history row (one price per player and round)."""
    con.execute("INSERT OR REPLACE INTO fantasy VALUES (?,?,?,?)", (player, pos, price, rnd))
    _store_history(con, rnd, "player", player, pos, price, source)


def _store_history(
    con: sqlite3.Connection, rnd: int, kind: str, code: str, pos: str | None,
    price: float | None, source: str,
) -> None:
    if price is None:
        con.execute("DELETE FROM price_history WHERE round=? AND kind=? AND code=?",
                    (rnd, kind, code))
    else:
        con.execute("INSERT OR REPLACE INTO price_history VALUES (?,?,?,?,?,?,?)",
                    (rnd, kind, code, pos, price, source, now_utc()))


def set_coach_price(
    con: sqlite3.Connection, rnd: int, team: str, price: float | None, source: str = "manual"
) -> None:
    """Coach price, with history. Called inside a transaction."""
    con.execute("INSERT INTO coaches (team, price) VALUES (?,?) "
                "ON CONFLICT(team) DO UPDATE SET price=excluded.price", (team, price))
    _store_history(con, rnd, "coach", team, None, price, source)


def parse_price(raw: str) -> float | None:
    """Price from a form; empty means unknown.

    Raises
    ------
    ValueError
        When the text is not a number between 0 and 100.
    """
    if not raw.strip():
        return None
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        value = 0.0
    if not 0 < value < 100:
        raise ValueError(f"invalid price “{raw.strip()}”")
    return round(value, 1)


def confirm_club(
    con: sqlite3.Connection, data: Data, team: str, coach_price: str,
    rows: list[tuple[str, str, str]],
) -> None:
    """Confirm all prices of one club (player, position, price); all or nothing."""
    rnd = max(data.finished_rounds(), default=0)
    parsed = []
    for code, pos, raw in rows:
        if code not in data.names or pos not in SLOT_POSITIONS:
            raise ValueError("unknown player or position")
        try:
            parsed.append((code, pos, parse_price(raw)))
        except ValueError as exc:
            raise ValueError(f"{data.names[code]}: {exc}") from None
    coach_value = parse_price(coach_price)
    with con:
        for code, pos, price in parsed:
            _store_price(con, rnd, code, pos, price, "manual")
        set_coach_price(con, rnd, team, coach_value)
        con.execute("INSERT OR REPLACE INTO price_history VALUES (?,?,?,?,?,?,?)",
                    (rnd, "club", team, None, None, "manual", now_utc()))


def confirmed_clubs(con: sqlite3.Connection, rnd: int) -> set[str]:
    """Clubs whose prices have been confirmed after the given round."""
    return {r["code"] for r in con.execute(
        "SELECT code FROM price_history WHERE kind='club' AND round=?", (rnd,))}


def backup(con: sqlite3.Connection, folder: Path, keep: int = 14) -> None:
    """Daily copy of the database; the last ``keep`` are kept."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"elf-{now_utc()[:10]}.db"
    if not target.exists():
        copy = sqlite3.connect(target)
        con.backup(copy)
        copy.close()
        for old in sorted(folder.glob("elf-????-??-??.db"))[:-keep]:
            old.unlink()


def import_dataset(con: sqlite3.Connection, folder: Path) -> dict:
    """Import positions and prices from a local copy of straledev/euroleague-fantasy-data.

    A price is tied to the last round finished before the snapshot; later rounds are estimated.

    Parameters
    ----------
    folder : Path
        Folder of one season, with ``player_map.csv`` and ``fantasy/players_latest.csv``.
    """
    def read(path: Path) -> list[dict[str, str]]:
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    links = read(folder / "player_map.csv")
    latest = read(folder / "fantasy" / "players_latest.csv")
    data = load(con)
    taken = latest[0]["scraped_at_utc"].replace(" ", "T")
    ends: dict[int, str] = {}
    for g in data.games:
        ends[g.round] = max(ends.get(g.round, ""), g.utc)
    since = max((r for r in data.finished_rounds() if ends[r] < taken), default=0)

    fantasy = {x["dunkest_id"]: x for x in latest}
    clubs: dict[str, Counter[str]] = defaultdict(Counter)
    rows, unpriced = {}, []
    for x in links:
        code, item = x["player_id"].removeprefix("P"), fantasy.get(x["dunkest_id"])
        if x["match_method"] == "team_and_name":
            clubs[x["fantasy_team"]][x["team"]] += 1
        if code not in data.names or x["position"] not in SLOT_POSITIONS:
            continue
        price = float(item["credits"]) if item and item["credits"] else None
        rows[code] = (code, x["position"], price, since)
        if price is None:
            unpriced.append(data.names[code])
    changed = [data.names[c] for c, r in rows.items() if data.pos[c] != r[1]]
    coaches = [
        (clubs[x["team"]].most_common(1)[0][0], x["player"], float(x["credits"]))
        for x in latest
        if x["position"] == "Head Coach" and x["credits"] and clubs[x["team"]]
    ]
    with con:
        for code, pos, price, _ in rows.values():
            _store_price(con, since, code, pos, price, "dataset")
        for team, name, price in coaches:
            old = con.execute("SELECT name FROM coaches WHERE team=?", (team,)).fetchone()
            same = old and old["name"] and name_key(name)[-1:] and (
                set(name_key(name.split(". ", 1)[-1])) <= set(name_key(old["name"]))
            )
            con.execute(
                "INSERT INTO coaches VALUES (?,?,?) ON CONFLICT(team) DO UPDATE SET "
                "name=excluded.name, price=excluded.price",
                (team, old["name"] if same else name, price),
            )
            _store_history(con, since, "coach", team, None, price, "dataset")
    played = {p for p, ls in data.player_lines.items() if any(x.minutes > 0 for x in ls)}
    return {"players": len(rows), "coaches": len(coaches), "round": since, "taken": taken,
            "changed": changed, "unpriced": unpriced,
            "missing": sorted(data.names[p] for p in played - set(rows))}


def import_csv(con: sqlite3.Connection, text: str) -> tuple[int, list[str]]:
    """Import ``player,team,position,price``. Returns the number imported and a list of problems."""
    data = load(con)
    team_of = {p: ls[-1].team for p, ls in data.player_lines.items()}
    index: dict[tuple[str, ...], list[str]] = {}
    for code, name in data.names.items():
        index.setdefault(name_key(name), []).append(code)
    delimiter = ";" if ";" in text.split("\n", 1)[0] else ","
    count, problems = 0, []
    for n, row in enumerate(csv.DictReader(io.StringIO(text.lstrip("\ufeff")),
                                           delimiter=delimiter), 2):
        name, team = (row.get("player") or "").strip(), (row.get("team") or "").strip().upper()
        found = index.get(name_key(name), [])
        if team:
            found = [c for c in found if team_of.get(c) == team]
        pos = POS_ALIASES.get((row.get("position") or "").strip().lower())
        try:
            if len(found) != 1:
                raise ValueError("player not found" if not found else "name is ambiguous")
            if not pos:
                raise ValueError("unknown position")
            raw = (row.get("price") or "").strip().replace(",", ".")
            set_fantasy(con, data, found[0], pos, float(raw) if raw else None)
            count += 1
        except ValueError as exc:
            problems.append(f"row {n} ({name or 'no name'}): {exc}")
    return count, problems


def picks_message(rnd: int, picks: list[Projection], aces: list[Projection]) -> str:
    """Message text with the picks."""
    out = [f"EuroLeague Fantasy, round {rnd}"]
    for turn in sorted({p.turn for p in picks}):
        out.append(f"\nT{turn}")
        for p in [x for x in picks if x.turn == turn]:
            price = f", {p.price:.1f} cr" if p.price is not None else ""
            out.append(
                f"• {p.name} ({p.team}, {p.pos.lower()}{price}) vs {p.opp}: "
                f"~{p.expected:.0f} ({max(p.floor, 0):.0f}–{p.ceiling:.0f}). {p.reasons[0]}"
            )
    if aces:
        out.append("\nHidden aces")
    for p in aces:
        why = "; ".join(p.openings) or "no new opening"
        out.append(
            f"• T{p.turn} {p.name} ({p.team}, {p.pos.lower()}) vs {p.opp}: "
            f"{p.season_minutes:.0f} min on average, about {p.potential:.0f} with 21+ min. {why}"
        )
    return "\n".join(out)


@dataclass
class LineupState:
    """Where the round stands and what to do with the lineup."""

    round: int
    turn: int | None  # the next turn, which can still be changed
    live: int | None  # turn being played right now
    last: int  # last turn of the round
    entries: dict[str, lineup.Entry]
    current: lineup.Lineup | None  # lineup in force
    source: str  # user, auto (assumed to follow the advice) or guess
    change: lineup.Change | None = None
    watch: list[lineup.Watch] = field(default_factory=list)


def _lineup_rows(con: sqlite3.Connection, rnd: int) -> list[tuple[int, str, dict]]:
    return [(r["turn"], r["source"], json.loads(r["data"])) for r in con.execute(
        "SELECT * FROM lineups WHERE round=? ORDER BY turn", (rnd,))]


def _to_lineup(raw: dict) -> lineup.Lineup:
    return lineup.Lineup(raw["field"], raw["sixth"], raw["captain"])


def lineup_state(con: sqlite3.Connection, data: Data) -> LineupState | None:
    """Lineup advice for the current round, or ``None`` without a full squad."""
    rnd = data.next_round()
    if not rnd:
        return None
    games, now = data.round_games(rnd), now_utc()
    turn_of = turns(games)
    # A game without a result long after tip-off is treated as postponed.
    expired = (datetime.fromisoformat(now.replace("Z", "+00:00"))
               - timedelta(hours=GAME_EXPIRES)).strftime("%Y-%m-%dT%H:%M:%SZ")
    loaded = {x.game for ls in data.team_lines.values() for x in ls}
    postponed = {g.code for g in games if g.code not in loaded and g.utc < expired}
    started = {turn_of[g.local_date] for g in games if g.utc <= now}
    waiting = {turn_of[g.local_date] for g in games if g.code not in loaded | postponed}
    live = max(started & waiting, default=None)
    turn = min((t for t in turn_of.values() if t not in started), default=None)
    rows = _lineup_rows(con, rnd)
    players = squad.get_squad(con).players
    if not started:  # the squad may have changed since the lineup was saved
        rows = [r for r in rows if set(r[2]["players"]) == set(players)]
    elif rows:
        players = rows[-1][2]["players"]
    if Counter(data.pos.get(p) for p in players) != Counter(squad.SLOTS):
        return None
    game_of = {t: g for g in games for t in (g.home, g.road)}
    projections = {p.player: p for p in project_round(data, rnd, params=get_params(con))}
    last = max(turn_of.values())
    entries, blank = {}, {}
    for p in players:
        g = game_of.get(data.moved.get(p, data.player_lines[p][-1].team))
        t, proj = turn_of[g.local_date] if g else last, projections.get(p)
        base = lineup.entry(p, data.pos[p], t, proj)
        points = None
        if g and g.code in loaded:
            points = sum(x.fantasy for x in data.player_lines[p] if x.game == g.code)
        elif g and g.code in postponed:
            points = base.mean
        blank[p] = base
        entries[p] = replace(base, points=points)
    # An assumed lineup for the coming turn already contains the advice, so compare with the
    # one before it.
    usable = [r for r in rows if turn is None or r[0] < turn or r[1] == "user"]
    current, source = None, ""
    if usable:
        current, source = _to_lineup(usable[-1][2]), usable[-1][1]
    elif started:
        current, source = lineup.recommend(list(blank.values()), 1).lineup, "guess"
    state = LineupState(rnd, turn, live, last, entries, current, source)
    if live and current:
        shown = [blank[p] if e.turn == live else e for p, e in entries.items()]
        state.watch = lineup.watch(shown, live, current) if turn else []
    elif turn:
        state.change = lineup.recommend(list(entries.values()), turn, current)
        state.watch = state.change.watch
    return state


def snapshot_lineup(con: sqlite3.Connection, data: Data) -> None:
    """Save the advised lineup for the coming turn, unless the user entered their own."""
    state = lineup_state(con, data)
    if not state or not state.change or not state.turn or state.source in ("user", "guess"):
        return
    _store_lineup(con, state, state.turn, "auto", state.change.lineup)


def _store_lineup(
    con: sqlite3.Connection, state: LineupState, turn: int, source: str, chosen: lineup.Lineup
) -> None:
    content = json.dumps(asdict(chosen) | {"players": list(state.entries)})
    with con:
        con.execute("DELETE FROM lineups WHERE round=? AND turn>=?", (state.round, turn))
        con.execute("INSERT INTO lineups VALUES (?,?,?,?,?)",
                    (state.round, turn, source, now_utc(), content))


def save_lineup(con: sqlite3.Connection, data: Data, chosen: lineup.Lineup) -> None:
    """Save the lineup the user really has in the game.

    Raises
    ------
    ValueError
        When there is no squad or the lineup breaks the rules.
    """
    state = lineup_state(con, data)
    if not state:
        raise ValueError("enter a full squad first")
    wrong = lineup.problem({p: e.pos for p, e in state.entries.items()}, chosen)
    if wrong:
        raise ValueError(wrong)
    _store_lineup(con, state, state.live or state.turn or state.last, "user", chosen)


def _grade_lineup(con: sqlite3.Connection, rnd: int, fantasy: dict[str, float]) -> dict | None:
    """Points of the opening lineup and of the one after the changes between turns."""
    rows = _lineup_rows(con, rnd)
    if not rows:
        return None
    first, last = rows[0][2], rows[-1][2]
    opening = lineup.score(_to_lineup(first), first["players"], fantasy)
    final = lineup.score(_to_lineup(last), last["players"], fantasy)
    return {"opening": opening, "final": final, "gain": final - opening,
            "assumed": all(source == "auto" for _, source, _ in rows)}


def lineup_message(con: sqlite3.Connection, data: Data) -> str:
    """Lineup advice for the coming turn, for the message and the terminal."""
    s = lineup_state(con, data)
    if not s or not s.change:
        return ""

    def label(p: str) -> str:
        e = s.entries[p]
        return data.names[p] + (f" (T{e.turn}, ~{e.mean:.0f})" if e.points is None
                                else f" (scored {e.points:.1f})")

    c, out = s.change, [f"Lineup before T{s.turn}, round {s.round}"]
    if s.current:
        out += [f"• On: {label(p)}" for p in c.on] + [f"• To the bench: {label(p)}" for p in c.off]
        if c.lineup.captain == s.current.captain:
            out.append(f"• Keep the captain: {label(c.lineup.captain)}")
        else:
            out.append(f"• New captain: {label(c.lineup.captain)} instead of "
                       f"{label(s.current.captain)}")
        if not c.on and not c.off:
            out.append("• No substitutions needed")
    else:
        out.append("• Starting five: " + "; ".join(label(p) for p in c.lineup.field))
        out.append(f"• Sixth man: {label(c.lineup.sixth)}")
        out.append(f"• Captain: {label(c.lineup.captain)}")
    if s.turn != s.last:
        out += [f"• After T{s.turn}: {data.names[w.player]} below {w.below:.0f} → "
                f"{data.names[w.into]}" for w in s.watch]
    return "\n".join(out)


def captain_text(data: Data, steps: list[captain.Step]) -> str:
    """The captain plan in one sentence."""
    parts = []
    for i, s in enumerate(steps):
        text = f"T{s.turn} {data.names[s.player]} (~{s.expected:.0f})"
        if i < len(steps) - 1:
            text += f", keep on {s.keep_from:.0f}+, otherwise"
        parts.append(text)
    return " ".join(parts)


def advice_message(con: sqlite3.Connection, data: Data, rnd: int) -> str:
    """Coaches and trades, for the message and the terminal."""
    out = ["\nCoaches"]
    for c in rank_coaches(data, rnd)[:3]:
        out.append(f"• {data.teams[c.team]} {'vs' if c.home else 'at'} {data.teams[c.opp]}: "
                   f"expected {c.expected:+.0f}, win {c.win:.0%}")
    plans = captain_plans(con, data, rnd)
    steps = plans["mine"] or plans["league"]
    if steps:
        scope = "my team" if plans["mine"] else "whole league"
        out.append(f"\nCaptain ({scope}): {captain_text(data, steps)}")
    p = squad.plan(con, data, rnd, params=get_params(con))
    if p.advice:
        out.append("\nMy team")
        for s in p.swaps:
            name = data.teams if s.pos == "Coach" else data.names
            out.append(f"• {name[s.out]} → {name[s.into]} ({s.gain:+.1f} per round)")
        bad = [data.names[a.player] for a in p.advice if a.verdict == "replace"]
        if bad:
            out.append("Not playing: " + "; ".join(bad))
        out += p.problems
        if not p.swaps and not bad and not p.problems:
            out.append("No trades")
    return "\n".join(out)


def report_message(r: dict) -> str:
    """Message text with the round report."""
    out = [
        f"Report, round {r['round']}: {r['hits']} of {len(r['items'])} picks broke out "
        f"(other players: {r['rest_rate']:.0%})"
    ]
    for i in r["items"][:5]:
        out.append(f"• {i['p'].name}: {i['fantasy']:.1f} (projection {i['p'].fantasy:.0f})")
    if r["hidden"]:
        out.append(
            f"Hidden aces: {r['hidden_hits']} of {len(r['hidden'])} scored {BOOM:.0f}+ "
            f"(other small roles: {r['small_rate']:.0%})"
        )
    return "\n".join(out)


def breakout_message(data: Data, found: list[risers.Breakout]) -> str:
    """Message text about cheap players who have just had a big game."""
    out = ["Big game from a cheap player, look before the next trade window"]
    for x in found:
        kind = "first big game" if x.first else "had one before"
        shooter = ", shoots a lot" if x.shots >= risers.SHOOTER else ""
        out.append(f"• {data.names[x.player]} ({x.team}, {x.price:.1f} cr): {x.points:.0f} points "
                   f"in {x.minutes:.0f} min, average before {x.average:.1f}; {kind}{shooter}")
        if x.recent > 1:
            out.append(f"  {x.recent} good games in the last 3")
        for g in x.ahead[:1]:
            out.append(f"  Next: {'vs' if g.home else 'at'} {g.opp}, {g.verdict} matchup "
                       f"(win chance {g.win:.0%}, allows {x.pos.lower()}s {g.allowed - 1:+.0%})")
    return "\n".join(out)


def telegram(text: str) -> bool:
    """Send a message if ELF_TELEGRAM_TOKEN and ELF_TELEGRAM_CHAT are set."""
    token, chat = os.environ.get("ELF_TELEGRAM_TOKEN"), os.environ.get("ELF_TELEGRAM_CHAT")
    if not token or not chat:
        return False
    try:
        r = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text[:4000]}, timeout=30,
        )
    except httpx.HTTPError as exc:  # no "from exc": the URL in the exception holds the token
        raise RuntimeError(f"Telegram is unavailable ({type(exc).__name__})") from None
    if r.status_code != 200:
        raise RuntimeError(f"Telegram returned {r.status_code}")
    return True


def notify(con: sqlite3.Connection) -> list[str]:
    """Send changed picks, lineup advice between turns and the report of a finished round."""
    data, rnd, projections = current(con)
    sent = []
    started = bool(rnd) and data.round_games(rnd)[0].utc <= now_utc()
    if rnd and not started:
        picks = pick(projections)
        aces = hidden_aces(projections)
        mark = json.dumps([rnd, sorted((p.player, p.signals) for p in picks),
                           sorted((p.player, p.openings) for p in aces),
                           advice_message(con, data, rnd)])
        if picks and mark != get_meta(con, "sent_picks"):
            text = [picks_message(rnd, picks, aces), advice_message(con, data, rnd), "",
                    lineup_message(con, data)]
            if telegram("\n".join(text)):
                set_meta(con, "sent_picks", mark)
                sent.append("picks")
    state = lineup_state(con, data) if started else None
    if state and state.change:
        chosen = state.change.lineup
        mark = json.dumps([rnd, state.turn, sorted(chosen.field), chosen.sixth, chosen.captain])
        if mark != get_meta(con, "sent_lineup") and telegram(lineup_message(con, data)):
            set_meta(con, "sent_lineup", mark)
            sent.append("lineup")
    known = set(json.loads(get_meta(con, "sent_breakouts", "[]")))
    fresh = [x for x in risers.breakouts(data, trade_round(data))
             if f"{x.round}:{x.player}" not in known]
    if fresh and telegram(breakout_message(data, fresh)):
        known |= {f"{x.round}:{x.player}" for x in fresh}
        set_meta(con, "sent_breakouts", json.dumps(sorted(known)))
        sent.append("breakouts")
    last = max(data.finished_rounds(), default=0)
    has_saved = con.execute("SELECT 1 FROM predictions WHERE round=?", (last,)).fetchone()
    if has_saved and get_meta(con, "sent_report") != str(last):
        if telegram(report_message(report(con, data, last))):
            set_meta(con, "sent_report", str(last))
            sent.append("report")
    return sent
