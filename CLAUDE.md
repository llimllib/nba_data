# CLAUDE.md - Project Guidelines for AI Assistants

## Project Overview
This repository builds up-to-date NBA (and men's college) basketball data, 1996-97 to present, as parquet files in object storage with consistent keys and a DuckDB catalog over them (v2). The data isn't in the repo: the v1 files in `data/` and their code in `src/` were removed at cutover (#50). **Read [docs/v2.md](docs/v2.md) before working on the pipeline** (code in `pipeline/`); it records the decisions.

Commands (tools come from `mise.toml`):
- `mise run test` / `mise run lint` (ruff format, ruff check, ty). CI runs both; keep them passing
- `uv run python -m pipeline.stats --out out --season 2026` fetches from stats.nba.com (works directly from the home network; CI needs the Tailscale exit node), including `schedule`, every game of the season whether played or not, and the standings, for `team_seasons.conference`, `division` and `cup_group` (NBA Cup, 2024 on), and the hustle stats, for `player_hustle_stats` (charges drawn, deflections, screen assists, box-outs; 2016 on). Team rosters (30 requests) are only refetched when the saved ones are over 20 hours old, and each day's are kept for `rosters_daily`; `--rosters-only` refetches just them and rebuilds
- `uv run python -m pipeline.rotations --out out [--season 2026 ...] [--minutes 10]` builds `game_rotations` (player stints with points and plus-minus), `game_events` (every play-by-play action with the score after it, for worm charts and anything else that needs the plays) and `player_game_status` (every player in the box score, and why those who didn't play didn't: coach's decision, injury, suspension...) from each game's play-by-play and box score on stats.nba.com, two requests a game, only for games it doesn't have yet; each game is saved as it's fetched, so a backfill can be stopped and restarted (`--no-fetch` rebuilds from the saved games). The build lists games whose stints don't add up to the box score
- `scripts/rebuild_seasons.sh [--rotations] [--hustle] [--dry-run] SEASON...` rebuilds past seasons' `team_game_logs` from the bucket's saved responses and uploads them, so every season has the current columns (`team_oreb` comes from `game_events`). With `--rotations` it first fetches the season's missing play-by-play and uploads it, which is the whole play-by-play backfill of a season in one command (a few hours; rerun it if it stops, it resumes from `out/rebuild/<season>/` and logs to `out/rebuild/logs/<season>.log`, and it won't upload with games missing unless given `--allow-missing`). `--hustle` fetches and uploads the season's hustle stats and `player_hustle_stats`; `--game-hustle` does the same for each game's (`player_game_hustle_stats`, about an hour a season, resumable)
- `uv run python -m pipeline.game_hustle --out out [--season 2026 ...] [--minutes 5]` builds `player_game_hustle_stats` (each player's hustle stats in each game, 2016 playoffs on) from stats.nba.com's hustle box scores, one request a game, only for games it doesn't have yet (`--no-fetch` rebuilds from the saved games). It stops if anything but `team_oreb` differs from the bucket's file. The catalog is rebuilt by the next `update.yml` run (`gh workflow run update.yml -f full=true`)
- `uv run python -m pipeline.espn --out out --season 2026`; add `--no-fetch` to either to rebuild parquet from raw files only
- `uv run python -m pipeline.espn_odds --out out [--season 2027 ...]` builds `betting_lines` (each game's opening and closing lines per sportsbook) from ESPN's scoreboard and core API, one request per final game, only for games it doesn't have yet (`--no-fetch` rebuilds from the saved files). Seasons 2012-2026 also get archived lines from `pipeline.odds_archives` (sportsbookreview and The Odds API consensus), downloaded once; `--no-espn-odds` skips ESPN's per-game odds (spotty before 2026) and fetches only the archives and the scoreboards that match them. College `betting_lines` come from the summaries `pipeline.ncaam_espn` already fetches
- `uv run python -m pipeline.catalog --out out` builds `out/nba.local.duckdb` over the local files; `--bucket basketball-data` lists the bucket instead and writes `out/nba/nba.duckdb` and `out/nba/metadata.json`, its `metadata` table as JSON (the parquet must already be uploaded); `--check` only runs the integrity check on `out/`
- `out/` (gitignored) is laid out like the `basketball-data` bucket
- `uv run python -m pipeline.espn_injuries --out out` saves ESPN's injury list (one request; ESPN keeps no history, so `update.yml` saves it every run) and builds `espn_injuries` from every saved list (`--no-fetch` rebuilds only), matching players to NBA ids by name on the saved rosters, with `player_ids.csv` (source `espn`) for names that don't match. `--before-games 75` does nothing unless a game tips within 75 minutes: `injuries.yml` runs it shortly before tip-offs (`deploy/nba-injuries.timer`)
- `uv run python -m pipeline.injury_report --out out [--season 2026 ...]` builds `injury_report` (the NBA's official injury report, 2019 on) from the league's PDFs: for each tip-off time the last report before it, ~3 requests a game day, only for slots it doesn't have (a past season also fetches its `schedule`, for the tip-off times; `--no-fetch` rebuilds from the saved PDFs). `injuries.yml` runs it before tip-offs
- `uv run python -m pipeline.bbref --out out --season 2026` builds `bbref_team_stats` (`--no-fetch` to rebuild from saved pages)
- `uv run python -m pipeline.bbref_salaries --out out [--season 2026 ...]` builds `bbref_salaries` from the 30 team pages a season (past seasons fetched once, ~3 minutes a season at bbref's rate)
- `uv run python -m pipeline.espn_net_pts --out out [--season 2026 ...]` builds `net_pts_season` from ESPN's season net points files (current season by default; `--no-fetch` uses the saved files)
- `uv run python -m pipeline.ctg --out out [--season 2026 ...]` builds `ctg_team_summary` from Cleaning the Glass's league summary (past seasons fetched once, the current one every run; `--no-fetch` rebuilds every saved season)
- `uv run python -m pipeline.dunksandthrees --out out` builds `epm` and `epm_predictive` for the season dunksandthrees is showing, `team_epm` (team ratings), and `epm_daily`, `epm_predictive_daily` and `team_epm_daily` (every day's values, current season only, from the saved daily pages) (only the current season, and for team ratings only today, is public; `--no-fetch` rebuilds every saved season)
- `uv run python -m pipeline.openrapm --out out` builds `openrapm` (player ratings, 1997 on) from the JSON in openrapm's GitHub repo, rewriting every season when its `built` date changes (`--no-fetch` rebuilds from the newest saved version)
- `uv run python -m pipeline.openrapm_power --out out` builds `team_openrapm` and `team_openrapm_daily` (OpenRAPM's team power ratings, current season only) from `power.json` in openrapm's repo, filling in any days missing since the newest saved one from the repo's history (`--no-fetch` rebuilds from the saved days)
- `uv run python -m pipeline.torvik --out out [--season 2026 ...]` builds men's college basketball (`ncaam/torvik/`: `torvik_team_results`, `torvik_four_factors`, and `torvik_ratings_daily` from torvik's daily time machine snapshots) from barttorvik.com, 2008 on (`--no-fetch` rebuilds every saved season; a past season's backfill is 3 requests); `pipeline.catalog --league ncaam` builds its separate catalog, `ncaam/ncaam.duckdb`
- `uv run python -m pipeline.ncaam_espn --out out [--season 2026 ...]` builds college games and box scores (`ncaam/espn/`: `games`, `team_box`, `player_box`, `team_seasons`, `player_seasons`), past seasons from sportsdataverse's files and the current one from ESPN's API (`--no-fetch` rebuilds every saved season)
- `uv run python -m pipeline.player_ids --out out [--fetch]` maps new basketball-reference players to NBA ids in `pipeline/player_ids.csv`, from the bbref season pages saved in `out/nba/raw/bbref/`. basketball-reference bans clients that go over ~20 requests a minute: always fetch through `pipeline.bbref.Fetcher`, never in a loop of your own
- The live v2 data: `ATTACH 'https://basketball-data.billmill.org/nba/nba.duckdb' AS nba` (examples in the README). Use it for analysis
- The bucket is written by `.github/workflows/update.yml` (NBA, ESPN): every 30 minutes from 19:05 to 11:35 UTC, stopping at its gate (`pipeline.gate`) unless a finished game isn't in `games` yet, and in full at 12:43 and 16:43 UTC (`gh workflow run update.yml -f full=true` runs one now). Also `injuries.yml` before tip-offs (ESPN's injury list), and `sources.yml` daily at 12:03 UTC (bbref; add new scraped sources there, as their own `continue-on-error` step listed in `SOURCES`); uploading by hand needs Spaces credentials (`AWS_ENDPOINT_URL=https://sfo3.digitaloceanspaces.com`) and the workflows' flags, `--acl public-read --cache-control "public, max-age=0, must-revalidate, s-maxage=3600"`, or a browser can mix two versions of a file
- No workflow has a cron: systemd timers on billmill.org (`ssh root@billmill.org`) dispatch them, because GitHub's schedule dropped and delayed runs. The unit files are in `deploy/`; change a schedule there and on the server (`systemctl list-timers 'nba-*'`, `journalctl -u 'nba-dispatch@*'`)

Track v2 work in the GitHub milestone "v2: object storage & a coherent dataset"; record decisions in docs/v2.md and comment on the issue when the plan changes.

## Data Documentation
See **[docs/DATA_DICTIONARY.md](docs/DATA_DICTIONARY.md)** for complete documentation of all data files, schemas, and column definitions.

**If you notice any changes to the data structure, new files, or schema modifications, please update the data dictionary.**

## Data Analysis Guidelines

### Use DuckDB, Not Pandas
When analyzing data in this repository, **use DuckDB instead of pandas**. DuckDB:
- Reads parquet files directly and efficiently
- Uses familiar SQL syntax
- Handles large datasets without loading everything into memory
- Can query JSON files directly

### DuckDB Quick Reference

```python
import duckdb

con = duckdb.connect()
con.sql("ATTACH 'https://basketball-data.billmill.org/nba/nba.duckdb' AS nba; USE nba")
con.sql("FROM metadata").show()  # every dataset, its seasons and when it was updated
```

Filter on `season` wherever you can: each dataset is one file per season, and DuckDB skips the files the filter excludes. Names come from `players` and `team_seasons`; every other table has only ids. See the README and the data dictionary for more examples.

### Sample Queries

**Top scorers this season**
```sql
SELECT p.name, t.nba_abbrev AS team, s.gp, round(s.pts, 1) AS ppg
FROM player_season_stats_per_game s
JOIN players p USING (player_id)
JOIN team_seasons t USING (season, team_id)
WHERE s.season = 2026 AND s.season_type = 'regular_season' AND s.gp >= 20
ORDER BY s.pts DESC LIMIT 10;
```

**A team's games**
```sql
SELECT g.game_date, o.nba_abbrev AS opp, g.home, g.win, g.pts, g.plus_minus
FROM team_game_logs g
JOIN team_seasons t USING (season, team_id)
JOIN team_seasons o ON o.season = g.season AND o.team_id = g.opp_team_id
WHERE g.season = 2026 AND t.nba_abbrev = 'BOS'
ORDER BY g.game_date DESC;
```

**ESPN net points leaders**
```sql
SELECT p.name, count(*) AS games, round(sum(b.t_net_pts), 1) AS net_pts
FROM player_box b JOIN players p USING (player_id)
WHERE b.season = 2026
GROUP BY ALL ORDER BY net_pts DESC LIMIT 10;
```

### Command Line Usage
```bash
duckdb -c "ATTACH 'https://basketball-data.billmill.org/nba/nba.duckdb' AS nba; FROM nba.metadata"
```

## Season Naming Convention
- Year = end of season (2025 = 2024-25 season)
