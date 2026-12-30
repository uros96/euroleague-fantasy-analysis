"""Fetching data from the EuroLeague API; only new games are downloaded."""

import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from . import injuries
from .db import set_meta

log = logging.getLogger(__name__)
BASE = "https://api-live.euroleague.net"
SEASON = "E2026"
COACH_ROUNDS = 4  # enough to notice a new coach
CORRECTION_DAYS = 3  # stats get corrected afterwards, so recent games are fetched again


@dataclass
class SyncResult:
    """Outcome of a sync."""

    fetched: int = 0
    errors: list[str] = field(default_factory=list)


def store_schedule(con: sqlite3.Connection, games: list[dict[str, Any]]) -> None:
    """Store the schedule and results."""
    with con:
        for g in games:
            for side in ("local", "road"):
                club = g[side]["club"]
                con.execute(
                    "INSERT OR REPLACE INTO teams VALUES (?,?)",
                    (club["code"], club.get("abbreviatedName") or club["name"]),
                )
            con.execute(
                "INSERT OR REPLACE INTO games VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    g["gameCode"],
                    g["round"],
                    g["utcDate"],
                    g["localDate"][:10],
                    g["local"]["club"]["code"],
                    g["road"]["club"]["code"],
                    g["local"]["score"],
                    g["road"]["score"],
                    int(g["played"]),
                ),
            )


def store_box(con: sqlite3.Connection, code: int, box: dict[str, Any]) -> None:
    """Store one game's box score; reject it if the points do not match the result.

    Raises
    ------
    ValueError
        When the sum of player points differs from the score.
    """
    g = con.execute("SELECT * FROM games WHERE code=?", (code,)).fetchone()
    sides = (("local", g["home"], g["road"], g["home_score"]),
             ("road", g["road"], g["home"], g["road_score"]))
    for side, team, _, score in sides:
        pts = sum(p["stats"]["points"] or 0 for p in box[side]["players"])
        if pts != score or not box[side]["total"]["timePlayed"]:
            raise ValueError(f"game {code}, {team}: players {pts:g}, score {score}")
    with con:
        con.execute("DELETE FROM player_lines WHERE game=?", (code,))
        con.execute("DELETE FROM details WHERE game=?", (code,))
        for side, team, opp, _ in sides:
            t = box[side]["total"]
            con.execute(
                "INSERT OR REPLACE INTO team_lines VALUES (?,?,?,?,?,?,?,?,?,?)",
                (code, team, opp, t["timePlayed"], t["valuation"], t["points"],
                 t["fieldGoalsAttemptedTotal"], t["offensiveRebounds"], t["turnovers"],
                 t["freeThrowsAttempted"]),
            )
            coach = (box[side].get("coach") or {}).get("name") or ""
            con.execute("INSERT OR REPLACE INTO game_coaches VALUES (?,?,?)", (code, team, coach))
            newer = con.execute(
                "SELECT 1 FROM game_coaches c JOIN games g ON g.code=c.game "
                "WHERE c.team=? AND c.name!='' AND g.utc>?", (team, g["utc"])
            ).fetchone()
            if coach and not newer:
                con.execute(
                    "INSERT INTO coaches (team, name) VALUES (?,?) "
                    "ON CONFLICT(team) DO UPDATE SET name=excluded.name", (team, coach),
                )
            for p in box[side]["players"]:
                person, s = p["player"]["person"], p["stats"]
                con.execute(
                    "INSERT OR REPLACE INTO players VALUES (?,?,?)",
                    (person["code"], person["name"], p["player"]["positionName"]),
                )
                con.execute(
                    "INSERT INTO player_lines VALUES (?,?,?,?,?,?)",
                    (code, person["code"], team, s["timePlayed"] or 0, s["valuation"] or 0,
                     s["points"] or 0),
                )
                if "startFive" in s:
                    con.execute(
                        "INSERT INTO details VALUES (?,?,?,?,?,?,?)",
                        (code, person["code"], int(bool(s["startFive"])),
                         s.get("totalRebounds") or 0, s.get("fieldGoalsAttemptedTotal") or 0,
                         s.get("fieldGoalsAttempted3") or 0, s.get("fieldGoalsMade3") or 0),
                    )


def sync(con: sqlite3.Connection) -> SyncResult:
    """Refresh the schedule and download the missing box scores."""
    result = SyncResult()
    transport = httpx.HTTPTransport(retries=3)
    # The API rejects the default urllib client (403), so we send our own generic name.
    headers = {"User-Agent": "fantasy-stats/1.0"}
    with httpx.Client(base_url=BASE, headers=headers, timeout=60, transport=transport) as client:
        r = client.get(f"/v2/competitions/E/seasons/{SEASON}/games")
        r.raise_for_status()
        store_schedule(con, r.json()["data"])
        recent = (datetime.now(UTC) - timedelta(days=CORRECTION_DAYS)).strftime("%Y-%m-%dT%H:%M")
        codes = [
            row["code"]
            for row in con.execute(
                "SELECT code FROM games WHERE played=1 AND "
                "(utc > ? OR code NOT IN (SELECT game FROM team_lines) "
                "OR code NOT IN (SELECT game FROM details) "
                # Database without coach names: repeat only the latest rounds.
                "OR (round > (SELECT MAX(round) FROM games WHERE played=1) - ? "
                "AND code NOT IN (SELECT game FROM game_coaches))) ORDER BY utc",
                (recent, COACH_ROUNDS),
            )
        ]

        def fetch(code: int) -> tuple[int, dict[str, Any] | Exception]:
            try:
                resp = client.get(f"/v3/competitions/E/seasons/{SEASON}/games/{code}/stats")
                resp.raise_for_status()
                return code, resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                return code, exc

        with ThreadPoolExecutor(4) as pool:
            for code, box in pool.map(fetch, codes):
                try:
                    if isinstance(box, Exception):
                        raise box
                    store_box(con, code, box)
                    result.fetched += 1
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    log.warning("Game %s skipped: %s", code, exc)
                    result.errors.append(f"Game {code}: {exc}")
    try:
        injuries.refresh(con)
    except (httpx.HTTPError, ValueError) as exc:  # the old report stays in effect
        log.warning("Injuries not refreshed: %s", exc)
        result.errors.append(f"Injuries: {exc}")
    set_meta(con, "last_sync", datetime.now(UTC).isoformat(timespec="seconds"))
    return result
