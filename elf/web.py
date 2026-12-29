"""Web interface."""

import asyncio
import csv
import io
import json
import logging
import os
import re
import sqlite3
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import (
    auth,
    backtest,
    builder,
    calls,
    captain,
    coach,
    impact,
    injuries,
    lineup,
    risers,
    service,
    simulate,
    squad,
    trends,
)
from .db import DEFAULT_PATH, connect, get_meta
from .model import (
    POSITIONS,
    STATUSES,
    Data,
    Projection,
    View,
    hidden_aces,
    load,
    pick,
    project_round,
    turns,
    upside,
)
from .sync import sync

log = logging.getLogger(__name__)
TZ = ZoneInfo("Europe/Belgrade")
SYNC_EVERY = 3 * 3600
GAME_LENGTH = 135 * 60  # results are fetched this long after tip-off
BEFORE_ROUND = 20 * 60  # last refresh before the day's first game


def _sync_once() -> list[str]:
    """Sync and save the picks, using its own connection."""
    con = connect()
    try:
        errors = sync(con).errors
        _, rnd, projections = service.current(con)
        if rnd:
            service.snapshot(con, rnd, projections)
        service.snapshot_advice(con)
        service.save_reports(con)
        service.backup(con, Path(os.environ.get("ELF_DB") or DEFAULT_PATH).parent / "backup")
        service.notify(con)  # does nothing unless Telegram is configured
        return errors
    finally:
        con.close()


def _next_sync() -> float:
    """Seconds until the next refresh: 3 hours, or sooner before and after a game."""
    con = connect()
    try:
        now = datetime.now(UTC)
        waits = [
            (datetime.fromisoformat(r["utc"].replace("Z", "+00:00")) - now).total_seconds() + shift
            for r in con.execute("SELECT utc FROM games WHERE played=0 AND utc > ? "
                                 "ORDER BY utc LIMIT 20",
                                 ((now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
            for shift in (-BEFORE_ROUND, GAME_LENGTH)
        ]
    finally:
        con.close()
    return min([SYNC_EVERY, *(w for w in waits if w > 60)])


async def _sync_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_sync_once)
        except Exception:  # the service must keep running even when the API is unavailable
            log.exception("Automatic sync failed")
        await asyncio.sleep(_next_sync())


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Run the periodic sync while the service is up."""
    auth.check_config()
    task = asyncio.create_task(_sync_loop())
    yield
    task.cancel()


app = FastAPI(title="ELF", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
PUBLIC_HOST = os.environ.get("ELF_HOST", "")
app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", *filter(None, [PUBLIC_HOST])]
)
HERE = Path(__file__).parent
templates = Jinja2Templates(HERE / "templates")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
WILDCARD = 11  # trades without a limit: ten players and the coach
TRADES = (1, 2, 3, 4, WILDCARD)
MAX_BUDGET = 300
SURE = 0.85  # below this chance of playing it is shown next to the player
# Main sections of the menu; the first page of each opens when the section is clicked.
NAV = (
    ("Round", (("/", "Picks"), ("/lineup", "Lineup"), ("/captain", "Captain"),
               ("/coaches", "Coaches"))),
    ("My team", (("/team", "Team"), ("/trades", "Trades"), ("/build", "Ideal team"),
                 ("/simulate", "Simulation"))),
    ("Market", (("/risers", "Price risers"), ("/aces", "Hidden aces"), ("/prices", "Prices"))),
    ("Clubs", (("/trends", "Trends"), ("/key", "Key players"), ("/defenses", "Defenses"),
               ("/players", "Players and injuries"))),
    ("Review", (("/report", "Round report"), ("/predictions", "Predictions"),
                ("/model", "Model"))),
)


@app.middleware("http")
async def require_login(request: Request, call_next):  # noqa: ANN001, ANN201
    """Without a valid session only the login is available."""
    if auth.password() and not (
        request.url.path in ("/login", "/health") or request.url.path.startswith("/static/")
    ):
        con = connect()
        try:
            ok = auth.valid_session(con, request.cookies.get(auth.COOKIE, ""))
        finally:
            con.close()
        if not ok:
            return RedirectResponse("/login", 303)
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@app.middleware("http")
async def same_origin(request: Request, call_next):  # noqa: ANN001, ANN201
    """Reject a POST coming from another site."""
    origin = request.headers.get("origin")
    if request.method == "POST" and origin:
        if urlsplit(origin).netloc != request.headers.get("host"):
            return PlainTextResponse("Request from another site rejected.", 403)
    return await call_next(request)


def local_time(utc: str) -> str:
    """Belgrade time, e.g. ``29 Dec 20:45``."""
    if not utc:
        return "never"
    return datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone(TZ).strftime(
        "%d %b %H:%M"
    )


def person(name: str) -> str:
    """Name as people write it: ``SMITH JR, JOHN`` becomes ``John Smith Jr``; TJ stays TJ."""
    last, _, first = name.partition(", ")
    text = re.sub(r"\bMc([a-z])", lambda m: "Mc" + m[1].upper(), f"{first} {last}".strip().title())
    return re.sub(r"^[B-DF-HJ-NP-TV-Z][b-df-hj-np-tv-z]\b", lambda m: m[0].upper(), text)


templates.env.filters.update(local=local_time, person=person)
templates.env.globals.update(
    STATUSES=STATUSES, POSITIONS=POSITIONS, NAV=NAV, SURE=SURE,
    static_version=int(max(f.stat().st_mtime for f in (HERE / "static").iterdir())),
)


def db() -> Iterator[sqlite3.Connection]:
    """One connection per request."""
    con = connect()
    try:
        yield con
    finally:
        con.close()


Con = Annotated[sqlite3.Connection, Depends(db)]


def _page(request: Request, name: str, con: sqlite3.Connection, **ctx: object) -> HTMLResponse:
    ctx |= {"last_sync": get_meta(con, "last_sync"), "msg": request.query_params.get("msg", "")}
    return templates.TemplateResponse(request, name, ctx)


def _back(path: str, msg: str = "") -> RedirectResponse:
    return RedirectResponse(f"{path}?msg={quote(msg)}" if msg else path, 303)


@app.get("/health")
def health() -> PlainTextResponse:
    """Check that the service is up."""
    return PlainTextResponse("ok")


@app.get("/login")
def login_page(request: Request) -> Response:
    """Login form."""
    return templates.TemplateResponse(request, "login.html", {"error": ""})


@app.post("/login")
def login(request: Request, con: Con, password: Annotated[str, Form()] = "") -> Response:
    """Log in with the password."""
    if auth.blocked():
        error, code = "Too many attempts. Wait one minute.", 429
    elif auth.check_password(password):
        response = RedirectResponse("/", 303)
        response.set_cookie(auth.COOKIE, auth.new_session(con), max_age=auth.LIFETIME,
                            httponly=True, secure=bool(PUBLIC_HOST), samesite="lax")
        return response
    else:
        error, code = "Wrong password.", 401
    return templates.TemplateResponse(request, "login.html", {"error": error}, status_code=code)


@app.get("/prices")
def prices(request: Request, con: Con, team: str = "") -> Response:
    """Quick price entry, club by club."""
    data = load(con)
    view, rnd = View(data), max(data.finished_rounds(), default=0)
    clubs, done = sorted(view.rosters), service.confirmed_clubs(con, rnd)
    if not clubs:
        return _back("/", "The database is empty, refresh the data first")
    if team not in clubs:
        team = next((t for t in clubs if t not in done), clubs[0])
    rows = [
        {"code": p, "name": data.names[p], "pos": data.pos[p], "price": data.price(p),
         "points": next((x.fantasy for x in data.player_lines[p] if x.round == rnd), None)}
        for p in sorted(view.rosters[team], key=lambda p: data.names[p])
    ]
    return _page(request, "prices.html", con, rnd=rnd, clubs=clubs, done=done, team=team, rows=rows,
                 names=data.teams, coach=_coach_names(con).get(team),
                 coach_price=squad.coach_prices(con).get(team))


@app.post("/prices")
def save_prices(
    con: Con, team: Annotated[str, Form()], code: Annotated[list[str], Form()],
    pos: Annotated[list[str], Form()], price: Annotated[list[str], Form()],
    coach_price: Annotated[str, Form()] = "",
) -> Response:
    """Confirm the prices of one club."""
    data = load(con)
    if team not in data.teams or not len(code) == len(pos) == len(price):
        raise HTTPException(400, "Invalid input")
    try:
        service.confirm_club(con, data, team, coach_price, list(zip(code, pos, price, strict=True)))
    except ValueError as exc:
        return RedirectResponse(f"/prices?team={team}&msg={quote(f'Not saved. {exc}')}", 303)
    _, rnd, projections = service.current(con)
    if rnd:
        service.snapshot(con, rnd, projections)
    service.snapshot_advice(con)
    return _back("/prices", f"Confirmed: {data.teams[team]}")


@app.get("/prices.csv")
def price_history(con: Con) -> Response:
    """Price history by round."""
    data = load(con)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["round", "kind", "code", "name", "position", "price", "source", "saved"])
    for r in con.execute("SELECT * FROM price_history WHERE kind!='club' "
                         "ORDER BY round, kind, code"):
        name = (data.names if r["kind"] == "player" else data.teams).get(r["code"], "")
        writer.writerow([r["round"], r["kind"], r["code"], name, r["pos"] or "", r["price"],
                         r["source"], r["saved"]])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=prices.csv"})


@app.get("/")
def index(request: Request, con: Con) -> Response:
    """Picks for the next round."""
    data, rnd, projections = service.current(con)
    roles, upcoming = impact.new_roles(View(data)), service.trade_round(data)
    ahead = projections  # while a round is in progress, the next decision is about the one after
    if upcoming and upcoming != rnd:
        ahead = project_round(data, upcoming, params=service.get_params(con))
    return _page(request, "index.html", con, data=data, rnd=rnd, picks=pick(projections),
                 projections=sorted(projections, key=lambda p: -p.expected),
                 games=data.round_games(rnd) if rnd else [], stale=injuries.stale(con),
                 breakouts=risers.breakouts(data, service.trade_round(data)),
                 covers=impact.covers(View(data)), roles=roles, upcoming=upcoming, upside=upside,
                 starts=[x for x in risers.starts(data, ahead) if x.likely] if upcoming else [],
                 by_player={p.player: p for p in ahead},
                 mine=set(squad.get_squad(con).players),
                 clubs=_clubs(data), turns=sorted({p.turn for p in projections}))


@app.get("/aces")
def aces(request: Request, con: Con) -> Response:
    """Small-role players with breakout potential."""
    data, rnd, projections = service.current(con)
    notes = {r["player"]: r["note"] for r in con.execute("SELECT * FROM injuries")}
    return _page(request, "aces.html", con, rnd=rnd, aces=hidden_aces(projections), notes=notes,
                 covers=impact.covers(View(data)), names=data.names, teams=data.teams,
                 stale=injuries.stale(con))


def _coach_names(con: sqlite3.Connection) -> dict[str, str]:
    return {r["team"]: r["name"] for r in con.execute("SELECT * FROM coaches WHERE name NOT NULL")}


@app.get("/coaches")
def coaches(request: Request, con: Con) -> Response:
    """Coach ranking for the upcoming round."""
    data = load(con)
    rnd = service.trade_round(data)
    later = [{c.team: c for c in coach.rank_coaches(data, rnd + i)} for i in (1, 2)] if rnd else []
    done = [r for r in data.finished_rounds() if r >= backtest.FIRST_ROUND]
    return _page(request, "coaches.html", con, rnd=rnd, teams=data.teams, later=later,
                 coaches=coach.rank_coaches(data, rnd) if rnd else [], names=_coach_names(con),
                 prices=squad.coach_prices(con), mine=squad.get_squad(con).coach,
                 back=coach.backtest(data, done))


@app.get("/captain")
def captains(request: Request, con: Con) -> Response:
    """Captain plan for the upcoming or current round."""
    data = load(con)
    rnd = data.next_round()
    projections = project_round(data, rnd, params=service.get_params(con)) if rnd else []
    plans = service.captain_plans(con, data, rnd) if rnd else {"mine": [], "league": []}
    saved = con.execute("SELECT data FROM advice WHERE round=?", (rnd,)).fetchone()
    if rnd and saved and data.round_games(rnd)[0].utc <= service.now_utc():
        # The round is in progress: the plan saved before it started applies.
        raw = json.loads(saved["data"]).get("captains", {})
        plans |= {k: [captain.Step(**s) for s in v] for k, v in raw.items()}
    played = {t for t, ls in data.team_lines.items() if ls[-1].round == rnd}
    team = {p.player: p.team for p in projections}
    points = {p: sum(x.fantasy for x in ls if x.round == rnd)
              for p, ls in data.player_lines.items() if team.get(p) in played}
    mine = set(squad.get_squad(con).players)
    done = [r for r in data.finished_rounds() if r >= backtest.FIRST_ROUND]
    return _page(request, "captain.html", con, rnd=rnd, data=data, plans=plans, points=points,
                 top=captain.eligible(projections)[:12], mine=mine,
                 own=[p for p in captain.eligible(projections) if p.player in mine],
                 by={p.player: p for p in projections}, back=captain.backtest(data, done))


@app.get("/trends")
def trends_page(request: Request, con: Con, team: str = "") -> Response:
    """Team trends by position and for coaches. They do not affect the projections."""
    data = load(con)
    if not data.finished_rounds():
        return _back("/", "No finished rounds")
    cells = trends.table(View(data))
    records = trends.coaches(data)
    rnd = data.next_round()
    hot, cold = trends.matchups(data, cells, rnd) if rnd else ([], [])
    mine = squad.get_squad(con)
    my_players: dict[tuple[str, str], list[str]] = {}
    for p in mine.players:
        club = data.moved.get(p, data.player_lines[p][-1].team)
        my_players.setdefault((club, data.pos[p]), []).append(person(data.names[p]))
    team = team if team in cells["attack"] else ""
    return _page(
        request, "trends.html", con, team=team, rnd=rnd, names=data.teams, cells=cells,
        teams=sorted(cells["attack"], key=lambda t: data.teams[t]), positions=POSITIONS,
        records=records, record=records.get(team), coach=_coach_names(con).get(team),
        league={v: trends.league_coach_average(records, v) for v in ("home", "road", "all")},
        hot=hot, cold=cold, mine=my_players, my_coach=mine.coach, coach_names=_coach_names(con),
        coach_rows=trends.coach_matchups(data, records, rnd) if rnd else [],
        past=[] if team else trends.history(data),
    )


@app.get("/key")
def key_players_page(request: Request, con: Con) -> Response:
    """Who each team depends on and who steps in without them."""
    data, rnd, projections = service.current(con)
    rows = impact.key_players(data, rnd, service.get_params(con)) if rnd else []
    view = View(data)
    games = {x.player: g for x in rows
             for g in risers.fixtures(data, view, x.player, x.team, rnd) if g.round == rnd}
    return _page(request, "key.html", con, rnd=rnd, rows=rows, names=data.names, games=games,
                 mine=set(squad.get_squad(con).players), clubs=_clubs(data),
                 turn={p.player: p.turn for p in projections},
                 turns=sorted({p.turn for p in projections}))


@app.get("/risers")
def price_risers(request: Request, con: Con) -> Response:
    """Players whose price is likely to rise."""
    data = load(con)
    rnd = service.trade_round(data)
    rows = risers.forecast(data, rnd, service.get_params(con)) if rnd else []
    mine = set(squad.get_squad(con).players)
    big = risers.breakouts(data, rnd)
    return _page(
        request, "risers.html", con, rnd=rnd, live=rnd != data.next_round(), names=data.names,
        mine=mine, count=max((len(x.points) for x in rows), default=0), top=rows[:20],
        own=[x for x in rows if x.player in mine], target=risers.TARGET, cheap_limit=risers.CHEAP,
        cheap=[x for x in rows if x.price <= risers.CHEAP][:12], shooter=risers.SHOOTER,
        breakouts=big, big={x.player for x in big}, covers=impact.covers(View(data)),
    )


@app.get("/lineup")
def lineup_page(request: Request, con: Con) -> Response:
    """Lineup and captain advice between turns."""
    data = load(con)
    state = service.lineup_state(con, data)
    shown = None
    if state:
        shown = state.change.lineup if state.change else state.current
    return _page(request, "lineup.html", con, s=state, names=data.names, shown=shown,
                 positions=POSITIONS)


@app.post("/lineup")
def save_lineup(
    con: Con, player: Annotated[list[str], Form()], role: Annotated[list[str], Form()],
    captain: Annotated[str, Form()] = "",
) -> Response:
    """Save the lineup the user has in the game."""
    if len(player) != len(role):
        raise HTTPException(400, "Invalid input")
    roles = list(zip(player, role, strict=True))
    chosen = lineup.Lineup([p for p, r in roles if r == "start"],
                           "".join(p for p, r in roles if r == "sixth"), captain)
    data = load(con)
    try:
        service.save_lineup(con, data, chosen)
    except ValueError as exc:
        return _back("/lineup", f"Lineup not saved: {exc}")
    return _back("/lineup", "Lineup saved")


def _club(data: Data, player: str) -> str:
    return data.moved.get(player, data.player_lines[player][-1].team)


def _clubs(data: Data) -> list[tuple[str, str]]:
    return sorted(data.teams.items(), key=lambda x: x[1])


def _market(data: Data, rnd: int | None, projections: list[Projection]) -> list[dict]:
    """Every player with a price, game and projection, best projection first."""
    games = data.round_games(rnd) if rnd else []
    order, by = turns(games), {p.player: p for p in projections}
    game = {g.home: (f"{g.home} vs {g.road}", order[g.local_date]) for g in games}
    game |= {g.road: (f"{g.road} at {g.home}", order[g.local_date]) for g in games}
    rows = []
    for code, lines in data.player_lines.items():
        club, proj = _club(data, code), by.get(code)
        text, turn = game.get(club, ("", None))
        played = [x.fantasy for x in lines if x.minutes > 0]
        status = data.statuses.get(code, "")
        rows.append({
            "code": code, "name": person(data.names[code]), "team": club, "pos": data.pos[code],
            "last": person(data.names[code].partition(", ")[0]), "game": text, "turn": turn,
            "points": proj.expected if proj else 0.0, "price": data.price(code),
            "average": sum(played) / len(played) if played else 0.0,
            "status": ", ".join(filter(None, (
                STATUSES.get(status, "") or ("" if proj else "not playing"),
                f"{100 * proj.play:.0f}% to play" if proj and proj.play < SURE else "",
            ))),
        })
    return sorted(rows, key=lambda r: (-r["points"], r["name"]))


def _market_page(data: Data, rnd: int | None, rows: list[dict]) -> dict:
    return {"rnd": rnd, "live": rnd != data.next_round(), "market": rows, "clubs": _clubs(data),
            "turns": sorted({r["turn"] for r in rows if r["turn"]}),
            "by": {r["code"]: r for r in rows}}


@app.get("/team")
def my_squad(request: Request, con: Con) -> Response:
    """My team on the court and all players to choose from."""
    data = load(con)
    rnd, mine = service.trade_round(data), squad.get_squad(con)
    rows = _market(data, rnd, project_round(data, rnd, params=service.get_params(con))
                   if rnd else [])
    mine.players = [p for p in mine.players if p in data.player_lines]
    return _page(request, "squad.html", con, **_market_page(data, rnd, rows), squad=mine,
                 slots=squad.SLOTS, teams=data.teams, coach_names=_coach_names(con),
                 coach_prices=squad.coach_prices(con))


@app.get("/trades")
def trades_page(request: Request, con: Con, trades: int = 4) -> Response:
    """Suggested trades for the next round."""
    data, params = load(con), service.get_params(con)
    rnd, limit = service.trade_round(data), trades if trades in TRADES else 4
    plan = None
    if rnd:
        plan = (builder.wildcard(con, data, rnd, params) if limit == WILDCARD
                else squad.plan(con, data, rnd, limit, params))
    rows = _market(data, rnd, project_round(data, rnd, params=params) if rnd else [])
    return _page(request, "trades.html", con, **_market_page(data, rnd, rows), data=data,
                 limit=limit, plan=plan, squad=squad.get_squad(con), teams=data.teams,
                 coach_names=_coach_names(con), worth=builder.squad_worth(con, data))


@app.get("/build")
def ideal_team(
    request: Request, con: Con, budget: str = "", rounds: int = 1, unlimited: bool = False
) -> Response:
    """The best team built from zero, for a budget or without a limit."""
    data, params = load(con), service.get_params(con)
    rnd, worth, mine = service.trade_round(data), builder.squad_worth(con, data), None
    amount, rounds, team, problem = worth or 100.0, 3 if rounds == 3 else 1, None, ""
    players, chief, own = [], {}, squad.get_squad(con)
    try:
        amount = float(budget.replace(",", ".")) if budget.strip() else amount
        if not 0 < amount <= MAX_BUDGET:
            raise ValueError
    except ValueError:
        amount, problem = worth or 100.0, f"Enter a budget between 1 and {MAX_BUDGET} credits."
    if not rnd:
        problem = "There is no upcoming round to build a team for."
    if not problem:
        team, values = builder.ideal(con, data, rnd, None if unlimited else amount,
                                     rounds, params)
        if not team:
            problem = ("No full team fits this budget. Raise it, or enter more prices on the "
                       "Prices page.")
    if team:
        rows = {r["code"]: r for r in _market(data, rnd, list(values.now.values()))}
        entries = [lineup.entry(p, data.pos[p], values.now[p].turn, values.now[p])
                   for p in team.players]
        best = lineup.recommend(entries, min(e.turn for e in entries)).lineup
        roles = dict.fromkeys(best.field, "Starter") | {best.sixth: "Sixth man",
                                                        best.captain: "Captain"}
        order = ["Captain", "Starter", "Sixth man", "Bench"]
        players = sorted(({**rows[p], "role": roles.get(p, "Bench")} for p in team.players),
                         key=lambda m: (order.index(m["role"]), -m["points"]))
        c = next(c for c in coach.rank_coaches(data, rnd) if c.team == team.coach)
        name = _coach_names(con).get(c.team) or data.teams[c.team]
        chief = {"team": c.team, "name": person(name),
                 "game": f"{c.team} {'vs' if c.home else 'at'} {c.opp}", "turn": c.turn,
                 "points": c.expected, "price": squad.coach_prices(con).get(c.team)}
        if own.coach and Counter(data.pos.get(p) for p in own.players) == Counter(squad.SLOTS):
            mine = values.team(data, frozenset(own.players), own.coach)
    return _page(request, "build.html", con, rnd=rnd, live=rnd != data.next_round(),
                 budget=amount, rounds=rounds, team=team, unlimited=unlimited,
                 players=players, coach=chief, problem=problem, worth=worth, mine=mine,
                 owned=set(own.players), my_coach=own.coach)


@app.get("/simulate")
def simulation(
    request: Request, con: Con, out: Annotated[list[str] | None, Query()] = None,
    a: Annotated[list[str] | None, Query()] = None, b: Annotated[list[str] | None, Query()] = None,
) -> Response:
    """Compare two versions of my team over many simulated rounds."""
    data, own = load(con), squad.get_squad(con)
    rnd, state = service.trade_round(data), {"out": out or [], "a": a or out or [], "b": b or []}
    if any(p not in data.player_lines for ps in state.values() for p in ps):
        raise HTTPException(400, "Unknown player")
    projections = project_round(data, rnd, params=service.get_params(con)) if rnd else []
    rows = _market(data, rnd, projections)
    ready = rnd and Counter(data.pos.get(p) for p in own.players) == Counter(squad.SLOTS)
    result, problem, credits = None, "", {}
    if ready and state["out"]:
        staying = [p for p in own.players if p not in state["out"]]
        expected = {c.team: c.expected for c in coach.rank_coaches(data, rnd)}.get(own.coach, 0.0)
        try:
            result = simulate.compare(staying + state["a"], staying + state["b"], data.pos,
                                      projections, expected, expected)
        except ValueError as exc:
            problem = str(exc)
        for side in ("a", "b"):
            prices = [data.price(p) for p in state["out"] + state[side]]
            n = len(state["out"])
            credits[side] = None if None in prices else (
                round(own.bank + sum(prices[:n]) - sum(prices[n:]), 1))
    return _page(request, "simulate.html", con, **_market_page(data, rnd, rows), squad=own,
                 ready=ready, state=state, result=result, problem=problem, credits=credits,
                 runs=simulate.RUNS)


@app.post("/team")
def save_my_squad(
    con: Con, player: Annotated[list[str] | None, Form()] = None,
    coach: Annotated[str, Form()] = "", bank: Annotated[str, Form()] = "0",
) -> Response:
    """Save the lineup, the coach and the remaining credits."""
    data = load(con)
    chosen = [p for p in player or [] if p]
    if any(p not in data.names for p in chosen) or (coach and coach not in data.teams):
        raise HTTPException(400, "Invalid input")
    try:
        squad.save_squad(con, squad.Squad(chosen, coach, float(bank.replace(",", ".") or 0)))
    except ValueError as exc:
        return _back("/team", f"Team not saved: {exc}")
    service.snapshot_advice(con)
    return _back("/team", "Team saved")


@app.post("/price/{kind}/{code}")
def save_price(
    kind: str, code: str, con: Con, price: Annotated[str, Form()] = "",
    back: Annotated[str, Form()] = "/trades",
) -> Response:
    """Save a player or coach price; an empty field deletes it."""
    data = load(con)
    if (kind, code in data.names, code in data.teams) not in (
        ("player", True, False), ("coach", False, True)
    ):
        raise HTTPException(400, "Invalid input")
    allowed = ("/coaches", *(f"/trades?trades={n}" for n in TRADES))
    target = back if back in allowed else "/trades"
    try:
        value = float(price.replace(",", ".")) if price.strip() else None
        if value is not None and not 0 < value < 100:
            raise ValueError
    except ValueError:
        return _back(target.split("?")[0], "Invalid price")
    if kind == "player":
        service.set_fantasy(con, data, code, data.pos[code], value)
    else:
        with con:
            service.set_coach_price(con, max(data.finished_rounds(), default=0), code, value)
    service.snapshot_advice(con)
    return RedirectResponse(target, 303)


@app.get("/defenses")
def defenses(request: Request, con: Con) -> Response:
    """Defense factors and pace for all teams."""
    data = load(con)
    view = View(data)
    rnd = data.next_round()
    opp = {}
    for g in data.round_games(rnd) if rnd else []:
        opp[g.home], opp[g.road] = g.road, g.home
    rows = [
        {
            "code": t, "name": data.teams[t], "pace": view.pace(t), "opp": opp.get(t, ""),
            "f": {p: [view.defense_factor(t, p, n) for n in (3, 5, 0)] for p in POSITIONS},
        }
        for t in sorted(data.team_lines, key=lambda t: data.teams[t])
    ]
    return _page(request, "defenses.html", con, rows=rows, league=view.league_pace)


@app.get("/players")
def players(request: Request, con: Con, team: str = "") -> Response:
    """Statuses, positions and prices."""
    data, rnd, projections = service.current(con)
    chance = {p.player: p.play for p in projections}
    view = View(data)
    teams = sorted(view.rosters, key=lambda t: data.teams[t])
    team = team if team in teams else ""
    manual = {r["player"]: r for r in con.execute("SELECT * FROM status")}
    reported = {r["player"]: r for r in con.execute("SELECT * FROM injuries")}
    cleared = {r["player"]: r for r in con.execute("SELECT * FROM cleared")
               if view.player_lines[r["player"]][-1].utc <= r["removed"]}
    rows = [
        {
            "cleared": cleared.get(p), "now": data.statuses.get(p, ""), "play": chance.get(p),
            "code": p, "name": data.names[p], "team": t, "pos": data.pos[p],
            "price": data.price(p), "status": manual[p]["status"] if p in manual else "",
            "note": manual[p]["note"] if p in manual else "", "report": reported.get(p),
            "minutes": view.base_minutes(p), "missed": view.missed(p, t),
        }
        for t in ([team] if team else teams) for p in view.rosters[t]
    ]
    rows.sort(key=lambda r: (data.teams[r["team"]], -r["minutes"]))
    # No team selected: only those who need a decision (have a status or recently missed games).
    if not team:
        rows = [r for r in rows if r["status"] or r["report"] or r["cleared"]
                or (1 <= r["missed"] <= 6 and r["minutes"] >= 12)]
    return _page(request, "players.html", con, rnd=rnd, rows=rows, teams=teams,
                 names=data.teams, team=team,
                 priced=len(data.prices), total=len(data.names), source=injuries.URL,
                 injuries_sync=get_meta(con, "injuries_sync"), stale=injuries.stale(con),
                 unmatched=get_meta(con, "injuries_unmatched"))


@app.post("/players/{player}")
def save_player(
    player: str, con: Con, pos: Annotated[str, Form()], price: Annotated[str, Form()] = "",
    status: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "",
    team: Annotated[str, Form()] = "",
) -> Response:
    """Save one player's status, position and price."""
    data = load(con)
    if player not in data.names or pos not in POSITIONS or status not in ("", "ok", *STATUSES):
        raise HTTPException(400, "Invalid input")
    path = f"/players?team={quote(team)}"
    try:
        value = float(price.replace(",", ".")) if price.strip() else None
        # An unchanged price is not written, so that the estimate does not start over.
        if value != data.price(player) or pos != data.pos[player]:
            service.set_fantasy(con, data, player, pos, value)
    except ValueError:
        return _back("/players", f"Invalid price for {data.names[player]}")
    with con:
        if status:
            con.execute("INSERT OR REPLACE INTO status VALUES (?,?,?,?)",
                        (player, status, note.strip()[:200], service.now_utc()))
        else:
            con.execute("DELETE FROM status WHERE player=?", (player,))
    _, rnd, projections = service.current(con)
    if rnd:
        service.snapshot(con, rnd, projections)
    service.snapshot_advice(con)
    return RedirectResponse(path, 303)


@app.post("/import")
def upload(con: Con, file: Annotated[UploadFile, File()]) -> Response:
    """Import a fantasy CSV."""
    try:
        count, problems = service.import_csv(con, file.file.read(2_000_000).decode("utf-8"))
    except UnicodeDecodeError:
        return _back("/players", "The file must be a UTF-8 CSV")
    more = f" Problems ({len(problems)}): " + "; ".join(problems[:8]) if problems else ""
    return _back("/players", f"Imported: {count}.{more}")


@app.get("/fantasy.csv")
def template_csv(con: Con) -> Response:
    """CSV of all players, ready for prices to be filled in."""
    data = load(con)
    lines = ["player,team,position,price"]
    for p, ls in sorted(data.player_lines.items(), key=lambda x: (x[1][-1].team, data.names[x[0]])):
        price = data.price(p)
        name = data.names[p].replace('"', "")
        lines.append(f'"{name}",{ls[-1].team},{data.pos[p]},{"" if price is None else price}')
    return Response("\n".join(lines) + "\n", media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=fantasy.csv"})


@app.get("/report")
def latest_report(con: Con) -> Response:
    """Redirect to the last finished round."""
    done = load(con).finished_rounds()
    return _back(f"/report/{done[-1]}") if done else _back("/", "No finished rounds")


@app.get("/report/{rnd}")
def round_report(rnd: int, request: Request, con: Con) -> Response:
    """Report for one round."""
    data = load(con)
    available = sorted({x.round for ls in data.team_lines.values() for x in ls})
    if rnd not in available or rnd < 2:
        raise HTTPException(404, "The round has not been played")
    saved = {r["round"]: r for r in service.saved_reports(con)}
    note = con.execute("SELECT text FROM notes WHERE round=?", (rnd,)).fetchone()
    return _page(request, "report.html", con, r=saved.get(rnd) or service.report(con, data, rnd),
                 stored=rnd in saved, note=note["text"] if note else "",
                 rounds=[x for x in available if x >= 2])


@app.post("/report/{rnd}/note")
def save_note(rnd: int, con: Con, text: Annotated[str, Form()] = "") -> Response:
    """Save a note for the round; an empty one is deleted."""
    if not load(con).round_games(rnd):
        raise HTTPException(404, "Unknown round")
    with con:
        con.execute("DELETE FROM notes WHERE round=?", (rnd,))
        if text.strip():
            con.execute("INSERT INTO notes VALUES (?,?)", (rnd, text.strip()[:5000]))
    return _back(f"/report/{rnd}", "Note saved")


@app.get("/predictions")
def predictions_page(request: Request, con: Con, rnd: int = 0) -> Response:
    """Every type of prediction, expected versus actual."""
    results, waiting = calls.graded(con, load(con))
    rounds = sorted({r.round for r in results})
    if rnd and rnd not in rounds:
        raise HTTPException(404, "No graded predictions for this round")
    part = [r for r in results if not rnd or r.round == rnd]
    return _page(request, "predictions.html", con, totals=calls.summary(part, waiting),
                 kinds=calls.KINDS, traits=calls.TRAITS, show=calls.show, rounds=rounds, rnd=rnd,
                 min_rounds=calls.MIN_ROUNDS)


@app.get("/model")
def model_page(request: Request, con: Con) -> Response:
    """Backtest over the whole season."""
    data = load(con)
    ready = data.finished_rounds() and data.finished_rounds()[-1] >= backtest.FIRST_ROUND
    result = backtest.run(data, service.get_params(con)) if ready else None
    return _page(request, "model.html", con, r=result, params=service.get_params(con),
                 versions=service.by_version(service.saved_reports(con)))


@app.post("/sync")
def sync_now(con: Con) -> Response:
    """Manual sync."""
    try:
        errors = _sync_once()
    except httpx.HTTPError as exc:
        return _back("/", f"The API is unavailable ({type(exc).__name__})")
    return _back("/", f"Refreshed with errors: {'; '.join(errors[:3])}" if errors else "Refreshed")
