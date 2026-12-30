"""Tests on a made-up league, plus a check against the SPEC when a real database exists."""

import json
import random
import sqlite3
from collections import Counter
from dataclasses import replace
from itertools import combinations, product
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from elf import (
    auth,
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
    web,
)
from elf.db import DEFAULT_PATH, SCHEMA, connect, set_meta
from elf.model import (
    MODEL_VERSION,
    Params,
    View,
    hidden_aces,
    load,
    pick,
    project_round,
    top,
    upside,
    without_statuses,
)
from elf.sync import store_box, store_schedule

TEAMS = ["AAA", "BBB", "CCC", "DDD"]
SQUAD = [("G1", "Guard", 30), ("G2", "Guard", 25), ("G3", "Guard", 15), ("F1", "Forward", 30),
         ("F2", "Forward", 28), ("F3", "Forward", 22), ("C1", "Center", 28), ("C2", "Center", 22)]
PAIRS = [[(0, 1), (2, 3)], [(0, 2), (1, 3)], [(0, 3), (1, 2)]]


def add_game(con, code, rnd, home, road, *, played=True, absent=(), soft="DDD"):
    """Add a game; team ``soft`` allows centers 50% more PIR."""
    box, score = {}, {}
    for side, team, opp in (("local", home, road), ("road", road, home)):
        rows = []
        for tag, pos, minutes in SQUAD:
            player = team + tag
            mins = 0 if player in absent else minutes
            pir = mins * (0.75 if opp == soft and pos == "Center" else 0.5)
            pts = mins // 2 + (tag == "G1" and side == "local")
            rows.append({"player": {"person": {"code": player, "name": f"{tag}, {team}"},
                                    "positionName": pos},
                         "stats": {"timePlayed": mins * 60, "valuation": pir, "points": pts}})
        score[side] = sum(r["stats"]["points"] for r in rows)
        total = {"timePlayed": 2400, "valuation": 0, "points": score[side],
                 "fieldGoalsAttemptedTotal": 60, "offensiveRebounds": 10, "turnovers": 12,
                 "freeThrowsAttempted": 20}
        box[side] = {"players": rows, "total": total}
    day = f"2099-01-{rnd:02}"
    store_schedule(con, [{
        "gameCode": code, "round": rnd, "utcDate": f"{day}T19:00:00Z",
        "localDate": f"{day}T20:00:00", "played": played,
        "local": {"club": {"code": home, "name": home}, "score": score["local"] * played},
        "road": {"club": {"code": road, "name": road}, "score": score["road"] * played},
    }])
    if played:
        store_box(con, code, box)
    return box


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setenv("ELF_DB", str(tmp_path / "t.db"))
    c = connect()
    for rnd in range(1, 11):
        for i, (a, b) in enumerate(PAIRS[rnd % 3]):
            add_game(c, rnd * 10 + i, rnd, TEAMS[a], TEAMS[b], played=rnd < 10)
    yield c
    c.close()


def test_defense_factor_finds_soft_team(con):
    view = View(load(con))
    # The opponents' expectation includes 2 of 8 other games against DDD: 1.5 / 1.125.
    assert view.defense_factor("DDD", "Center") == pytest.approx(4 / 3)
    assert view.defense_factor("DDD", "Guard") == pytest.approx(1.0)


def test_box_with_wrong_score_is_rejected(con):
    box = add_game(con, 999, 9, "AAA", "BBB")
    box["local"]["players"][0]["stats"]["points"] += 1
    with pytest.raises(ValueError, match="score"):
        store_box(con, 999, box)


def test_past_projection_ignores_later_games(con):
    before = [p.to_dict() for p in project_round(load(con), 6)]
    with con:
        con.execute("UPDATE player_lines SET pir=99 WHERE game>=60")
    assert [p.to_dict() for p in project_round(load(con), 6)] == before


def test_out_player_minutes_respect_cap(con):
    view = View(load(con), params=Params(absence_share=1.0))
    minutes, source = view.redistribute("AAA", ["AAAC1"], [])
    assert "AAAC1" not in minutes
    assert minutes["AAAC2"] == pytest.approx(30)  # +8, then the limit
    assert source["AAAC2"]["AAAC1"] == pytest.approx(8)
    minutes, _ = view.redistribute("AAA", ["AAAG3"], [])
    assert sum(minutes.values()) == pytest.approx(190)  # 200 − 15 + 5, the rest is above the limit


def test_only_part_of_absent_minutes_is_passed_on(con):
    minutes, _ = View(load(con)).redistribute("AAA", ["AAAG3"], [])
    assert sum(minutes.values()) == pytest.approx(185 + 15 * Params().absence_share)


def test_long_absence_is_not_counted_twice(con):
    for code in (70, 80, 90):
        g = con.execute("SELECT * FROM games WHERE code=?", (code,)).fetchone()
        add_game(con, code, g["round"], g["home"], g["road"], absent=("AAAC1",))
    view = View(load(con))
    assert view.missed("AAAC1", "AAA") == 3
    _, source = view.redistribute("AAA", ["AAAC1"], [])
    assert source["AAAC2"]["AAAC1"] < 8.01
    assert view.played_share("AAAC1", "AAA") < 0.5


def test_out_and_doubtful_statuses(con):
    with con:
        con.execute("INSERT INTO status VALUES ('AAAC1','doubt','','')")
    by = {p.player: p for p in project_round(load(con), 10)}
    assert by["AAAC1"].confidence == "low"
    assert by["AAAC2"].alternatives and by["AAAC2"].minutes == pytest.approx(22)
    with con:
        con.execute("UPDATE status SET status='out'")
    by = {p.player: p for p in project_round(load(con), 10)}
    assert "AAAC1" not in by and "role" in by["AAAC2"].signals
    assert "AAAC1" in {p.player for p in project_round(without_statuses(load(con)), 10)}


def test_csv_import_and_price_estimate(con):
    text = "player,team,position,price\nAAA C2,AAA,forward,10\nSomeone Unknown,AAA,guard,5\n"
    count, problems = service.import_csv(con, text)
    assert count == 1 and len(problems) == 1
    data = load(con)
    assert data.pos["AAAC2"] == "Forward" and data.price("AAAC2") == 10
    with con:
        con.execute("UPDATE fantasy SET price_round=8")
    data = load(con)
    line = data.player_lines["AAAC2"][-1]
    assert data.price("AAAC2") == round(10 + (line.fantasy - 11) / 25, 1)


def test_snapshot_freezes_started_games_and_feeds_report(con, monkeypatch):
    projections = project_round(load(con), 10)
    service.snapshot(con, 10, projections)
    count = con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    assert count == len(projections)
    monkeypatch.setattr(service, "now_utc", lambda: "2099-02-01T00:00:00Z")
    service.snapshot(con, 10, [])
    assert con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == count
    for i, (a, b) in enumerate(PAIRS[1]):
        add_game(con, 100 + i, 10, TEAMS[a], TEAMS[b])
    r = service.report(con, load(con), 10)
    assert r["saved"] and r["complete"] and len(r["items"]) == len(pick(projections)) > 0


def test_notify_sends_only_on_change(con, monkeypatch):
    sent = []
    monkeypatch.setattr(service, "telegram", lambda text: sent.append(text) or True)
    assert service.notify(con) == ["picks"]
    assert service.notify(con) == []
    with con:
        con.execute("INSERT INTO status VALUES ('AAAC1','out','','')")
    assert service.notify(con) == ["picks"] and len(sent) == 2


def test_web_pages_and_status_form(con):
    client = TestClient(web.app, base_url="http://localhost")  # without "with": no sync loop
    for path in ("/", "/aces", "/key", "/prices", "/prices.csv", "/captain", "/risers", "/coaches",
                 "/lineup", "/team", "/defenses", "/players", "/players?team=AAA", "/report",
                 "/model", "/fantasy.csv"):
        assert client.get(path).status_code == 200, path
    form = {"pos": "Center", "status": "out", "price": "7,5", "team": "AAA"}
    evil = client.post("/players/AAAC1", data=form, headers={"Origin": "http://evil.test"})
    assert evil.status_code == 403
    assert client.post("/players/AAAC1", data=form).status_code == 200
    data = load(con)
    assert data.statuses == {"AAAC1": "out"} and data.price("AAAC1") == 7.5
    assert client.post("/players/AAAC1", data=form | {"status": "x"}).status_code == 400


@pytest.mark.skipif(not Path(DEFAULT_PATH).exists(), reason="no real database (elf sync)")
def test_spec_reference_factors():
    """SPEC section 8: rounds 1–19, API positions (on a database copy, no fantasy positions)."""
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    with sqlite3.connect(DEFAULT_PATH) as source:
        source.backup(c)
    c.executescript(SCHEMA)  # an older database may not have the newest tables
    c.execute("DELETE FROM fantasy")
    data = load(c)
    cut = min(g.utc for g in data.round_games(20))
    view = View(data, cut)
    expected = {("ASV", "Center"): [1.23, 1.35, 1.36], ("PRS", "Guard"): [1.08, 0.85, 1.10],
                ("PAR", "Center"): [1.58, 1.44, 1.08]}
    for (team, pos), values in expected.items():
        got = [view.defense_factor(team, pos, n) for n in (3, 5, 0)]
        assert got == pytest.approx(values, abs=0.0051), json.dumps([team, got])
    c.close()


def report_page(rows):
    """A page shaped like the BasketNews table, padded with unknown names up to the minimum."""
    club = '<tr><td class="injury_reports__team-cell"><a href="/teams/1">{}</a></td></tr>'
    row = "<tr><td>C</td><td><a>{}</a></td><td><span>{}</span></td><td>Round 10</td><td>x</td></tr>"
    filler = [("Paris Basketball", f"Someone Unknown{i}", "Out") for i in range(25)]
    return "".join(club.format(c) + row.format(n, s) for c, n, s in [*rows, *filler])


def test_injury_report_statuses_moves_and_manual_override(con, monkeypatch):
    monkeypatch.setattr(injuries, "CLUBS", injuries.CLUBS | {"aaa": "AAA", "bbb": "BBB"})
    page = report_page([("AAA", "C1 AAA", "Out"), ("AAA", "G1 AAA", "Game-time"),
                        ("AAA", "F1 AAA", "Ready"), ("BBB", "F2 AAA", "Out")])
    unmatched = injuries.store(con, injuries.parse(page))
    assert len(unmatched) == 25
    data = load(con)
    assert data.statuses == {"AAAC1": "out", "AAAG1": "doubt", "AAAF2": "out"}
    assert data.moved == {"AAAF2": "BBB"}
    by = {p.player: p for p in project_round(data, 10)}
    assert "AAAF2" not in by and by["AAAF3"].minutes > 22  # the departure frees up minutes
    with con:
        con.execute("INSERT INTO status VALUES ('AAAC1','ok','','')")
    assert "AAAC1" not in load(con).statuses


def test_last_injury_report_before_every_round_is_kept(con):
    row = "SELECT round, turn, player, raw FROM injury_history"
    injuries.store(con, [injuries.Entry("AAA", "G1 AAA", "Out", "knee")])
    injuries.store(con, [injuries.Entry("AAA", "G1 AAA", "Doubtful", "knee")])
    assert [tuple(r) for r in con.execute(row)] == [(10, 1, "AAAG1", "Doubtful")]
    with con:  # the round is over, the next one gets its own copy
        con.execute("UPDATE games SET played=1")
    add_game(con, 110, 11, "AAA", "BBB", played=False)
    injuries.store(con, [injuries.Entry("AAA", "G1 AAA", "Out", "knee")])
    assert {r["round"] for r in con.execute(row)} == {10, 11}


def test_broken_injury_page_keeps_old_report(con):
    with pytest.raises(ValueError, match="rows"):
        injuries.parse("<html><table></table></html>")


def test_hidden_aces_are_ranked_and_reported(con):
    with con:
        con.execute("UPDATE player_lines SET pir=12 WHERE player='AAAG3'")
        con.execute("INSERT INTO status VALUES ('AAAG2','out','','')")
    projections = project_round(load(con), 10)
    aces = hidden_aces(projections)
    assert aces[0].player == "AAAG3" and "G2, AAA is out" in aces[0].openings
    assert all(p.season_minutes <= 15 for p in aces)
    service.snapshot(con, 10, projections)
    for i, (a, b) in enumerate(PAIRS[1]):
        add_game(con, 100 + i, 10, TEAMS[a], TEAMS[b])
    with con:
        con.execute("UPDATE player_lines SET pir=20 WHERE player='AAAG3' AND game>=100")
    r = service.report(con, load(con), 10)
    assert r["hidden"][0]["p"].player == "AAAG3" and r["hidden_hits"] == 1


def test_reports_are_stored_graded_and_frozen(con):
    service.snapshot(con, 10, project_round(load(con), 10))
    assert service.save_reports(con) == []  # round 10 has not been played yet
    for i, (a, b) in enumerate(PAIRS[1]):
        add_game(con, 100 + i, 10, TEAMS[a], TEAMS[b])
    assert service.save_reports(con) == [10]
    r = service.saved_reports(con)[0]
    live = service.report(con, load(con), 10)
    assert r["items"] == live["items"] and r["version"] == MODEL_VERSION
    assert {i["verdict"] for i in r["items"]} <= {"good", "solid", "bad"}
    total = service.by_version([r])[0]
    assert total["good"] + total["solid"] + total["bad"] == total["picks"] > 0
    client = TestClient(web.app, base_url="http://localhost")
    client.post("/report/10/note", data={"text": "check the centers"})
    assert "check the centers" in client.get("/report/10").text
    assert "check the centers" in service.review(con)
    assert client.get("/model").status_code == 200
    # Once the next round is finished, the old report no longer changes.
    for i, (a, b) in enumerate(PAIRS[2]):
        add_game(con, 110 + i, 11, TEAMS[a], TEAMS[b])
    with con:
        con.execute("UPDATE player_lines SET pir=50 WHERE game>=100")
    assert service.save_reports(con) == []
    assert service.saved_reports(con)[0]["items"] == r["items"]


def test_coach_points_follow_rules():
    cases = [(1, 10), (10, 10), (11, 20), (20, 20), (21, 25), (-10, -5), (-11, -10), (-21, -20)]
    assert all(coach.coach_points(m, False) == p for m, p in cases)
    assert coach.coach_points(15, True) == 10 and coach.coach_points(-15, True) == -5


def test_coach_ranking_prefers_stronger_team(con):
    with con:  # AAA beats everyone convincingly
        con.execute("UPDATE team_lines SET pts=pts+40 WHERE team='AAA'")
    ranked = coach.rank_coaches(load(con), 10)
    assert ranked[0].team == "AAA" and ranked[0].big_win > ranked[0].big_loss
    assert coach.backtest(load(con), [6, 7, 8])["model"] == 25


def test_lineup_uses_captain_sixth_and_bench():
    values = {"Guard": [10, 9, 2, 1], "Forward": [8, 7, 3, 1], "Center": [6, 5]}
    # 2-2-1: 40 + captain 10 + sixth man 5 + bench (2+1+3+1)/2
    assert squad.lineup_value(values) == pytest.approx(58.5)


@pytest.fixture
def team(con):
    """A team from all four clubs, with prices for everyone."""
    data = load(con)
    mine = ["AAAG1", "BBBG1", "CCCG1", "AAAG3", "AAAF1", "BBBF1", "CCCF1", "AAAF2", "AAAC1",
            "BBBC1"]
    for p in data.names:
        service.set_fantasy(con, data, p, data.pos[p], 10.0)
    with con:
        con.execute("UPDATE coaches SET price=5")
        con.executemany("INSERT OR IGNORE INTO coaches (team, price) VALUES (?,5)",
                        [(t,) for t in TEAMS])
    squad.save_squad(con, squad.Squad(mine, "AAA", 0.0))
    return mine


def test_plan_replaces_injured_within_limits(con, team):
    with con:
        con.execute("INSERT INTO status VALUES ('AAAG1','out','','')")
    p = squad.plan(con, load(con), 10)
    assert p.advice[0].player == "AAAG1" and p.advice[0].verdict == "replace"
    assert "AAAG1" in {s.out for s in p.swaps} and len(p.swaps) <= 4
    data = load(con)
    assert all(data.pos[s.out] == data.pos[s.into] for s in p.swaps if s.pos != "Coach")
    assert p.gain >= squad.MIN_GAIN and p.bank_after >= 0
    assert len(squad.plan(con, data, 10, limit=1).swaps) == 1


def test_plan_respects_budget_and_missing_prices(con, team):
    data = load(con)
    with con:
        con.execute("INSERT INTO status VALUES ('AAAG1','out','','')")
        for p in data.names:
            if p not in team:
                con.execute("UPDATE fantasy SET price=30 WHERE player=?", (p,))
        con.execute("UPDATE coaches SET price=50 WHERE team!='AAA'")
    assert squad.plan(con, load(con), 10).swaps == []
    with con:
        con.execute("UPDATE fantasy SET price=NULL WHERE player='AAAG1'")
    p = squad.plan(con, load(con), 10)
    assert not p.swaps and "G1, AAA" in p.problems[0]


def test_squad_pages_and_advice_grading(con, team):
    client = TestClient(web.app, base_url="http://localhost")
    form = {"player": team, "coach": "BBB", "bank": "2,5"}
    assert client.post("/team", data=form).status_code == 200
    assert squad.get_squad(con) == squad.Squad(team, "BBB", 2.5)
    assert "twice" in client.post("/team", data=form | {"player": [team[0]] * 2}).text
    price = {"price": "7", "back": "/coaches"}
    assert client.post("/price/coach/AAA", data=price).status_code == 200
    assert squad.coach_prices(con)["AAA"] == 7
    assert client.post("/price/player/none", data={"price": "7"}).status_code == 400
    service.snapshot(con, 10, project_round(load(con), 10))
    for i, (a, b) in enumerate(PAIRS[1]):
        add_game(con, 100 + i, 10, TEAMS[a], TEAMS[b])
    assert service.save_reports(con) == [10]
    advice = service.saved_reports(con)[0]["advice"]
    assert advice["my_coach"] == "BBB" and advice["my_points"] in (10, -5)
    assert "Coaches and trades" in client.get("/report/10").text
    assert "Coaches (" in service.review(con) and "Captain (my team)" in service.review(con)
    assert set(advice["captains"]) == {"mine", "league"}


def test_dataset_import_positions_prices_and_coaches(con, tmp_path):
    (tmp_path / "fantasy").mkdir()
    (tmp_path / "player_map.csv").write_text(
        "player_id,team,dunkest_id,fantasy_team,position,match_method\n"
        "PAAAC1,AAA,1,XXX,Forward,team_and_name\n"
        "PAAAG1,AAA,,,Guard,manual\nPAAAG2,AAA,,,,unmatched\n"
    )
    (tmp_path / "fantasy" / "players_latest.csv").write_text(
        "scraped_at_utc,dunkest_id,player,position,team,credits\n"
        "2099-01-08 23:59,1,C. AAA,Forward,XXX,9.5\n"
        "2099-01-08 23:59,9,T. Coach,Head Coach,XXX,7.5\n"
    )
    r = service.import_dataset(con, tmp_path)
    assert (r["players"], r["coaches"], r["round"]) == (2, 1, 8)
    assert r["unpriced"] == ["G1, AAA"] and "G2, AAA" in r["missing"]
    data = load(con)
    assert data.pos["AAAC1"] == "Forward" and data.prices["AAAC1"] == (9.5, 8)
    assert data.price("AAAC1") != 9.5  # round 9 was played after the snapshot
    assert squad.coach_prices(con) == {"AAA": 7.5}
    assert without_statuses(data).prices == {}


def test_captain_plan_switches_only_when_first_disappoints(con):
    base = project_round(load(con), 10)
    early, late, doubtful = base[0], base[1], base[2]
    early.turn, early.fantasy, early.ceiling, early.minutes = 1, 18, 30, 30
    late.turn, late.fantasy, late.ceiling, late.minutes = 2, 20, 32, 30
    doubtful.turn, doubtful.fantasy, doubtful.status = 1, 40, "doubt"
    steps = captain.plan([early, late, doubtful])
    assert [s.player for s in steps] == [early.player, late.player]
    assert steps[0].keep_from == 20 and steps[0].value > 20  # the option to switch has value
    assert captain.follow(steps, {early.player: 25, late.player: 50}) == (early.player, 25)
    assert captain.follow(steps, {early.player: 10, late.player: 15}) == (late.player, 15)
    assert captain.plan([]) == []


def test_login_protects_everything_and_limits_guessing(con, monkeypatch):
    monkeypatch.setenv("ELF_PASSWORD", "secret-password-123")
    monkeypatch.setattr(auth, "_failures", [])
    client = TestClient(web.app, base_url="http://localhost", follow_redirects=False)
    for path in ("/", "/team", "/prices.csv"):
        assert client.get(path).headers["location"] == "/login"
    assert client.post("/team", data={"bank": "5"}).headers["location"] == "/login"
    assert squad.get_squad(con).bank == 0
    assert client.get("/health").text == "ok"
    client.cookies.set(auth.COOKIE, "9999999999.fake")
    assert client.get("/").status_code == 303
    client.cookies.clear()
    assert client.post("/login", data={"password": "secret-password-123"}).status_code == 303
    assert client.get("/").status_code == 200
    monkeypatch.setenv("ELF_PASSWORD", "new-password-456")
    assert client.get("/").status_code == 303  # changing the password logs out
    codes = [client.post("/login", data={"password": "x"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_public_host_requires_strong_password(monkeypatch):
    monkeypatch.setenv("ELF_HOST", "example.test")
    monkeypatch.setenv("ELF_PASSWORD", "short")
    with pytest.raises(RuntimeError, match="ELF_PASSWORD"):
        auth.check_config()


def test_confirming_club_prices_builds_history(con):
    client = TestClient(web.app, base_url="http://localhost")
    form = {"team": "AAA", "code": ["AAAG1", "AAAC1"], "pos": ["Guard", "Forward"],
            "price": ["7,5", ""], "coach_price": "6"}
    bad = client.post("/prices", data=form | {"price": ["7,5", "abc"]})
    assert "Not saved" in bad.text and load(con).prices == {}  # all or nothing
    assert "BBB" in client.post("/prices", data=form).text  # opens the next club
    data = load(con)
    assert data.price("AAAG1") == 7.5 and data.price("AAAC1") is None
    assert data.pos["AAAC1"] == "Forward" and squad.coach_prices(con) == {"AAA": 6}
    assert service.confirmed_clubs(con, 9) == {"AAA"}
    history = client.get("/prices.csv").text
    assert "9,player,AAAG1" in history and "9,coach,AAA" in history and "club" not in history


def test_backup_is_daily_and_limited(con, tmp_path):
    folder = tmp_path / "backup"
    folder.mkdir()
    for day in range(1, 21):
        (folder / f"elf-2020-01-{day:02}.db").touch()
    service.backup(con, folder, keep=5)
    files = sorted(f.name for f in folder.iterdir())
    assert len(files) == 5 and connect(folder / files[-1]).execute(
        "SELECT COUNT(*) FROM players").fetchone()[0] == 32


def entries(points=None):
    """Two turns: G1, G2, F1, F2 and C1 play first, the others second."""
    result = []
    for code, pos, turn, mean in (
        ("G1", "Guard", 1, 15), ("G2", "Guard", 1, 14), ("G3", "Guard", 2, 12),
        ("G4", "Guard", 2, 3), ("F1", "Forward", 1, 15), ("F2", "Forward", 1, 14),
        ("F3", "Forward", 2, 11), ("F4", "Forward", 2, 3), ("C1", "Center", 1, 16),
        ("C2", "Center", 2, 10),
    ):
        result.append(lineup.Entry(code, pos, turn, mean, 7, (points or {}).get(code)))
    return result


def test_lineup_changes_follow_the_rules():
    opening = lineup.Lineup(["G1", "G2", "F1", "F2", "C1"], "G3", "G1")
    good = {"G1": 20, "G2": 18, "F1": 20, "F2": 16, "C1": 25}
    kept = lineup.recommend(entries(good), 2, opening)
    assert kept.on == kept.off == [] and kept.gain == 0
    weak = lineup.recommend(entries(good | {"F2": 2, "C1": 9.5}), 2, opening)
    assert set(weak.off) == {"F2", "C1"} and set(weak.on) == {"F3", "C2"}
    assert weak.gain >= (11 - 2 + 10 - 9.5) / 2
    # F2 has played on the bench, so no result can bring them on.
    benched = lineup.Lineup(["G1", "G2", "F1", "F3", "C1"], "G3", "G1")
    late = lineup.recommend(entries(good | {"F1": 0, "F2": 50}), 2, benched)
    assert "F2" not in late.lineup.field and late.lineup.sixth != "F2"
    limits = {w.player: w for w in lineup.watch(entries(), 1, opening)}
    assert limits["C1"].into == "C2" and limits["C1"].below == pytest.approx(10)
    turn = {e.code: e.turn for e in entries()}
    assert all(turn[w.into] == 2 and w.into != opening.sixth for w in limits.values())
    with pytest.raises(ValueError, match="full squad"):
        lineup.recommend(entries()[:9], 1)


def test_lineup_score_and_validation():
    five = ["G1", "G2", "F1", "F2", "C1"]
    pos = {e.code: e.pos for e in entries()}
    ok = lineup.Lineup(five, "G3", "C1")
    assert not lineup.problem(pos, ok)
    # 5 starters + captain again + sixth man + half of 4 on the bench
    assert lineup.score(ok, list(pos), dict.fromkeys(pos, 10.0)) == 90
    assert "starting five" in lineup.problem(pos, lineup.Lineup(five[:4], "G3", "G1"))
    assert "captain" in lineup.problem(pos, lineup.Lineup(five, "G3", "C2"))
    assert "sixth" in lineup.problem(pos, lineup.Lineup(five, "C1", "C1"))


def test_lineup_between_turns_from_page_to_report(con, team, monkeypatch):
    with con:  # AAA-CCC stays in T1, BBB-DDD moves to T2
        con.execute("UPDATE games SET utc='2099-01-11T19:00:00Z', local_date='2099-01-11' "
                    "WHERE round=10 AND home='BBB'")
    now = ["2099-01-10T10:00:00Z"]
    monkeypatch.setattr(service, "now_utc", lambda: now[0])
    client = TestClient(web.app, base_url="http://localhost")
    service.snapshot(con, 10, project_round(load(con), 10))
    service.snapshot_advice(con)
    state = service.lineup_state(con, load(con))
    assert (state.turn, state.live, state.last, state.current) == (1, None, 2, None)
    opening = state.change.lineup
    now[0] = "2099-01-10T20:00:00Z"
    state = service.lineup_state(con, load(con))
    assert state.live == 1 and state.change is None and state.current == opening
    assert "T1 is in progress" in client.get("/lineup").text
    add_game(con, 100, 10, "AAA", "CCC")
    with con:  # restore T2 (add_game rewrote only its own game) and let everyone in T1 fail
        con.execute("UPDATE player_lines SET pir=0 WHERE game=100")
    now[0] = "2099-01-11T08:00:00Z"
    state = service.lineup_state(con, load(con))
    assert state.turn == 2 and state.live is None and state.source == "auto"
    assert state.change.on and all(state.entries[p].points is None for p in state.change.on)
    assert state.entries[state.change.lineup.captain].turn == 2
    sent = []
    monkeypatch.setattr(service, "telegram", lambda text: sent.append(text) or True)
    assert service.notify(con) == ["lineup"] and service.notify(con) == []
    assert "New captain" in sent[0] or "Keep the captain" in sent[0]
    page = client.get("/lineup").text
    assert "What to change before T2" in page and "I made these changes" in page
    best = state.change.lineup
    form = {"player": team, "captain": best.captain, "role": [
        "start" if p in best.field else "sixth" if p == best.sixth else "bench" for p in team]}
    assert "not saved" in client.post("/lineup", data=form | {"captain": ""}).text
    assert "Lineup saved" in client.post("/lineup", data=form).text
    state = service.lineup_state(con, load(con))
    assert state.source == "user" and not state.change.on and not state.change.off
    add_game(con, 101, 10, "BBB", "DDD")
    assert service.save_reports(con) == [10]
    graded = service.saved_reports(con)[0]["advice"]["lineup"]
    assert graded["gain"] > 0 and not graded["assumed"]
    assert "after the changes between turns" in client.get("/report/10").text
    assert "Lineup: opening" in service.review(con)


def test_trends_show_double_signal_and_coach_records(con):
    with con:  # BBB centers score more; in round 10 they play DDD, which allows a lot to centers
        con.execute("UPDATE player_lines SET pir=pir*1.6 WHERE player IN ('BBBC1','BBBC2')")
    data = load(con)
    cells = trends.table(View(data))
    assert cells["attack"]["BBB"]["Center"].season > 1.1
    assert cells["defense"]["DDD"]["Center"].rank == 1
    hot, _ = trends.matchups(data, cells, 10)
    assert ("BBB", "DDD", "Center") in {(m.team, m.opp, m.pos) for m in hot}
    records = trends.coaches(data)
    assert records["AAA"]["own"]["all"].games == 9 == records["AAA"]["against"]["all"].games
    assert {h["name"]: h["n"] for h in trends.history(data)}["All cases"] == 24
    client = TestClient(web.app, base_url="http://localhost")
    assert "Both high" in client.get("/trends").text
    assert "What they score" in client.get("/trends?team=BBB").text


def test_home_edge_and_missed_game_corrections(con):
    def fantasy(**params):
        return {p.player: p for p in project_round(load(con), 10, params=Params(**params))}

    plain, edge = fantasy(home_edge=0), fantasy()
    for p in edge.values():
        sign = 1 if p.home else -1
        assert p.fantasy - plain[p.player].fantasy == pytest.approx(sign * Params().home_edge)
    with con:
        con.execute("DELETE FROM player_lines WHERE player='AAAF3' AND game>=90")
    missed, plain = fantasy()["AAAF3"], fantasy(missed_penalty=0)["AAAF3"]
    assert plain.fantasy - missed.fantasy == pytest.approx(Params().missed_penalty)


def test_saved_params_of_an_older_version_still_load(con):
    set_meta(con, "params", json.dumps({"bench_penalty": 0.5, "defense_weight": 0.7}))
    assert service.get_params(con) == Params(defense_weight=0.7)


def test_price_forecast(con):
    assert risers.change(15, 5) == pytest.approx(0.38)
    data = load(con)
    service.set_fantasy(con, data, "AAAG1", "Guard", 4.0)
    service.set_fantasy(con, data, "AAAG2", "Guard", 30.0)
    rows = {x.player: x for x in risers.forecast(load(con), 10)}
    assert set(rows) == {"AAAG1", "AAAG2"}  # only players with a price
    assert rows["AAAG1"].total > 0 > rows["AAAG2"].total
    assert rows["AAAG1"].chance > 0.5 > rows["AAAG2"].chance
    assert rows["AAAG1"].target > 0.5 > rows["AAAG2"].target


def test_rise_chance_counts_rounding_floor_and_absence():
    def chance(points, price, plays=1.0, rise=0.1):
        return risers.rise_chance(points, price, 6, plays, rise)

    # Exactly at the threshold a typical game does not move the price by a whole step.
    assert chance([5.5], 5.0) < 0.5
    assert chance([8], 5.0, plays=0.5) == pytest.approx(chance([8], 5.0) / 2)
    # At the floor a missed round costs nothing, above it the lost 0.1 has to be made up.
    assert chance([8] * 3, 4.0, 0.7, 0.3) > chance([8.55] * 3, 4.5, 0.7, 0.3)
    assert chance([8] * 3, 5.0, rise=0.3) < chance([8] * 3, 5.0)


def test_price_drops_when_sitting_out_and_stops_at_the_floor(con):
    data = load(con)
    service.set_fantasy(con, data, "AAAG1", "Guard", 10.0)
    service.set_fantasy(con, data, "AAAG2", "Guard", 4.0)
    with con:
        con.execute("UPDATE fantasy SET price_round=8")
        con.execute("DELETE FROM player_lines WHERE player IN ('AAAG1','AAAG2') AND game>=90")
    data = load(con)
    assert data.price("AAAG1") == 9.9 and data.price("AAAG2") == 4.0


def test_big_game_of_a_cheap_player_raises_an_alert_once(con, monkeypatch):
    with con:
        con.execute("UPDATE player_lines SET pir=3 WHERE player='AAAG3'")
        con.execute("UPDATE player_lines SET pir=20, secs=1380 WHERE player='AAAG3' AND game>=90")
    service.set_fantasy(con, load(con), "AAAG3", "Guard", 4.7)
    found = risers.breakouts(load(con))
    assert [(x.player, x.round, x.first) for x in found] == [("AAAG3", 9, True)]
    assert "G3, AAA" in service.breakout_message(load(con), found)
    ahead = risers.breakouts(load(con), 10)[0].ahead
    assert [(g.round, g.opp, g.home) for g in ahead] == [(10, "CCC", True)]
    assert "Next: vs CCC" in service.breakout_message(load(con), risers.breakouts(load(con), 10))
    client = TestClient(web.app, base_url="http://localhost")
    for path in ("/", "/risers"):
        assert "first big game" in client.get(path).text
    sent = []
    monkeypatch.setattr(service, "telegram", lambda text: sent.append(text) or True)
    assert "breakouts" in service.notify(con)
    assert "breakouts" not in service.notify(con)
    # An expensive player, one who is out, or a next quiet game: no alert.
    service.set_fantasy(con, load(con), "AAAG3", "Guard", 9.0)
    assert not risers.breakouts(load(con))
    service.set_fantasy(con, load(con), "AAAG3", "Guard", 4.7)
    add_game(con, 100, 10, "AAA", "CCC")
    assert not risers.breakouts(load(con))


def test_fixture_verdicts():
    def verdict(home, win, allowed):
        return risers.Fixture(20, "OLY", home, win, allowed).verdict

    assert verdict(False, 0.2, 1.2) == "hard"  # a likely heavy defeat outweighs a soft position
    assert verdict(False, 0.5, 0.9) == "hard" and verdict(True, 0.5, 0.9) == "neutral"
    assert verdict(True, 0.4, 1.1) == "good" and verdict(False, 0.4, 1.1) == "neutral"


def exact_best(pools, budget):
    """Best team by trying every combination; only for very small pools."""
    groups = [list(combinations(pools[pos], n))
              for pos, n in (*squad.SLOTS.items(), (builder.COACH, 1))]
    teams = (tuple(x for part in parts for x in part) for parts in product(*groups))
    return max(builder._lineup(t, 0) for t in teams if sum(x.price for x in t) <= budget)


@pytest.mark.parametrize("budget", [52, 60, 75, 200])
def test_ideal_team_matches_the_exact_solution(budget):
    rng = random.Random(budget)
    pools = {}
    for pos, n in (("Guard", 7), ("Forward", 7), ("Center", 4), (builder.COACH, 3)):
        pools[pos] = []
        for i in range(n):
            value, price = rng.uniform(4, 22), rng.randint(40, 160) / 10
            pools[pos].append(builder._Item(f"{pos}{i}", pos, round(10 * price), value, (value,),
                                            "" if pos == builder.COACH else f"club{i % 4}"))
    cheapest = sum(x.price for pos, n in (*squad.SLOTS.items(), (builder.COACH, 1))
                   for x in sorted(pools[pos], key=lambda x: x.price)[:n])
    team = builder._search(pools, 10 * budget)
    if cheapest > 10 * budget:
        assert team is None
        return
    assert sum(x.price for x in team) <= 10 * budget
    # The search is not guaranteed to be perfect, but must stay within 1%.
    assert builder._lineup(team, 0) >= 0.99 * exact_best(pools, 10 * budget)


def test_ideal_team_and_wildcard(con, team):
    data = load(con)
    built, _ = builder.ideal(con, data, 10, 200.0)
    assert Counter(data.pos[p] for p in built.players) == Counter(squad.SLOTS)
    assert max(Counter(p[:3] for p in built.players).values()) <= squad.MAX_SAME_CLUB
    assert builder.ideal(con, data, 10, 5.0)[0] is None
    free, values = builder.ideal(con, data, 10, None)
    # Without a budget the most valuable players at every position win.
    for pos, n in squad.SLOTS.items():
        top = sorted((values.player(p) for p in values.now if data.pos[p] == pos), reverse=True)
        mine = sorted((values.player(p) for p in free.players if data.pos[p] == pos), reverse=True)
        assert mine == pytest.approx(top[:n])
    assert free.value >= built.value - 1e-9
    wild, four = builder.wildcard(con, data, 10), squad.plan(con, data, 10)
    assert wild.bank_after >= 0 and wild.gain >= four.gain - 0.5
    assert set(four.players) - set(team) == {s.into for s in four.swaps if s.pos != "Coach"}
    client = TestClient(web.app, base_url="http://localhost")
    assert "expected points" in client.get("/build?budget=200").text
    assert "its full price" in client.get("/build?budget=5&unlimited=1").text
    assert "No full team fits" in client.get("/build?budget=5").text
    assert "Enter a budget" in client.get("/build?budget=abc").text
    assert client.get("/trades?trades=11").status_code == 200
    applied = {"player": four.players, "coach": four.coach, "bank": str(four.bank_after)}
    assert "Team saved" in client.post("/team", data=applied).text
    assert sorted(squad.get_squad(con).players) == four.players


def test_simulation_compares_two_versions(con, team):
    data = load(con)
    projections = project_round(data, 10)
    same = simulate.compare(team, team, data.pos, projections, runs=50)
    assert same.gain == 0 and same.a_wins == same.b_wins == 0
    by = {p.player: p for p in projections}
    guards = [p for p in by if data.pos[p] == "Guard" and p not in team]
    worst = min((p for p in team if data.pos[p] == "Guard"), key=lambda p: by[p].fantasy)
    better = replace(by[guards[0]], fantasy=60.0, ceiling=65.0)
    swapped = [guards[0] if p == worst else p for p in team]
    r = simulate.compare(team, swapped, data.pos, [p for p in projections
                                                   if p.player != better.player] + [better],
                         runs=100)
    assert r.gain > 20 and r.b_wins > 0.95
    with pytest.raises(ValueError, match="needs 4 guards"):
        simulate.compare(team, [*team[:-1], guards[0]], data.pos, projections, runs=10)
    client = TestClient(web.app, base_url="http://localhost")
    assert "on average" in client.get(f"/simulate?out={worst}&b={guards[0]}").text
    center = next(p for p in team if data.pos[p] == "Center")
    assert "needs 4 guards" in client.get(f"/simulate?out={center}&b={guards[0]}").text
    assert client.get("/simulate?out=nobody").status_code == 400


def test_team_page_lists_players_with_filter_data(con, team):
    client = TestClient(web.app, base_url="http://localhost")
    page = client.get("/team").text
    assert page.count("<tr data-code=") == len(load(con).player_lines)
    assert 'data-turn="1"' in page and 'data-pos="Center"' in page
    assert client.get("/static/elf.js").status_code == 200
    assert web.person("MCCOLLUM JR, ERRICK") == "Errick McCollum Jr"
    assert web.person("SHORTS, TJ") == "TJ Shorts"


def test_chance_of_playing(con):
    # In rounds 6-9 the coach leaves out one of the two reserve guards of AAA.
    with con:
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG3' AND game IN "
                    "(SELECT code FROM games WHERE round IN (6, 7, 8))")
    data = load(con)
    by = {p.player: p for p in project_round(data, 10)}
    assert by["AAAG1"].play == pytest.approx(1.0)
    assert by["AAAG1"].expected == pytest.approx(by["AAAG1"].fantasy)
    rare = by["AAAG3"]
    assert 0.3 < rare.play < 0.8 and rare.expected == pytest.approx(rare.fantasy * rare.play)

    def play(player, **statuses):
        changed = replace(data, statuses=statuses)
        return {p.player: p.play for p in project_round(changed, 10)}[player]

    # Only a missing regular at the same position opens the door.
    assert play("AAAG3", AAAG1="out") > rare.play + 0.05
    assert play("AAAG3", AAAC1="out") == pytest.approx(rare.play)
    assert play("AAAG1", AAAG1="doubt") == pytest.approx(0.5)
    sure = replace(data, confirmed=frozenset({"AAAG3"}))
    assert {p.player: p.play for p in project_round(sure, 10)}["AAAG3"] == 1.0


def test_injured_regular_keeps_the_role_on_return(con):
    with con:
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG1' AND game IN "
                    "(SELECT code FROM games WHERE round IN (6, 7, 8, 9))")
    data = load(con)
    back = replace(data, statuses={"AAAG1": "back"})
    assert {p.player: p.play for p in project_round(back, 10)}["AAAG1"] == pytest.approx(1.0)
    assert View(data).play_chance("AAAG1", "AAA") < 0.3
    # Once back in the team, a regular counts as certain again.
    with con:
        con.execute("UPDATE player_lines SET secs=1800, pir=15 WHERE player='AAAG1' AND game IN "
                    "(SELECT code FROM games WHERE round=9)")
    assert View(load(con)).play_chance("AAAG1", "AAA") == pytest.approx(1.0)


def test_key_players_and_stand_ins(con):
    data = load(con)
    rows = {x.player: x for x in impact.key_players(data, 10)}
    assert "AAAG3" not in rows and rows["AAAC1"].thin and not rows["AAAG1"].thin
    assert rows["AAAG1"].share > rows["AAAG2"].share
    guard = rows["AAAG1"].stand_ins[0]
    assert data.pos[guard.player] == "Guard" and guard.minutes[1] > guard.minutes[0]
    assert "AAAG1" not in {x.player for x in impact.key_players(
        replace(data, statuses={"AAAG1": "out"}), 10)}


def test_cover_note_follows_the_missing_regular(con):
    # AAAG1 sits out rounds 7 and 8, and AAAG3 plays only then.
    sql = "(SELECT code FROM games WHERE round {})"
    with con:
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG1' AND game IN "
                    + sql.format("IN (7, 8)"))
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG3' AND game IN "
                    + sql.format("NOT IN (7, 8)"))
    data = load(con)
    note = impact.covers(View(data))["AAAG3"]
    assert (note.regular, note.rounds, note.state) == ("AAAG1", [7, 8], "back")
    assert note.without == 15 and note.usual == 0
    hurt = replace(data, statuses={"AAAG1": "out"})
    assert impact.covers(View(hurt))["AAAG3"].state == "out"
    assert "AAAF3" not in impact.covers(View(data))
    page = TestClient(web.app, base_url="http://localhost").get("/").text
    assert "was out, 0 otherwise; now back" in page


def test_stand_in_loses_minutes_when_regular_is_back(con):
    sql = "(SELECT code FROM games WHERE round {})"
    with con:
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG1' AND game IN "
                    + sql.format("IN (7, 8)"))
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG3' AND game IN "
                    + sql.format("NOT IN (7, 8, 9)"))
    data = load(con)

    def minutes(**statuses):
        changed = replace(data, statuses=statuses)
        return {p.player: p.minutes for p in project_round(changed, 10)}["AAAG3"]

    usual = View(data).covers("AAA")["AAAG3"].usual
    assert minutes() == pytest.approx(15 - 0.3 * (15 - usual))
    assert minutes(AAAG1="out") >= 15  # still covering
    reasons = {p.player: p.reasons for p in project_round(data, 10)}["AAAG3"]
    assert any("G1, AAA is back" in x for x in reasons)


def test_leaving_the_injury_report(con, monkeypatch):
    monkeypatch.setattr(injuries, "CLUBS", injuries.CLUBS | {"aaa": "AAA", "bbb": "BBB"})
    with con:
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE game IN (SELECT code FROM games "
                    "WHERE round IN (8, 9)) AND player IN ('AAAG1','AAAF1','AAAC1','AAAC2')")

    def entry(name, status, note="knee", club="AAA"):
        return injuries.Entry(club, name, status, note)

    stay = [entry(f"{x} {t}", "Ready", club=t) for t in ("CCC", "DDD")
            for x in ("G1", "G2", "G3", "F1", "F2", "F3")]
    first = [entry("G1 AAA", "Out"), entry("F1 AAA", "Uncertain"),
             entry("C1 AAA", "Uncertain", "DNP (coach's decision)"),
             entry("C2 AAA", "Out", "Parted ways with the club"),
             entry("G3 AAA", "Expected", "New signing", "BBB"), *stay]
    injuries.store(con, first)
    injuries.store(con, stay)
    with con:  # the test games are in 2099, the report came after the last of them
        con.execute("UPDATE cleared SET removed='2099-01-09T23:00:00Z'")
    data = load(con)
    # G3 played in the last round, so only the transfer is remembered.
    assert data.statuses == {"AAAG1": "doubt", "AAAF1": "back", "AAAC2": "out"}
    assert data.moved == {"AAAG3": "BBB"}
    page = TestClient(web.app, base_url="http://localhost").get("/players").text
    assert "No longer in the report" in page
    raw = "SELECT COUNT(*) FROM injury_history WHERE raw='Removed'"
    assert con.execute(raw).fetchone()[0] == 5
    injuries.store(con, stay)  # nothing new: the conclusion stays
    assert load(con).statuses == data.statuses
    injuries.store(con, [entry("G1 AAA", "Out"), *stay])
    assert load(con).statuses["AAAG1"] == "out"
    # The club plays again: whoever did not appear is no longer assumed to be returning.
    with con:
        con.execute("UPDATE cleared SET removed='2099-01-08T00:00:00Z'")
        con.execute("DELETE FROM player_lines WHERE player IN ('AAAF1','AAAC2') AND game IN "
                    "(SELECT code FROM games WHERE round IN (8, 9))")
    assert "AAAF1" not in load(con).statuses and load(con).statuses["AAAC2"] == "out"


def test_changed_page_is_not_read_as_recoveries(con):
    names = ("G1", "G2", "F1", "F2")
    injuries.store(con, [injuries.Entry("AAA", f"{x} AAA", "Out", "knee") for x in names])
    injuries.store(con, [injuries.Entry("AAA", "G1 AAA", "Out", "knee")])
    assert con.execute("SELECT COUNT(*) FROM cleared").fetchone()[0] == 0


def test_injury_report_is_frozen_before_the_round(con):
    with con:  # AAA plays in the first turn, the other game is a day later
        con.execute("UPDATE games SET utc='2099-01-11T19:00:00Z', local_date='2099-01-11' "
                    "WHERE round=10 AND home!='AAA'")
    add_game(con, 110, 11, "AAA", "BBB", played=False)
    with con:
        con.execute("UPDATE games SET utc='2099-01-15T19:00:00Z' WHERE round=11")
    data = load(con)
    first, second = data.round_games(10)

    def report(raw, now):
        with con:
            injuries._keep(con, data, [(f"{t}G1", t, "doubt", raw, "") for t in
                                       (first.home, second.home)], now)

    def kept(rnd):
        rows = con.execute("SELECT * FROM injury_history WHERE round=?", (rnd,))
        return {r["club"]: (r["turn"], r["raw"]) for r in rows}

    report("Uncertain", "2099-01-10T12:00:00Z")
    report("Game-time", "2099-01-10T18:40:00Z")
    frozen = {first.home: (1, "Game-time"), second.home: (2, "Game-time")}
    assert kept(10) == frozen
    report("Ready", "2099-01-11T12:00:00Z")  # between turns: already for the next round
    assert kept(10) == frozen and set(kept(11).values()) == {(1, "Ready")}


def test_new_coach_changes_role(con):
    sql = "(SELECT code FROM games WHERE round {})"
    with con:  # AAAG3 sits out until the new coach arrives in round 9, AAAG2 loses the place
        con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG3' AND game IN "
                    + sql.format("BETWEEN 5 AND 8"))
        con.execute("UPDATE player_lines SET secs=300, pir=2 WHERE player='AAAG2' AND game IN "
                    + sql.format("= 9"))
    assert impact.new_roles(View(load(con))) == []  # no coach names

    def coaches(old, new):
        with con:
            con.execute("DELETE FROM game_coaches")
            con.execute("INSERT INTO game_coaches SELECT game, team, CASE WHEN game IN "
                        + sql.format("= 9") + " THEN ? ELSE ? END FROM team_lines", (new, old))
        return {x.player: x for x in impact.new_roles(View(load(con)))}

    assert coaches("OLD, COACH", "OLD, COACH") == {}
    found = coaches("OLD, COACH", "NEW, COACH")
    assert set(found) == {"AAAG3", "AAAG2"}
    gained = found["AAAG3"]
    assert gained.up and (gained.round, gained.sat_out, gained.minutes) == (9, 4, [15])
    assert not found["AAAG2"].up
    out = replace(load(con), statuses={"AAAG2": "out"})
    assert [x.player for x in impact.new_roles(View(out))] == ["AAAG3"]
    page = TestClient(web.app, base_url="http://localhost").get("/").text
    assert "New coach, new role" in page
    with con:  # the head coach is back after one game: not a new coach
        con.execute("UPDATE game_coaches SET name='NEW, COACH' WHERE game IN "
                    + sql.format("= 5"))
    assert impact.new_roles(View(load(con))) == []


def test_older_box_does_not_bring_back_the_old_coach(con):
    box = add_game(con, 120, 12, "AAA", "BBB")
    old = add_game(con, 121, 11, "AAA", "CCC")
    box["local"]["coach"], old["local"]["coach"] = {"name": "NEW, COACH"}, {"name": "OLD, COACH"}
    store_box(con, 120, box)
    store_box(con, 121, old)
    name = "SELECT name FROM coaches WHERE team='AAA'"
    assert con.execute(name).fetchone()["name"] == "NEW, COACH"


def test_every_prediction_is_saved_before_the_round_and_graded_after(con, monkeypatch):
    with con:  # AAAG3 has a first good game in round 9
        con.execute("UPDATE player_lines SET pir=20 WHERE player='AAAG3' AND game IN "
                    "(SELECT code FROM games WHERE round=9)")
        con.executemany("INSERT OR REPLACE INTO fantasy (player, price, price_round) "
                        "VALUES (?,?,?)", [(p, 5.0, 9) for p in load(con).names])
    for rnd in (11, 12):
        for i, (a, b) in enumerate(PAIRS[rnd % 3]):
            add_game(con, 10 * rnd + i, rnd, TEAMS[a], TEAMS[b], played=False)
    data = load(con)
    service.snapshot(con, 10, project_round(data, 10))
    service.snapshot_advice(con)
    saved = {(r["kind"], r["key"]): json.loads(r["data"])
             for r in con.execute("SELECT * FROM calls WHERE round=10")}
    assert ("streak", "AAAG3") in saved and ("price", "AAAG3") in saved
    before = [tuple(r) for r in con.execute("SELECT * FROM calls ORDER BY kind, key")]
    calls.save(con, data, 10, "2100-01-01T00:00:00Z", "later")  # the round has started
    assert before == [tuple(r) for r in con.execute("SELECT * FROM calls ORDER BY kind, key")]
    assert calls.graded(con, data)[0] == []

    for i, (a, b) in enumerate(PAIRS[1]):
        add_game(con, 100 + i, 10, TEAMS[a], TEAMS[b], absent=("AAAG3",))
    results, waiting = calls.graded(con, load(con))
    got = {(r.kind, r.name): r for r in results}
    assert got["price", "G3, AAA"].actual == pytest.approx(-0.1)  # did not play
    assert got["points", "G3, AAA"].actual == 0 and waiting["price3"] > 0
    assert len([r for r in results if r.kind == "win"]) == 2
    assert not [r for r in results if r.kind == "streak"]  # needs three games
    client = TestClient(web.app, base_url="http://localhost")
    assert "too early" in client.get("/predictions").text
    assert "Biggest misses" in client.get("/predictions?rnd=10").text
    assert client.get("/predictions?rnd=3").status_code == 404
    service.save_reports(con)
    assert "Player points: n=" in service.review(con)

    for rnd in (11, 12):
        for i, (a, b) in enumerate(PAIRS[rnd % 3]):
            add_game(con, 10 * rnd + i, rnd, TEAMS[a], TEAMS[b])
    with con:
        con.execute("UPDATE player_lines SET pir=20 WHERE player='AAAG3' AND game>=110")
    streak = [r for r in calls.graded(con, load(con))[0] if r.kind == "streak"]
    assert [r.actual for r in streak if r.name == "G3, AAA"] == [1.0]


def test_conclusion_needs_enough_rounds_and_a_clear_difference():
    def total(rounds, actual):
        group = [calls.Result("minutes", r, "x", 20.0, actual + (i % 3 - 1) + r % 2, True, "")
                 for r in range(rounds) for i in range(12)]
        return next(t for t in calls.summary(group) if t.kind == "minutes")

    assert total(3, 10.0).verdict == "too early"
    assert total(8, 10.0).verdict == "we expect too much"
    assert total(8, 19.5).verdict == "as expected"
    assert total(8, 30.0).verdict == "we expect too little"


def test_traits_of_good_picks_are_marked_and_followed(con):
    projections = project_round(load(con), 10)
    chosen = pick(projections)
    assert chosen
    lucky = chosen[0]
    lucky.signals.append("rebounder")
    assert set(upside(lucky)) >= {"boards"}
    service.snapshot(con, 10, projections)
    for i, (a, b) in enumerate(PAIRS[1]):
        add_game(con, 100 + i, 10, TEAMS[a], TEAMS[b])
    totals = {t.kind: t for t in calls.summary(*calls.graded(con, load(con)))}
    assert (totals["boards"].n, totals["boards"].results[0].name) == (1, lucky.name)
    assert totals["boards"].verdict == "too early"
    group = [calls.Result("boards", r, "x", 10.0, 14.0 + i % 2, True, "")
             for r in range(6) for i in range(5)]
    assert calls.summary(group)[list(calls.KINDS).index("boards")].verdict == "worth more weight"
    page = TestClient(web.app, base_url="http://localhost").get("/predictions").text
    assert "What good picks share" in page


def test_only_a_fresh_absence_gives_extra_upside(con):
    def fresh(first, status=None):
        with con:
            con.execute("UPDATE player_lines SET secs=1500, pir=12 WHERE player='AAAG2'")
            con.execute("UPDATE player_lines SET secs=0, pir=0 WHERE player='AAAG2' AND game IN "
                        "(SELECT code FROM games WHERE round>=?)", (first,))
            con.execute("DELETE FROM status")
            if status:
                con.execute("INSERT INTO status VALUES ('AAAG2',?,'','')", (status,))
        p = next(p for p in project_round(load(con), 10) if p.player == "AAAG3")
        return bool(p.openings), "opening" in upside(p)

    assert fresh(9) == (True, True)
    assert fresh(10, "out") == (True, True)
    assert fresh(6) == (True, False)
    assert fresh(10, "doubt") == (True, False)  # may still play


def test_top_projections_need_no_signal_but_a_sure_place(con):
    projections = project_round(load(con), 10)
    first = max((p for p in projections if p.pos == "Guard"), key=lambda p: p.expected)
    first.signals, first.average = [], first.fantasy + 5
    assert first in top(projections) and first not in pick(projections)
    keys = Counter((p.turn, p.pos) for p in top(projections))
    assert max(keys.values()) <= 3
    first.status = "doubt"
    assert first not in top(projections)
    first.status, first.play = "", 0.5
    assert first not in top(projections)
    service.snapshot(con, 10, project_round(load(con), 10))
    service.snapshot_advice(con)
    assert con.execute("SELECT COUNT(*) FROM calls WHERE kind='top'").fetchone()[0]
    assert "Top projections" in TestClient(web.app, base_url="http://localhost").get("/").text
