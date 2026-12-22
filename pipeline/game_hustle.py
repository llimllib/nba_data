"""
Build a per-season parquet file of each player's hustle stats in each game
(charges drawn, deflections, screen assists, box-outs, loose balls,
contested shots) from stats.nba.com's boxscorehustlev2, one request a game.

Like pipeline.rotations, it only fetches the games it doesn't have yet,
plus the last RECENT days' games (not with --no-recent, which update.yml's
polling runs pass), newest first, pausing when stats.nba.com throttles; a
backfill can be stopped and restarted. The games come from the season's
`games` table, from --out if it's there and the bucket otherwise. Each
game's response is kept:

    nba/raw/stats/<season>/hustle/<game_id>.json.gz

and the season is built from every saved game:

    nba/stats/player_game_hustle_stats/season=<season>/data.parquet

Hustle tracking started in the 2016 playoffs, so only games from then on
are fetched (pipeline.stats.HUSTLE_FIRST_SEASON), and never All-Star games.
A game the NBA didn't track, or hasn't published yet, comes back as a
placeholder (team 0, one player 0), which is saved and has no rows; the
full runs refetch the last RECENT days' games, so one fetched too soon is
filled in. A few preseason games have one team's players and not the
other's (0011600055: two Nets and no Celtics); a game without at least
MIN_PLAYERS players a side has no rows either.

Players who aren't in player_seasons, and games that aren't in games yet,
are left out (and listed), so they can't fail the integrity check; each
build reads every saved game, so they're added once they're there.

usage: python -m pipeline.game_hustle [--out out] [--season 2026 ...] [--no-fetch] [--minutes 10] [--no-recent]
"""

import argparse
import time
from collections import defaultdict
from pathlib import Path

import pyarrow as pa
from nba_api.stats.library.http import NBAStatsHTTP

from . import rotations, stats
from .catalog import URL
from .seasons import current_season, today_eastern

NAME = "player_game_hustle_stats"
KEYS = ["game_id", "player_id"]
# players a side in a game that was tracked
MIN_PLAYERS = 5

# the response's statistics -> our columns, the names player_hustle_stats
# (the NBA's season endpoint) uses
COLUMNS = {
    "contestedShots": "contested_shots",
    "contestedShots2pt": "contested_shots_2pt",
    "contestedShots3pt": "contested_shots_3pt",
    "deflections": "deflections",
    "chargesDrawn": "charges_drawn",
    "screenAssists": "screen_assists",
    "screenAssistPoints": "screen_ast_pts",
    "looseBallsRecoveredOffensive": "off_loose_balls_recovered",
    "looseBallsRecoveredDefensive": "def_loose_balls_recovered",
    "looseBallsRecoveredTotal": "loose_balls_recovered",
    "offensiveBoxOuts": "off_boxouts",
    "defensiveBoxOuts": "def_boxouts",
    "boxOutPlayerTeamRebounds": "box_out_player_team_rebs",
    "boxOutPlayerRebounds": "box_out_player_rebs",
    "boxOuts": "box_outs",
}


def raw_path(outdir: Path, season: int, game_id: str) -> Path:
    return outdir / stats.RAW_DIR / str(season) / "hustle" / f"{game_id}.json.gz"


def saved_games(outdir: Path, season: int) -> list[Path]:
    return sorted((outdir / stats.RAW_DIR / str(season) / "hustle").glob("*.json.gz"))


def tracked(game_id: str, season: int) -> bool:
    """
    whether a game can have hustle stats: from the 2016 playoffs on, and
    not an All-Star game. The game id's third digit is its type: 3 is
    All-Star, 4 playoffs
    """
    kind = game_id[2]
    if kind == "3":
        return False
    first = stats.HUSTLE_FIRST_SEASON["playoffs" if kind == "4" else "regular_season"]
    return season >= first


def teams(data: dict) -> list[dict]:
    box = data["boxScoreHustle"]
    return [box["homeTeam"], box["awayTeam"]]


def check(data: dict) -> None:
    """raise unless the response has both teams' players"""
    for team in teams(data):
        if not isinstance(team["players"], list):
            raise TypeError(f"unexpected hustle box score: {str(data)[:500]}")


class BoxScoreHustleV2:
    """
    boxscorehustlev2's JSON. nba_api's endpoint class parses the response
    as it's fetched, and raises on a partial one (a team with no
    statistics), so this skips the parsing
    """

    def __init__(self, game_id: str, timeout: int):
        self.response = NBAStatsHTTP().send_api_request(
            endpoint="boxscorehustlev2",
            parameters={"GameID": game_id},
            timeout=timeout,
        )

    def get_dict(self) -> dict:
        return self.response.get_dict()


def fetch_game(game_id: str, sleep=time.sleep) -> dict:
    return stats.fetch(
        BoxScoreHustleV2,
        {"game_id": game_id},
        sleep=sleep,
        delays=rotations.RETRY_DELAYS,
        timeout=rotations.TIMEOUT,
        check=check,
    )


def build_season(outdir: Path, season: int, url: str = URL) -> bool:
    """
    Build the season's file from its saved games. Returns False if there
    are no rows (no saved games, or only placeholders)
    """
    paths = saved_games(outdir, season)
    if not paths:
        return False
    games = {g for g, _ in rotations.season_games(outdir, season, url)}
    known = rotations.season_players(outdir, season, url)
    rows: dict[str, list] = defaultdict(list)
    untracked, waiting, unknown = 0, [], []
    for path in paths:
        game_id = path.name.removesuffix(".json.gz")
        data = stats.read_raw(path)
        check(data)
        sides = teams(data)
        if not all(
            t["teamId"]
            and len([p for p in t["players"] if p["personId"]]) >= MIN_PLAYERS
            for t in sides
        ):
            untracked += 1
            continue
        if game_id not in games:
            waiting.append(game_id)
            continue
        for team in sides:
            for p in team["players"]:
                if not p["personId"]:
                    continue
                player_id = str(p["personId"])
                if player_id not in known:
                    unknown.append((game_id, player_id))
                    continue
                rows["game_id"].append(game_id)
                rows["team_id"].append(str(team["teamId"]))
                rows["player_id"].append(player_id)
                for key, column in COLUMNS.items():
                    rows[column].append(p["statistics"][key])
    if untracked:
        print(f"game_hustle: {untracked} games have no hustle stats")
    if waiting:
        print(f"game_hustle: holding back {waiting[:10]}, not in games yet")
    if unknown:
        print(
            f"game_hustle: left out {len(unknown)} rows for players not in "
            f"player_seasons: {unknown[:10]}"
        )
    if not rows:
        return False
    columns = {
        "game_id": pa.array(rows["game_id"], pa.string()),
        "team_id": pa.array(rows["team_id"], pa.string()),
        "player_id": pa.array(rows["player_id"], pa.string()),
    } | {c: pa.array(rows[c], pa.int32()) for c in COLUMNS.values()}
    path = rotations.write_table(
        outdir, season, NAME, KEYS, columns, "game_id, team_id, player_id"
    )
    print(f"game_hustle: wrote {path} ({len(paths) - untracked} games)")
    return True


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument(
        "--season",
        type=int,
        action="append",
        help="season(s) to update, as the end year (default: current season)",
    )
    parser.add_argument(
        "--no-fetch", action="store_true", help="only rebuild parquet from raw files"
    )
    parser.add_argument(
        "--minutes",
        type=float,
        help="stop fetching after this many minutes (default: no limit)",
    )
    parser.add_argument(
        "--no-recent",
        action="store_true",
        help="only fetch games that aren't saved, not the last "
        f"{rotations.RECENT.days} days' again (for the runs that poll for new games)",
    )
    parser.add_argument(
        "--url", default=URL, help=f"bucket URL for the games table (default: {URL})"
    )
    args = parser.parse_args(argv)

    today = today_eastern()
    start = time.monotonic()
    stopped = []
    for season in args.season or [current_season(today)]:
        if not args.no_fetch:
            games = [
                (g, d)
                for g, d in rotations.season_games(args.out, season, args.url)
                if tracked(g, season)
            ]
            if not games:
                print(f"game_hustle: no games with hustle stats for {season}")
                continue
            budget = None
            if args.minutes is not None:
                budget = args.minutes * 60 - (time.monotonic() - start)
            result = rotations.fetch_season(
                args.out,
                season,
                games,
                today,
                fetch=fetch_game,
                budget=budget,
                recent=None if args.no_recent else rotations.RECENT,
                path=raw_path,
                label="game_hustle",
            )
            if result.stopped:
                stopped.append(season)
        if not build_season(args.out, season, args.url):
            print(f"game_hustle: no hustle stats for {season}")
    if stopped:
        raise SystemExit(
            f"game_hustle: stopped with games left for {stopped}: stats.nba.com "
            "kept failing; run again later"
        )


if __name__ == "__main__":
    main()
