# Algorithm log

Rules for changes:

1. Before discussing, run `elf review` (actual performance) and `elf backtest` (whole season).
2. One round is about 25 picks, too few for a conclusion. We change what repeats over several rounds.
3. A change must also be better on rounds that were not used to choose it.
4. With every change, bump `MODEL_VERSION` in `elf/model.py` and add an entry here.

## Top projections on Picks (30 Dec 2026)

- Picks asks for a projection above the player's own average, so the highest projections could be
  missing (round 20: Maledon 20.4 and Bryant 17.4). A separate list now shows the three highest per
  position and turn with a sure place. Projections are unchanged; the list is graded on Predictions.

## Extra upside: a mark on Picks, no added points (30 Dec 2026)

- 27 traits compared among recommended players in both seasons. Beating the projection on Picks:
  rebounder against weak rebounding +2.5 and +2.0 (18 and 43 picks), a teammate out for 1-2 games
  +2.4 and +0.6 (31 and 96; after 3-6 games only +0.8 and -0.1). A clear favourite had no edge on Picks this season (+0.2, others +0.5), so it is
  followed but not marked.
- Extra weight learned on one season and tested on the other did not reliably bring more points in
  the ten best recommendations: win chance +0.04 and -0.49, rebounders +0.26 and 0.00, the four best
  traits +0.31 and -0.88. Correcting single players does not work either: misses do not repeat.
- Predictions follows these traits from now on. One gets weight only after it holds on new rounds.

## Every prediction is recorded and graded (30 Dec 2026)

- New page Predictions and table `calls`, from round 21. Rule: nothing is predicted without being
  recorded before the round and compared with the result after it.
- "May keep going" on Picks: 1127 first good games (10+ points, 5+ above average) in two seasons.
  About 30% continue (2 of the next 3 games 3+ above average). The only useful sign is a projection
  2+ points above the earlier average: 41% and 45%, versus 25% and 27%. More minutes, more shots,
  threes, a new starting place, an absent teammate or the schedule say almost nothing. The limit of 2
  was chosen on these same seasons, so the grades from round 21 are its first real test.
- Replay of rounds 8-19, each from data before it: points of the picks 10.4 expected, 10.1 actual;
  minutes 18.2 and 18.3; 78% within the 80% range; coaches 9.2 and 10.0. To watch: almost certain
  players appeared in 93% instead of 99% (the replay has no old injury reports) and favourites won
  57% instead of 67% (120 games, within luck). Prices, trades and teams cannot be replayed, because
  old prices are not known.

## New coach, new role: a note on Picks (30 Dec 2026)

- 14 coaching changes in two seasons. Giving less weight to games under the old coach did not help
  the projections: RMSE 7.66 to 7.71 this season with a weight of 0.4, and 8.39 both ways last season.
- What does last is a change seen in the coach's first game. Of 26 players who got 8+ more minutes
  than in the five games before, 77% kept at least half of the gain in the next game, versus 54%
  after the same jump without a new coach. Of 11 who lost 8+ minutes, 82% stayed down (40-45%).
- They played 19 and 18 minutes in the next game, projected 15 and 16. Points were above the
  projection this season (10.5 and 6.7, 9 players) but not last season (7.6 and 8.0, 17 players), so
  it is a note, not a correction. Check again when there are more changes.

## Injury reports are kept for every round (30 Dec 2026)

- One report per round, frozen before the first game, with the original label and the turn in which
  the club plays. That is what is known when picking a team.
- To do after a few rounds: measure how often players with each label really play, by turn and by
  days of rest, and replace the assumed 50%.
- First look without reports, at rotation players (14+ minutes) who had missed the last 1-3 games:
  turn 1, 2 and 3 gave 42%, 32% and 52% this season and 41%, 40% and 47% last season. Days since the
  club's last game say more: 31% after 2-3 days, 37% after 4-6, 48% after 7 or more this season;
  32%, 41%, 42% (7-8 days) and 57% (9 or more) last season.

## v1.6 (30 Dec 2026)

- A stand-in whose minutes came while a regular at the same position was out goes 30% of the way
  back to the usual minutes once the regular has returned. 30% was the best value in each season
  separately.
- For these players RMSE went from 7.10 to 7.03 this season (143 cases) and from 6.99 to 6.89 last
  season (435). They were projected 0.8-1.0 points too high, now within 0.1. Over everyone the gain
  is small (7.535 to 7.532 and 7.499 to 7.494), and the 95% interval for both seasons together
  still touches zero, so keep watching it.
- Players who disappear from the injury report are now recognized: "Out" becomes doubtful, other
  injuries become returning, until the club's next game. Someone who left the club stays out, and a
  coach's decision changes nothing. How often such players really play is not known yet, because
  past reports were not kept. Removals are now saved in injury_history to measure it.
- Fixed: a transfer mentioned only in the report was forgotten once the player was removed from it.

## Notes without a change to the model (29 Dec 2026)

- New note: minutes that came while a regular at the same position was out. When the regular was
  back, the stand-in played less than projected: 14.6 minutes instead of 18.1 this season (143
  cases) and 15.4 instead of 18.5 last season (435), and scored 1.0 and 0.8 points less than
  expected. Other players were also below the projected minutes, but by 1.7 and 2.0. A candidate
  for the next version.
- New page Key players: team share, PIR lost without the player, and stand-ins.
- Tried and rejected as a correction: team share, alone or with the opponent's defense or the win
  chance. At an equal projection a higher share gave -0.1 +/- 0.7 and +0.3 +/- 0.4 points. A
  correction for the defense, fitted on one season, made the error in the other slightly worse.
  Being a favourite helped players with a big share last season (+0.31 points per 10% of win
  chance), but this season the effect is smaller and uncertain (+0.11).
- Also rejected: adjusting a team's strength for its absent key players. Teams without one were
  weaker than expected last season and stronger this season.

## v1.5 (29 Dec 2026)

- Every projection now has a chance of playing, and the points shown and used for the team, trades,
  captain, lineup and simulation are multiplied by it. Before, a player the coach rarely uses was
  projected as if certain to play.
- The chance follows the latest games (half-life of 1 game) with a little of the season share. It
  doubles in odds when a regular at the same position is newly out: players used in 50-70% of games
  then appeared in 76% (this season) and 72% (last season), versus 59% and 61% otherwise.
- A doubtful player gets half of the role held before the injury, a returning one the whole role.
  Marking a player as "playing" sets the chance to 100%.
- Checked on all projected players, with 0 points for those who did not appear. RMSE 7.607 to 7.534
  this season and 7.593 to 7.499 last season; the change in squared error is below zero in both
  (95%: -1.63 to -0.67 and -1.76 to -1.06). Projections were 0.7 points too high on average, now 0.2.
  The formula was chosen on these same two seasons, so next rounds are the real test.
- A regular (20+ minutes) who is back in the team counts as certain: they played the next game in
  92-95% of cases, no less than the others. Players with few minutes get a lower chance, because
  even after appearing in the last game only about 61% of those under 10 minutes did so again.
- Hidden aces ordered by potential times this chance: 15+ points in 17.3% instead of 13.7% of cases
  this season and 13.1% instead of 9.3% last season.
- No real change: picks (40.9% and 35.0% broke out), the ideal team (149 points instead of 148).
- Tried and rejected: the same chance in the price forecast. The top 5 cheap players gained 0.14
  instead of 0.18, so it keeps its own, slower share of games played.

## Tools built on v1.4 (29 Dec 2026), projections unchanged

- Ideal team: the search was compared with the exact solution for budgets 60 to 120 and was at most
  0.7 points worse. In rounds 6-19, with reconstructed prices and 110 credits, the built teams scored
  148 points on average (159 expected), versus 101 for random teams of similar cost. The lineup was
  fixed before the round and current coach prices were used.
- Simulation: checked on 56,000 random pairs against pairs in rounds 6-19. When it gave one pair 67%,
  that pair scored more in 66% of cases; the other levels are within 2 points as well.
- Tried and rejected: a bonus for forwards when a center is out. They scored +0.2 (±1.5) above the
  projection this season and +0.4 (±1.2) last season, which is indistinguishable from zero.

## v1.4 (29 Dec 2026, from round 21)

Reviewed on last season too (2025-26, rounds 6-38, 6,204 player games the model had never seen; 129
of 351 positions there are estimated).

- Removed: the bench penalty from v1.3. It did not repeat last season (+0.19 instead of -0.60).
  Taking 0.4 points off everybody lowers MAE just as much as v1.3 did, so that gain was not skill.
  Compare versions by RMSE.
- Kept: -1.3 after a missed game (-0.9 this season, -1.4 last season).
- Added: home +0.4, away -0.4 points. The gap was +0.5 this season and +1.0 last season.
- Defense by position counts half (weight 0.5 instead of 1).
- Together: mean squared error of fantasy points -0.52 last season (95% -0.70 to -0.32), -0.09 this
  season (-0.52 to +0.33). Chosen after looking at both, so rounds from 21 on are the real test.
- Price risers: the old chance ignored rounding to 0.1, sitting out and that a typical game is below
  the average one. The top 10 showed 68% where 50% rose. Now: shown 32%, actual 33% over all players.
- Price risers follow 3 rounds and weigh the projection by how often the player appears. Buying the
  top 5 up to 6 credits: 40% gained 0.3+ and 38% lost value, versus 20% and 53% of all cheap players
  (60 cases, prices before round 11 are reconstructed).
- Big game alert (`risers.breakouts`): up to 6 credits, average under 8, then 20+ minutes and 12+
  points. Bought right after it, 56% gained 0.3+ in 3 rounds this season (18 cases) and 35% last
  season (85, simulated prices), versus 19% and 20%. The thresholds were chosen on these rounds. It
  is an alert only, projections and picks do not use it. "Shoots a lot" (9+ shots per 30 minutes) is
  a label to follow from round 21.
- The alert notes the next three opponents: hard is a win chance under 30% or a tough defense away,
  good is a soft defense (8%+) at home or as favourite. A note only: after a big game the next one
  brought 7.1 points in good and 8.7 in hard matchups this season, 8.3 and 8.9 last season. For all
  small players it is 6.7 versus 5.8 and 6.2 versus 5.8.
- Tried for cheap players without a clear gain: last 3 or 5 games, minutes and shot trends, a recent
  start, a team-mate out, weak defences ahead, last price move, PIR per minute.
- The backtest also shows the season average and picks that did not play.
- The last injury report before every turn is kept (`injury_history`).
- Open: picks are not better than "most above own average" last season (35% vs 38%); this season
  41% vs 40%. The rule stays until more rounds are in.

## v1.3 (29 Dec 2026, never used for a round)

- Small penalties in fantasy points: usual bench player (started 20% of games or less) -0.5, missed
  the team's last game -1.3. Found by testing 30 signals against the projection on rounds 8-19.
- Rejected: +0.5 for a regular starter. It did not reduce the error (5.803 vs 5.802) and lowered the
  picks that broke out from 41% to 39% and captain points from 23.6 to 23.0.
- Result on rounds 6-19 against v1.2: PIR MAE 5.780 vs 5.802, picks that broke out 40.9% both,
  captain 23.8 vs 23.6. Price rises among the top 10: 52% vs 54% (90 cases). All within chance, and
  the corrections were chosen on these same rounds.
- Tracked only, no effect on projections or picks: "rebounder" (7+ rebounds per 30 against one of the
  five weakest rebounding teams, +2.1 points on 79 cases) and "cold3" (mostly shoots threes, last 3
  games 10+ points below own season, -1.1 on 192 cases). With 30 tests some will look good by chance.
- No effect: streaks, last result, rest, road trips, foul trouble, shot volume trends.
- Price estimate: a player who sits out while the club plays loses 0.1, never below 4.0. Over nine
  rounds from real prices the mean error fell from 0.16 to 0.035, with all 296 within 0.2.
- Price risers page. Price change is about (points - 1.1 * price) / 25: on real prices for rounds
  11-19 the error was within 0.1 in 81% of cases and the direction right in 98%.

## v1.2 (29 Dec 2026, before round 20)

- Fantasy positions instead of API positions (they also change the defense factors) and real prices,
  which enables the "cheap" signal and the trade package. Prices were captured on 27 Dec, after
  round 19.
- The backtest does not see today's prices, so the "cheap" signal cannot be judged there. It is
  tracked from round 20.
- Captain: a plan by turn. The T1 captain is kept if they score at least what is expected from the
  next one. On 2,800 random teams (rounds 6-19): plan 20.4, best projection 18.2, best average 17.7
  points before doubling.

- Lineup between turns: a starter is replaced when they scored less than the replacement is expected
  to. On 350 random teams (rounds 6-19) this brings 123.6 points without the coach, versus 114.5 for
  the best lineup by projection left unchanged. Better in all 14 rounds. The test knows who did not
  play only after the turn, as in the game.

- Trends page (not used in projections). Rounds 8-19, attack and defense both at 1.10 or more: the
  position scored 33% above the league average (84 cases, 77% above), but only 7% above that team's
  own average.

## v1.1 (29 Dec 2026, before round 20)

- Heirs get 25% of an absent player's minutes, not 100%. Checked on real absences from the box
  scores: 100% predicted about +10 minutes where the actual gain was +3. With 25% the minutes error
  is the smallest both in rounds 6-13 (4.61) and 14-19 (4.44), versus 5.21 and 5.40.
- The "role" signal after that: 44% (6-13) and 55% (14-19) broke out, but on only 45 player games.
- Caveat: the check knows who did not play, which is not always known before a game.

## v1.0 (29 Dec 2026)

- Projection: PIR per minute × expected minutes × defense per 100 possessions × pace, then the win
  bonus.
- Minutes from a longer period (half-life of 8 games, roughly L10). MAE 5.81, versus 5.83 with a
  shorter one.
- A pick needs a matchup, a new role or a low price, and a projection above the player's own average.
- Hidden aces: average up to 15 min and PIR per minute in the top third. In the backtest 13.7% scored
  15+ points, versus 5.3% of other small-role players.
- Injuries and transfers from the BasketNews report.
- Coach: expected points from the distribution of the point difference. The top choice in rounds 6-19
  brings about 10 points per round, the average coach 3.3.
- Trades: the package that raises the team's expected points the most over the next three rounds
  (weights 1, 0.5, 0.25), within the budget and with at most 6 players from one club. A trade must
  bring at least 1 point per round.

Tried and rejected:

- Trend of minutes and output in the projection: does not reduce the error.
- Rising minutes as a stand-alone pick criterion: +0.10 points, practically nothing.
- Individual home/away patterns: they do not repeat (r = 0.05). The general effect is +0.8 PIR.

To check once more rounds are in:

- Whether the "role" signal keeps its edge on the saved picks too.
- Whether an opening helps hidden aces.
- A small home-court bonus in the projection.
- The home coach against the weakest visitor: 15.0 points per round in the backtest, but on 14 rounds
  and chosen after the fact. Tracked as a comparison on the Coaches page.
- Whether the suggested trades really bring more than the players they replaced.

Before next season: game codes repeat from season to season, so a new season needs its own database
(`ELF_DB`) and a change of `SEASON` in `elf/sync.py`. Keep the 2026/27 database for tuning the model.
