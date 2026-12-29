"""Command line: ``elf sync | picks | report | backtest | tune | import | run | serve``."""

import argparse
import logging
import os
import sys
from dataclasses import asdict
from pathlib import Path

from . import auth, backtest, captain, coach, service
from .db import connect
from .model import View, hidden_aces, load, pick
from .sync import sync


def _load_env() -> None:
    """Load ``.env`` from the project root without overriding existing variables."""
    path = Path(__file__).resolve().parent.parent / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _print_backtest(r: dict) -> None:
    print(f"Sample: {r['n']} games, rounds {r['rounds'][0]['round']}–{r['rounds'][-1]['round']}")
    print(f"MAE   model {r['mae_model']:.3f}   L5 {r['mae_l5']:.3f}   L10 {r['mae_l10']:.3f}   "
          f"season {r['mae_season']:.3f}")
    print(f"RMSE  model {r['rmse_model']:.3f}   L5 {r['rmse_l5']:.3f}   L10 {r['rmse_l10']:.3f}")
    print(f"Model advantage in MAE, 95% interval: {r['gain_low']:+.3f} to {r['gain_high']:+.3f}")
    print(f"Bias {r['bias']:+.2f}, within the floor–ceiling range {r['coverage']:.0%} (target 80%)")
    print(f"Broke out: picks {r['hit_picked']:.0%} (n={r['picked']}), others {r['hit_rest']:.0%}")
    print(f"Points versus own average: picks {r['gain_picked']:+.2f}, "
          f"others {r['gain_rest']:+.2f}")
    h = r["hidden"]
    print(f"Hidden aces, 15+: {h['aces']['rate']:.1%} (n={h['aces']['n']}), with an opening "
          f"{h['opening']['rate']:.1%} (n={h['opening']['n']}), "
          f"other small roles {h['rest']['rate']:.1%} (n={h['rest']['n']})")
    for name, s in r["signals"].items():
        print(f"  signal {name:8} n={s['n']:4} broke out {s['hit']:.0%}, average {s['gain']:+.2f}")


def main() -> int:
    """Entry point."""
    _load_env()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="elf", description="EuroLeague Fantasy analysis")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync", help="fetch new games")
    sub.add_parser("picks", help="picks for the next round")
    p = sub.add_parser("report", help="round report")
    p.add_argument("round", type=int, nargs="?")
    sub.add_parser("review", help="all saved rounds, for discussing changes to the algorithm")
    sub.add_parser("backtest", help="check the model on past rounds")
    p = sub.add_parser("tune", help="look for better parameters")
    p.add_argument("--apply", action="store_true", help="save them if they are better on the check")
    p = sub.add_parser("import", help="import a fantasy CSV")
    p.add_argument("file", type=Path)
    p = sub.add_parser("import-dataset", help="positions and prices from a local dataset copy")
    p.add_argument("folder", type=Path)
    p = sub.add_parser("factor", help="defense factors, e.g. factor ASV Center")
    p.add_argument("team")
    p.add_argument("pos", choices=["Guard", "Forward", "Center"])
    sub.add_parser("run", help="for cron: sync, save picks, Telegram")
    p = sub.add_parser("serve", help="web on http://127.0.0.1:8000")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--bind", default="127.0.0.1", help="0.0.0.0 only behind an HTTPS proxy")
    a = ap.parse_args()

    if a.cmd == "serve":
        import uvicorn

        if a.bind != "127.0.0.1" and not os.environ.get("ELF_HOST"):
            ap.error("--bind requires ELF_HOST and ELF_PASSWORD")
        auth.check_config()
        uvicorn.run("elf.web:app", host=a.bind, port=a.port, log_level="warning")
        return 0

    con = connect()
    if a.cmd in ("sync", "run"):
        r = sync(con)
        print(f"Games fetched: {r.fetched}, errors: {len(r.errors)}")
        _, rnd, projections = service.current(con)
        if rnd:
            service.snapshot(con, rnd, projections)
        service.snapshot_advice(con)
        saved = service.save_reports(con)
        if saved:
            print("Saved reports for rounds:", *saved)
        if a.cmd == "run":
            print("Sent:", ", ".join(service.notify(con)) or "nothing")
        return 1 if r.errors else 0
    if a.cmd == "picks":
        data, rnd, projections = service.current(con)
        text = service.picks_message(rnd or 0, pick(projections), hidden_aces(projections))
        print(text if rnd else "No upcoming round.")
        target = service.trade_round(data)
        if target:
            print(f"\nTrades before round {target}" + service.advice_message(con, data, target))
        print("\n" + service.lineup_message(con, data))
        return 0
    if a.cmd == "review":
        print(service.review(con))
        return 0
    if a.cmd == "import-dataset":
        r = service.import_dataset(con, a.folder)
        print(f"Snapshot {r['taken']} UTC, prices after round {r['round']}")
        print(f"Players: {r['players']}, coaches: {r['coaches']}")
        print(f"New position ({len(r['changed'])}): {'; '.join(r['changed'])}")
        print(f"No price ({len(r['unpriced'])}): {'; '.join(r['unpriced'])}")
        print(f"Played but not in the dataset ({len(r['missing'])}): {'; '.join(r['missing'])}")
        return 0
    if a.cmd == "import":
        count, problems = service.import_csv(con, a.file.read_text(encoding="utf-8"))
        print(f"Imported: {count}", *problems, sep="\n")
        return 1 if problems else 0

    data = load(con)
    if not data.finished_rounds():
        print("The database is empty, run this first: elf sync")
        return 1
    if a.cmd == "report":
        print(service.report_message(service.report(con, data,
                                                    a.round or max(data.finished_rounds()))))
    elif a.cmd == "factor":
        view = View(data)
        print("L3 {:.2f}  L5 {:.2f}  season {:.2f}".format(
            *(view.defense_factor(a.team, a.pos, n) for n in (3, 5, 0))))
    elif a.cmd == "backtest":
        r = backtest.run(data, service.get_params(con))
        _print_backtest(r)
        c = coach.backtest(data, [x["round"] for x in r["rounds"]])
        k = captain.backtest(data, [x["round"] for x in r["rounds"]])
        print(f"Captain, points before doubling: plan {k['plan']:.1f}, best projection "
              f"{k['projection']:.1f}, best average {k['average']:.1f}")
        print(f"Coach, points per round: model {c['model']:.1f}, best team {c['best_team']:.1f}, "
              f"home vs weakest {c['weak_opp']:.1f}, average of all {c['all']:.1f}")
    elif a.cmd == "tune":
        r = backtest.tune(data, service.get_params(con))
        print(f"Chosen on rounds {r['train_rounds']}, checked on {r['valid_rounds']}")
        print(f"RMSE on the check: current {r['valid_current']:.4f}, new {r['valid_best']:.4f}")
        print(asdict(r["best"]))
        if a.apply and r["accept"]:
            service.save_params(con, r["best"])
            print("Saved.")
        else:
            print("The proposal is better, save it with --apply." if r["accept"] else "No change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
