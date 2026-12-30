# EuroLeague Fantasy

A local service that suggests players before every round and explains why. The data lives in a SQLite
database (`data/elf.db`), and only new games are downloaded from the EuroLeague API. The maths is
described in [SPEC.md](SPEC.md).

## Running

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/elf serve          # http://127.0.0.1:8000
```

While running, the service refreshes itself every 3 hours, 20 minutes before games and after they end. Filling the
database for the first time takes about half a minute.

## Before every round

1. On **Players and injuries** check the report and correct what is wrong (your entry takes priority).
2. On **Picks** see the suggestions by turn. Doubtful players show both variants. Points already
   include the chance that the coach uses the player at all, shown in the "Plays" column.
3. **Hidden aces** lists players averaging up to 15 minutes with a high PIR per minute.
4. On **Team** put your ten players on the court: search by name, or filter by club, position, turn
   and what you can afford. Credits left follow every change. Choose the coach there too.
   - **Trades** suggests the best package for the trades you have (1 to 4, or a wildcard), players and
     coach together, and shows what each extra trade adds. "I made these trades" saves the new team.
   - **Ideal team** builds the best team from zero for any budget, or with no budget limit.
   - **Simulation** plays the round 1500 times with two versions of your team, for example when you
     cannot decide between two pairs of players.
5. **Captain** gives a plan by turn: who starts, and below how many points to switch to another.
6. Between turns open **Lineup**: who to bring on, who goes to the bench and whether to change the
   captain. If your real lineup differs from the advice, enter it there.
7. After the round open **Round report**.

Picks are saved on every refresh and status change, and frozen once the game starts.

**Trends** shows, for every team, what it scores and allows by position and how coaches do with and
against it, with double signals for the next round. It is for reading only and does not change the
projections.

**Key players** shows how much each team depends on a player and who gets the minutes without them.
A note on **Picks**, **Hidden aces** and **Price risers** says when someone's minutes came while a
regular at the same position was out, and whether that regular is back. The page is
for reading only; once the regular is back, the projection takes off part of those minutes.

**Picks** starts with **Top projections** (the players to rely on, three per position and turn), followed
by the picks that may beat their own average.

**Picks** also lists players whose minutes changed in the first game under a new coach. The coach of
every game comes from the official box score.

A player who disappears from the injury report counts as returning (doubtful if they were still
"Out") until the club's next game, and a transfer it mentioned is remembered. **Players and
injuries** shows who that is; your own choice of status always takes priority.

The injury report is frozen before the first game of every round (table `injury_history`), with the turn
in which each club plays. After a few rounds we can measure how often players with each status really
play in the first, second and third turn.

**Price risers** lists players whose price is likely to go up over the next three rounds, with a separate
list of cheap ones, an alert (also on **Picks** and Telegram) when a quiet cheap player has a big
game, and shows which of your own are likely to lose value.

## Tracking and changing the algorithm

Every prediction is written to the database before the round starts (tables `predictions`, `advice` and
`calls`) and graded after it: points, minutes, ranges, chance of playing, favourites, captain, coach,
trades, prices, streaks, new roles, stand-ins, missing key players and whole teams. **Predictions** shows
expected versus actual for each type, with a conclusion only after at least 4 rounds and enough cases.
A new kind of prediction must be added to `elf/calls.py` too. The Simulation page is not recorded.

When a round finishes, the next refresh permanently writes a report to the database: every pick with
a verdict (good, solid, bad), hidden aces, missed breakouts and the algorithm version. For a round to
be graded, the service or `elf run` must run at least once **before** the round and once **after** it.

Changes to the algorithm and the reasons are in [ALGORITHM_LOG.md](ALGORITHM_LOG.md).

## Your own price history

The **Prices** page goes club by club: correct only what differs from the app and confirm. Every
confirmation is stored with its round, and the whole history can be downloaded as a CSV.

## Server

Instructions for Google Cloud are in [DEPLOY.md](DEPLOY.md), together with private access from a phone. The public address only works with a
password.

## Injuries

Statuses are read from the BasketNews report on every refresh, at most once every half hour. It also
shows who has changed clubs. If the page changes or is unavailable, the previous report stays.

## Fantasy prices and positions

Download `fantasy.csv` from the Players page, fill it in and import it (`player,team,position,price`).
After every round the price is estimated with the formula `(points − 1.1 × price) / 25`; correct it
when it drifts from the app.

The initial positions and prices (players and coaches) were imported once from the public dataset
[straledev/euroleague-fantasy-data](https://github.com/straledev/euroleague-fantasy-data), a copy of
which is in `data/external/straledev`:

```bash
.venv/bin/elf import-dataset data/external/straledev/2026-27
```

Importing again also overwrites manually entered prices. There is no automatic refresh: the dataset
depends on someone else's account in the game, and the game's terms (section 7) restrict the use of
their databases. Statistics still come only from the EuroLeague API, because the dataset does not
contain later corrections.

## Commands

| Command | What it does |
|---|---|
| `elf sync` | fetches new games and saves the picks |
| `elf picks` | picks in the terminal |
| `elf report [round]` | short round report |
| `elf review` | all saved rounds, verdicts and notes, for discussing changes |
| `elf backtest` | comparison with the average PIR of the last 5 and 10 |
| `elf tune [--apply]` | looks for better parameters; saves them only if better on newer rounds |
| `elf import file.csv` | imports prices and positions |
| `elf factor ASV Center` | defense factors L3 / L5 / season |
| `elf run` | for cron: sync, picks, and Telegram when something changes |

## Telegram and cron

Put `ELF_TELEGRAM_TOKEN=...` and `ELF_TELEGRAM_CHAT=...` in `.env`, then add to `crontab -e`:

```cron
0 */3 * * * cd /path/to/project && .venv/bin/elf run >> data/cron.log 2>&1
```

## Checks

```bash
.venv/bin/pytest && .venv/bin/ruff check elf tests
```
