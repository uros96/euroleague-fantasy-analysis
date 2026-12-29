"""SQLite database: schema and access."""

import os
import sqlite3
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "elf.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (code TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS games (
    code INTEGER PRIMARY KEY, round INTEGER NOT NULL, utc TEXT NOT NULL, local_date TEXT NOT NULL,
    home TEXT NOT NULL, road TEXT NOT NULL, home_score INTEGER, road_score INTEGER,
    played INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS team_lines (
    game INTEGER, team TEXT, opp TEXT, secs REAL, pir REAL, pts REAL,
    fga REAL, oreb REAL, tov REAL, fta REAL, PRIMARY KEY (game, team)
);
CREATE TABLE IF NOT EXISTS players (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, api_pos TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS player_lines (
    game INTEGER, player TEXT, team TEXT, secs REAL, pir REAL, pts REAL,
    PRIMARY KEY (game, player)
);
CREATE TABLE IF NOT EXISTS fantasy (
    player TEXT PRIMARY KEY, pos TEXT, price REAL, price_round INTEGER
);
CREATE TABLE IF NOT EXISTS status (
    player TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS injuries (
    player TEXT PRIMARY KEY, club TEXT NOT NULL, status TEXT NOT NULL, raw TEXT NOT NULL,
    note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cleared (
    player TEXT PRIMARY KEY, club TEXT NOT NULL, status TEXT NOT NULL, raw TEXT NOT NULL,
    note TEXT NOT NULL, removed TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS injury_history (
    round INTEGER, turn INTEGER, player TEXT, club TEXT NOT NULL, status TEXT NOT NULL,
    raw TEXT NOT NULL, note TEXT NOT NULL, saved TEXT NOT NULL, PRIMARY KEY (round, turn, player)
);
CREATE TABLE IF NOT EXISTS predictions (
    round INTEGER, player TEXT, created TEXT NOT NULL, rank INTEGER, data TEXT NOT NULL,
    hidden INTEGER,
    PRIMARY KEY (round, player)
);
CREATE TABLE IF NOT EXISTS round_model (
    round INTEGER PRIMARY KEY, version TEXT NOT NULL, params TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    round INTEGER PRIMARY KEY, saved TEXT NOT NULL, complete INTEGER NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS game_coaches (
    game INTEGER, team TEXT, name TEXT NOT NULL, PRIMARY KEY (game, team)
);
CREATE TABLE IF NOT EXISTS coaches (team TEXT PRIMARY KEY, name TEXT, price REAL);
CREATE TABLE IF NOT EXISTS squad (player TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS advice (
    round INTEGER PRIMARY KEY, created TEXT NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS details (
    game INTEGER, player TEXT, started INTEGER NOT NULL, reb REAL, fga REAL, fg3a REAL, fg3m REAL,
    PRIMARY KEY (game, player)
);
CREATE TABLE IF NOT EXISTS lineups (
    round INTEGER, turn INTEGER, source TEXT NOT NULL, saved TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (round, turn)
);
CREATE TABLE IF NOT EXISTS price_history (
    round INTEGER, kind TEXT, code TEXT, pos TEXT, price REAL, source TEXT NOT NULL,
    saved TEXT NOT NULL, PRIMARY KEY (round, kind, code)
);
CREATE TABLE IF NOT EXISTS calls (
    round INTEGER, kind TEXT, key TEXT, shown INTEGER NOT NULL, made TEXT NOT NULL,
    version TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (round, kind, key)
);
CREATE TABLE IF NOT EXISTS notes (round INTEGER PRIMARY KEY, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open the database (and create the schema if it does not exist).

    Parameters
    ----------
    path : Path | str | None
        Path to the database; defaults to ``$ELF_DB`` or ``data/elf.db``.
    """
    target = str(path or os.environ.get("ELF_DB") or DEFAULT_PATH)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(target, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    columns = {r["name"] for r in con.execute("PRAGMA table_info(predictions)")}
    if "hidden" not in columns:  # databases created before the "Hidden aces" page
        con.execute("ALTER TABLE predictions ADD COLUMN hidden INTEGER")
    return con


def get_meta(con: sqlite3.Connection, key: str, default: str = "") -> str:
    """Read a value from the meta table."""
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    """Write a value to the meta table."""
    with con:
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))
