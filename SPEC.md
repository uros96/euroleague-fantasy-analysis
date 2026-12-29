# EuroLeague Fantasy: alat za pronalaženje pickova

## 1. Cilj
Pre svakog kola pronaći igrače koji mogu da iskoče, i za svakog prikazati **razlog**. Najvažniji su timski trendovi po poziciji (npr. centri protiv ASVEL-a, bekovi protiv Pariza) i nove uloge posle povreda. Projekcija promene cene nije obavezna.

## 2. Polazna tačka
Postoji `el_trendovi.py` (Python 3, samo standardna biblioteka). Testiran je samo na izmišljenim podacima, **nikad na živom API-ju**. Prvo ga pokreni i popravi šta pukne, pa ga proširuj.

Ima: povlačenje i keš box score-ova, faktore L3/L5/sezona, `trendovi.csv`, predloge za sledeće kolo, T1/T2 redosled, `fantasy.csv`, `out.txt`, preraspodelu minuta.

Nema: tempo u projekciji, "upitan" status, automatske signale povreda, pod i pouzdanost, obaveštenja, backtest, optimizator.

## 3. Pravila igre
- Fantasy poeni = PIR; u slučaju pobede tima PIR × 1.1 (13 → 14.3).
- Budžet 100 kredita: 4 beka, 4 krila, 2 centra, 1 trener.
- Startna petorka, šesti igrač i trener nose 100%, klupa 50%.
- Kolo ima turnove (T1, T2). Između njih se menjaju formacija, kapiten i ko je na terenu. U startnu petorku ili na mesto šestog ulazi samo igrač koji još nije igrao.
- **Proveriti u aplikaciji:** množilac kapitena (izvori kažu 1.5 ili 2), broj izmena po kolu (verovatno 4), rok za izmene.
- Formula cene, samo za referencu: `promena = (fantasy poeni − 1.1 × cena) / 25`, na jednu decimalu.

## 4. Podaci
**EuroLeague javni API** (`https://api-live.euroleague.net`, sezona `E2026`):
- `/v2/competitions/E/seasons/E2026/games`: `gameCode`, `round`, `played`, `utcDate`, `local`/`road` sa `club.code` i `score`
- `/v3/competitions/E/seasons/E2026/games/{gameCode}/stats`: po strani `players[]` i `total`
  - igrač: `player.person.name`, `player.positionName` (Guard/Forward/Center), `stats.valuation` (PIR), `stats.timePlayed` (sekunde)
  - tim: `total.timePlayed` (2400 = 40 min), `fieldGoalsAttemptedTotal`, `offensiveRebounds`, `turnovers`, `freeThrowsAttempted`

**Fantasy pozicije i cene:** razlikuju se od API-ja. Ručni CSV `igrac,tim,pozicija,cena`; fantasy pozicija ima prednost. Automatsko povlačenje tek posle provere uslova korišćenja.

**Povrede:** ručno (`out.txt`). RotoWire se **ne skrejpuje**, jer to njihovi uslovi zabranjuju.

## 5. Računica
**Faktor odbrane** (tim D, pozicija P, poslednjih N utakmica):
`zbir PIR-a koji je D primio od P / zbir proseka tih protivnika na P iz njihovih ostalih utakmica`
- Sve se svodi na 40 minuta. N = 3, 5, cela sezona.
- 1.20 znači 20% više od očekivanog.
- Za mali uzorak probati: `1 + (faktor − 1) × n / (n + 8)`.

**Tempo:**
- posedi = `FGA − OREB + TOV + 0.44 × FTA`, na 40 minuta
- očekivani tempo = `pace A × pace B / prosek lige`
- Ako se tempo uključuje u projekciju, odbranu računati **po 100 poseda**, da se ne broji dvaput.

**Projekcija:**
`PIR po minutu × očekivani minuti × faktor odbrane × faktor tempa`, pa × 1.1 za pobedu.
Prikazati i raspon (pod i plafon) i pouzdanost.

## 6. Signali i prikaz
1. **Matchup:** prikazati kad je L5 ≥ 1.10 i sezona ≥ 1.05.
2. **Nova uloga:** igrač je van tima; njegove minute dobijaju saigrači (prvo iz istorije utakmica bez njega, inače po poziciji; najviše 30 po igraču).
3. **Jeftin adut:** niska cena, minutaža raste, dobar matchup.
4. **T1:** prednost visokom plafonu, jer postoji zamena.
5. **T2:** prednost sigurnom podu.
6. Povratak povređenog: upozorenje saigračima kojima padaju minuti.

Primer:
> Centar B, 5.0 cr, T1
> Zašto: centar A povređen; protivnik slabo brani centre; brz meč
> Projekcija: 19 → 29 minuta, oko 15 PIR (raspon 7–20), pouzdanost srednja

## 7. Faze
1. Proveriti postojeću skriptu na živom API-ju.
2. Dodati tempo, raspon, pouzdanost i status "upitan" (obe varijante).
3. **Backtest** po kolima, samo sa podacima dostupnim pre kola. Uporediti sa prosekom PIR-a iz poslednjih 5.
4. Rani signali: nagli pad minutaže, izostanak u domaćoj ligi, vesti klubova.
5. Zakazano pokretanje (cron ili Jenkins) i Telegram poruka samo kad se nešto promeni.
6. Kasnije: optimizator tima i izmena (npr. PuLP), saveti između T1 i T2.

## 8. Provera tačnosti
Sa API pozicijama i **samo kolima 1–19** (190 mečeva), faktori treba da budu:

| Trend | L3 | L5 | Sezona |
|---|---|---|---|
| Centri protiv ASVEL (`ASV`) | 1.23 | 1.35 | 1.36 |
| Bekovi protiv Pariza (`PRS`) | 1.08 | 0.85 | 1.10 |
| Centri protiv Partizana (`PAR`) | 1.58 | 1.44 | 1.08 |

Zbir poena igrača mora da se slaže s rezultatom svake utakmice. Ako je `fantasy.csv` popunjen, za ovu proveru ga skloniti.
