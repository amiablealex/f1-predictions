# Changelog

## [Unreleased]

### Added
- Chips (from `CHIPS_FROM_SEASON`, default 2027): Double Driver (every entry where you picked that driver scores ×2), Triple (one entry scores ×3) and Post-quali (Race and Extras stay editable until 1 hour before the race). One of each per half-season, split after `CHIPS_SPLIT_ROUND` (default 12); unused chips are lost at the split. One chip per round, played or cancelled from three rings on the deadline line of the predictions form (tap to play, tap again to cancel). Multipliers apply to minus points too, and never to wildcards or the random-driver question. Scores store the final points plus `prediction_scores.multiplier`, so every board and rescore works unchanged; pills are coloured by the base result.
- Chip marks: a ring with the chip's letter for who played what (round header line, results list, league last-round column), ×N and the 2px rule on boosted entries, chip-coloured bars on the season chart and a dot on the heatmap. Shown only where picks already are (locked rounds, shared leagues).
- Post-quali form: during the window `/predictions` serves that round's Race + Extras with qualifying and sprint read-only, saving through `/predictions/post-quali` without touching scored rows. "Edit race picks" on the round page.
- One-off chips popups on the predictions form: an intro for the new season, and "Chips are back" once the split round has final results. Dismissals are stored in `users.seen_notices`.
- Predictions form header is one line: deadline and countdown (now `· 4d 15h`), with the timezone note and the repeated 'whatever's saved' sentence removed.
- Rules page Chips section; admin round page lists chip plays with a Refund (deletes the play and re-scores).
- Pole time bullseye: +25 within 0.01s, in royal purple. Applies to rounds created after release (scoring config is snapshotted per round).
- Late entry: from the admin round page, open a locked round to one player for a set number of minutes (`late_entry_grants`). The round stays locked for everyone else, so friends' picks stay visible and no one else can edit. The player gets the form at `/predictions` and the Edit predictions button on the round page; saving re-scores any session with results. Granting again extends the window; Close ends it early.
- Classification page (`/round/<season>/<round>/classification`): the full result of each session as the app is currently scoring it, provisional data included. Tabs for Qualifying and Race, plus Sprint on sprint weekends. Qualifying is grouped into Q3/Q2/Q1, each driver showing the time from their bracket; the race shows the winner's time, gaps, laps down, DNF/DNS/DSQ and FL. Reached from the Qualifying, Race and Sprint card titles on the round page (`›`); the back link returns to whichever round, yours or a friend's, it came from. Stand-in and pending-fastest-lap footnotes as on the round page.
- `session_results.q1_time_ms`, `q2_time_ms` and `q3_time_ms`, stored from Jolpica and the OpenF1 fallback. `flask backfill-quali-times [--dry-run]` fills them for past rounds without re-scoring.
- OpenF1 fallback for qualifying and the race. From 30 min after a session's scheduled end (`OPENF1_FALLBACK_DELAY_MINUTES`, when OpenF1's free tier reopens), a session Jolpica has nothing for is taken from OpenF1: qualifying positions and times, or race positions, statuses, grid and pit stops (fastest lap is left to Jolpica and withheld meanwhile). When Jolpica has results but no pole time, grid or pit stops, just that piece comes from OpenF1. Any OpenF1 data marks the session `results_source = openf1` and keeps it provisional until Jolpica supplies it, which always overwrites. Car numbers map through the round's lineup; a stand-in is matched by acronym and takes a team-mate's team; anything unresolvable skips the fallback for that poll. `OPENF1_FALLBACK_ENABLED=false` turns it off.
- `flask openf1-check <round>` prints what the fallback would ingest for a round, without writing.
- Admin round page shows each session's data source.
- Provisional results. Jolpica publishes in stages (finishing order first, grid, fastest lap, pit stops and quali times later), so any non-empty result set is now ingested and scored straight away. A session missing inputs goes `provisional`: picks that depend on the missing data are withheld (shown unscored, not 0) and the worker keeps polling, re-scoring only when the data changes. It completes once the data is whole, or 48 h after session start (`RESULTS_FINALISE_AFTER_HOURS`). `PROVISIONAL_RESULTS_ENABLED=false` restores the old gate.
- Qualifying is checked for a pole time, and an admin can enter one manually when Jolpica has no quali times. A published time replaces it on re-fetch.
- Admin round page (`/admin/round/<id>`) with session status, missing inputs, Refresh, Finalise and the pole-time form. The dashboard lists rounds with a "Needs attention" section; worker triggers are collapsed.
- Leaderboard note when totals include provisional points.
- Admin lineup editor on the round page: relist a seat under a different driver for this round or for the rest of the season. Picks follow the seat. An "Add driver" form creates a debutant Jolpica doesn't know yet; their Jolpica record claims it on first appearance (matched on family name). Locked rounds show who drove each seat.
- One-off `flask repair-seats` restored the 2026 lineups the worker had rewritten from results and re-scored the season against current Jolpica data (substitutions in R12–14 and R19–20, late penalties in R6, R7 and R9). Removed after use.
- Round page footnote lists the round's stand-ins ("TSU for LAW (RB F1 Team)").
- Global league of every player who opts in (default on, set at signup and in Account settings). Total points only; names only link through where you share a private league.
- Leagues page lists Global and each private league with your position and an arrow for movement in the last scored round. The Leaderboard menu item is merged into it; share and settings icons sit beside each league's title.
- Back links on Create league, Join league and admin sub-pages.
- League leaderboards tick league-mates who have saved predictions while the current round is open, with an "in: 3 of 8" count.
- Shared ranks show as "=3" on leaderboards and "=3rd of 7" on the Leagues page.
- The round page reloads itself every 2 minutes, while visible, when a session is live or its results are still arriving.
- Leaving the predictions form with unsaved changes asks for confirmation.
- The heatmap opens at the latest rounds; success messages fade out; the menu marks the current section.
- Results opens with a season chart: one muted bar per scored round across the full calendar, dots for rounds to come, with total points and points per round participated.

### Changed
- Design language: coloured pills now mean points only. A hit (top bucket) is solid moss, partial credit keeps its tint, a miss is plain muted text, and the compare grid shows the hit pill instead of a tick. Results list totals are plain numerals; the round page keeps its shaded total. The leaderboard has two columns, the last round (R20) and Total (pprp), and names stay on one line, ending in an ellipsis if too long, with pprp explained in the footnote; a sub-header under the league name shows player count and, while a round is open, how many predictions are in. Statuses are a small dot and quiet text, shown only when not completed; session times are plain text. Empty prediction fields are marked in ochre rather than red.
- Results recheck (`results_recheck` in the `sync` cron group): completed sessions from the last `RESULTS_RECHECK_DAYS` (default 7) are re-fetched and re-scored if Jolpica has changed them, so post-race penalties are picked up. A re-fetch that would lose data, or that Jolpica serves mid-edit, is discarded.

### Fixed
- Leaderboards (totals, H2H, heatmap, standings and the last-round column) are scoped to `F1_SEASON`, so a new season starts from zero instead of carrying the previous season's points.
- Heatmap: scrolled cells no longer show through the frozen name column.
- Substitutions. Picks are seats, and a seat is now matched to whoever drove it by team (`app/seats.py`) instead of by car number, which follows the driver in F1. A pick of an ill or replaced driver scores their stand-in; a promotion between teams (RB driver to Red Bull, reserve into RB) resolves within each team.
- The worker no longer rewrites a round's lineup from its first results. It added stand-ins as extra seats after the deadline and overwrote a promoted driver's team.
- A debutant's results are no longer skipped: drivers missing from the master list are created from the result rows.
- A Jolpica result set with a repeated position (served mid-edit, as 2026 R19 quali was) is treated as transient instead of crashing the results poll on the position constraint. Stored rows are kept.
- Longest-stint special read a stand-in's pit stops under the regular's id; biggest-team-gap ignored stand-ins.

### Changed
- `session_results.constructor_name` added; `uq_round_driver` is deferrable so seats can swap drivers in one save.
- Rules page: substitution rule reworded (no "car 44").
- Round page status banners shortened and reworded for players: "Session live · points follow the result", "Awaiting official results", "Provisional points · may change".
- Session pill reads "awaiting results" instead of "results pending"; new "provisional" pill and round-list status.
- Race specials are computed from freshly queried results and pit stops rather than relationship collections.
- Worker runs as two Railway cron services (`worker.run_once frequent` every 5 min, `worker.run_once sync` every 12 h) instead of a long-running APScheduler process. Deadline lock and results polling can lag by a few minutes.
- Web service runs one gunicorn worker with four threads and sleeps when idle.
- Migrations run as a Railway pre-deploy command instead of in the web start command.
- Builds use Railpack; Python pinned via `.python-version`.

### Added
- `worker/run_once.py`: single-pass worker entry point for cron.

### Removed
- Admin Lock/Unlock toggle (cleared the flag but not the deadline, so the form stayed closed and the worker relocked) and `scripts/open_round_edits.py`, both replaced by late entry.
- `Procfile` and `railway.toml`. Railway Config as Code is deprecated; service settings live in the dashboard.

## [0.10.0] — 2026-05-14

### Added
- Quali head-to-head: each round picks two teammates; predict who qualifies higher.
- Qualify-Nth: each round picks a grid position; predict the driver who qualifies there.
- Specials rotation: two of eight specials drawn per round. Bank covers first retirement, most pit stops, last classified finisher, margin of victory, lap of first pit stop, pole sitter wins, longest stint, biggest team finishing-position gap.
- Pit-stop ingestion from Jolpica.
- `session_results.laps_completed` and `session_results.race_time_ms` columns supporting the new specials.
- Backfill CLI command (`flask backfill-phase4`) for populating round-level selections and outcomes on past rounds.

### Fixed
- Enum case mismatch in `prediction_type` for types added by Phase 3 and Phase 4 migrations.
- Jinja scope bug in round-view template's head-to-head actual rendering.

### Changed
- `RoundScoringConfig` extended with per-special configurable point values.
- Round-view and predictions form updated with new fields and result rows.
- Rules page extended with new prediction type explanations.


## 0.9.0 — 2026-05-09 (pre-release)

### Added
- "Places gained" race prediction: pick a driver, score = grid − finish.
- Per-round random driver quali wager.
- `/results` season list (your view + per-friend view).
- Friend-context navigation through round detail.
- Relative deadline phrasing ("Locks in 3 hours").
- Submitted/dirty-state badge on predictions form.
- `/health` endpoint with DB ping.
- Login rate limiting.
- Password complexity (digit required).

### Changed
- Qualifying scoring is now bucketed (exact +5 → 9+ off −5),
  applied to top-3 slots and the random driver wager.
- Results page lists locked rounds only, newest first.
- Round-detail prev/next arrows clamp to locked rounds.

### Removed
- `quali_top3_correct` and `quali_top3_one_off` config fields
  (replaced by `quali_position_buckets`).
