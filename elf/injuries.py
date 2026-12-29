"""Injuries from the BasketNews report (one public page, read at most every half hour)."""

import html
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from .db import get_meta, set_meta
from .model import Data, View, load, turns
from .names import name_key

URL = "https://basketnews.com/news-212393-euroleague-injury-report-updated.html"
MIN_INTERVAL = timedelta(minutes=30)
MIN_ROWS = 20  # fewer than this means the page has changed, so we keep the old data
STATUS_MAP = {
    "out": "out", "doubtful": "doubt", "uncertain": "doubt", "questionable": "doubt",
    "game-time": "doubt", "expected": "ok", "probable": "ok", "ready": "ok",
}
# After leaving the report these players are still not playing for the club.
LEFT = re.compile(r"parted ways|deregistered|not included in official|left the (club|team)"
                  r"|released|terminated|waived", re.I)
# Word that identifies a club on BasketNews -> API code.
CLUBS = {
    "efes": "IST", "milan": "MIL", "barca": "BAR", "barcelona": "BAR", "besiktas": "BES",
    "zvezda": "RED", "dubai": "DUB", "bayern": "MUN", "fenerbahce": "ULK", "hapoel": "HTA",
    "baskonia": "BAS", "asvel": "ASV", "maccabi": "TEL", "olympiacos": "OLY",
    "panathinaikos": "PAN", "paris": "PRS", "partizan": "PAR", "madrid": "MAD",
    "valencia": "PAM", "virtus": "VIR", "zalgiris": "ZAL",
}


@dataclass(frozen=True)
class Entry:
    """One row of the report."""

    club: str
    name: str
    status: str
    note: str


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse(page: str) -> list[Entry]:
    """Extract the rows of the injury table.

    Raises
    ------
    ValueError
        When the table does not have the expected shape.
    """
    club, result = "", []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        if "injury_reports__team-cell" in row:
            words = name_key(_text(row))
            club = next((CLUBS[w] for w in words if w in CLUBS), "")
            continue
        cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) == 5 and club and cells[2].lower() in STATUS_MAP:
            result.append(Entry(club, cells[1], cells[2], cells[4]))
    if len(result) < MIN_ROWS:
        raise ValueError(f"the injury report has only {len(result)} rows")
    return result


def _find(entry: Entry, index: dict[tuple[str, ...], list[str]], data: Data) -> str | None:
    """Full name, and failing that the same surname and initial in the same club."""
    exact = index.get(name_key(entry.name), [])
    if len(exact) == 1:
        return exact[0]
    words = name_key(entry.name.split(" ", 1)[-1])
    initial = entry.name[:1].lower()
    close = [
        p for p, ls in data.player_lines.items()
        if ls[-1].team == entry.club
        and name_key(data.names[p].split(",")[0]) == words
        and data.names[p].split(",")[-1].strip()[:1].lower() == initial
    ]
    return close[0] if len(close) == 1 else None


def _keep(
    con: sqlite3.Connection, data: Data, rows: list[tuple[str, ...]], when: str | None = None
) -> None:
    """Keep the last report before every game, to measure later how reliable it is.

    A report covers all clubs, so in the first turn it also shows what was known at the trade
    deadline about those who play later. Clubs whose game has started keep the earlier version.

    Parameters
    ----------
    when : str, optional
        When the report was downloaded, if not now.
    """
    now = when or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    game = next((g for g in data.games if g.utc > now and (when or not g.played)), None)
    if game is None:
        return
    games = data.round_games(game.round)
    key = (game.round, turns(games)[game.local_date])
    started = {
        t for g in games if g.local_date == game.local_date and g.utc <= now
        for t in (g.home, g.road)
    }
    kept = con.execute("SELECT DISTINCT club FROM injury_history WHERE round=? AND turn=?", key)
    for club in {r["club"] for r in kept} - started:
        con.execute("DELETE FROM injury_history WHERE round=? AND turn=? AND club=?", (*key, club))
    con.executemany("INSERT OR IGNORE INTO injury_history VALUES (?,?,?,?,?,?,?,?)",
                    [(*key, *row, now) for row in rows if row[1] not in started])


def _cleared(
    old: list[sqlite3.Row], listed: set[str], unmatched: list[str], view: View
) -> list[tuple[str, ...]]:
    """Players who were in the previous report but are not in the new one.

    Their transfer is remembered, and after an injury they count as returning (doubtful if they
    were still "Out"). A coach's decision is not an injury, so then nothing is assumed.
    """
    gone = [r for r in old if r["player"] not in listed]
    if len(gone) > len(old) / 2:
        return []  # more likely a changed page than so many recoveries
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    spelled = [set(name_key(x)) for x in unmatched]
    result = []
    for r in gone:
        surname = set(name_key(view.data.names[r["player"]].split(",")[0]))
        if any(surname <= words for words in spelled):
            continue  # still listed, only spelled differently
        if LEFT.search(r["note"]):
            status = "out"
        elif view.missed(r["player"], r["club"]) < 2 or "coach's decision" in r["note"].lower():
            status = ""
        else:
            status = "doubt" if r["status"] == "out" else "back"
        result.append((r["player"], r["club"], status, r["raw"], r["note"], now))
    return result


def store(con: sqlite3.Connection, entries: list[Entry]) -> list[str]:
    """Replace the previous report with a new one. Returns the unmatched names."""
    data = load(con)
    view = View(data)
    index: dict[tuple[str, ...], list[str]] = {}
    for code, name in data.names.items():
        index.setdefault(name_key(name), []).append(code)
    unmatched, rows = [], {}
    for e in entries:
        player = _find(e, index, data)
        if player is None:
            unmatched.append(f"{e.name} ({e.club})")
            continue
        status = STATUS_MAP[e.status.lower()]
        # Expected to play after a longer absence: teammates will lose minutes.
        if status == "ok" and view.missed(player, e.club) >= 2:
            status = "back"
        rows[player] = (player, e.club, status, e.status, e.note[:500])
    old = con.execute("SELECT * FROM injuries").fetchall()
    synced = get_meta(con, "injuries_sync")
    if old and synced and not con.execute("SELECT 1 FROM injury_history LIMIT 1").fetchone():
        # Older versions did not keep reports; save the one that is about to be replaced.
        stamp = datetime.fromisoformat(synced).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with con:
            _keep(con, data, [tuple(r) for r in old], stamp)
    names = [u.rsplit(" (", 1)[0] for u in unmatched]
    cleared = _cleared(old, set(rows), names, view)
    with con:
        con.executemany("DELETE FROM cleared WHERE player=?", [(p,) for p in rows])
        con.executemany("INSERT OR REPLACE INTO cleared VALUES (?,?,?,?,?,?)", cleared)
        con.execute("DELETE FROM injuries")
        con.executemany("INSERT INTO injuries VALUES (?,?,?,?,?)", rows.values())
        gone = [(p, club, status, "Removed", note)
                for p, club, status, _, note, _ in map(tuple, con.execute("SELECT * FROM cleared"))]
        _keep(con, data, [*rows.values(), *gone])
    set_meta(con, "injuries_unmatched", "; ".join(unmatched))
    set_meta(con, "injuries_sync", datetime.now(UTC).isoformat(timespec="seconds"))
    return unmatched


def refresh(con: sqlite3.Connection) -> bool:
    """Download the report if the previous one is older than half an hour."""
    last = get_meta(con, "injuries_sync")
    if last and datetime.now(UTC) - datetime.fromisoformat(last) < MIN_INTERVAL:
        return False
    r = httpx.get(URL, headers={"User-Agent": "fantasy-stats/1.0"}, timeout=30,
                  follow_redirects=True)
    r.raise_for_status()
    store(con, parse(r.text))
    return True


def stale(con: sqlite3.Connection) -> bool:
    """Whether the last successful report is older than 12 hours."""
    last = get_meta(con, "injuries_sync")
    return not last or datetime.now(UTC) - datetime.fromisoformat(last) > timedelta(hours=12)
