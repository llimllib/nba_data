"""
Lookup tables built from a season's raw stats.nba.com responses, which carry
the names and abbreviations the other tables leave out:

    team_seasons    team_id -> abbreviation, name, conference, division and
                    NBA Cup group that season
    player_seasons  player_id -> name that season, whether they played, and
                    the season of their first regular-season or playoff
                    game
    games           game_id -> date, teams, and what the game id encodes

Called from pipeline.stats.build_season, which has loaded the raw responses
(tgl_base, pgl_base, ps_*_base, rosters, standings, cup_groups,
first_seasons) and built team_game_logs and player_season_stats.
"""

import duckdb

# the first three digits of a game id; see "NBA Game ID Format" in
# docs/DATA_DICTIONARY.md
GAME_TYPES = {
    "001": "preseason",
    "002": "regular_season",
    "003": "all_star",
    "004": "playoffs",
    "005": "play_in",
    "006": "cup_final",
}

# The 30 franchises' team ids. team_seasons also has All-Star teams and
# international preseason opponents, which have other ids
NBA_TEAM_IDS = range(1610612737, 1610612767)

# Seasons a franchise id had no team. The Hornets' history up to 2002 is
# Charlotte's (1610612766); New Orleans (1610612740) starts in 2002-03, and
# Charlotte came back as the Bobcats in 2004-05
NO_TEAM = {
    1610612740: range(1997, 2003),
    1610612766: range(2003, 2005),
}


def nba_team_ids(season: int) -> list[int]:
    """the franchise ids that had a team in `season`"""
    return [t for t in NBA_TEAM_IDS if season not in NO_TEAM.get(t, ())]


KEYS = {
    "team_seasons": ["team_id"],
    "player_seasons": ["player_id"],
    "games": ["game_id"],
}


def build_team_seasons(con: duckdb.DuckDBPyConnection, season: int) -> None:
    # a team's name can't change mid-season, but if a source ever disagrees,
    # use what it was called in its latest game. Conference and division
    # come from the standings (NULL for All-Star and international teams, and
    # for seasons without saved standings), and the Cup group from the Cup
    # standings (NULL before 2024 and until the groups are drawn)
    con.execute(
        f"""
        CREATE OR REPLACE TABLE team_seasons AS
        SELECT t.*, s.conference, s.division, c.cup_group
        FROM (
            SELECT {season}::INTEGER AS season, team_id::VARCHAR AS team_id,
                arg_max(team_abbreviation, game_date) AS nba_abbrev,
                arg_max(team_name, game_date) AS full_name,
                team_id::BIGINT BETWEEN {NBA_TEAM_IDS.start} AND {NBA_TEAM_IDS.stop - 1} AS is_nba
            FROM (
                SELECT team_id, team_abbreviation, team_name, game_date FROM tgl_base
                UNION ALL
                SELECT team_id, team_abbreviation, team_name, game_date FROM pgl_base
            )
            GROUP BY team_id
        ) t
        LEFT JOIN standings s USING (team_id)
        LEFT JOIN cup_groups c USING (team_id)
        ORDER BY team_id
        """
    )
    # only NBA teams play regular-season games, so this catches a new
    # franchise id
    outside = con.execute(
        """
        SELECT DISTINCT team_id::VARCHAR FROM tgl_base
        WHERE game_id LIKE '002%'
            AND team_id::VARCHAR IN (SELECT team_id FROM team_seasons WHERE NOT is_nba)
        """
    ).fetchall()
    if outside:
        raise ValueError(
            f"teams in regular-season games but not in NBA_TEAM_IDS: {sorted(outside)}"
        )


def build_player_seasons(con: duckdb.DuckDBPyConnection, season: int) -> None:
    # Everyone who played, and everyone on a team's roster, who may not have
    # (injured, say). Season stats and roster rows have no date, so they
    # sort before every game.
    #
    # first_season is the season of their first regular-season or playoff
    # game, this one or earlier (first_seasons has the earlier ones), and
    # NULL until they've played one: preseason doesn't count, nor does a
    # season on a roster without a game, as the NBA counts a rookie. It's
    # NULL in the files of seasons before their first game too, so a
    # finished season's file doesn't change when someone in it first plays
    con.execute(
        f"""
        CREATE OR REPLACE TABLE player_seasons AS
        SELECT {season}::INTEGER AS season, player_id,
            arg_max(player_name, game_date) AS name,
            bool_or(played) AS played,
            coalesce(
                any_value(f.first_season),
                CASE WHEN player_id IN (
                    SELECT player_id FROM player_season_stats WHERE gp > 0)
                THEN {season} END
            )::INTEGER AS first_season
        FROM (
            SELECT player_id::VARCHAR AS player_id, player_name, game_date::VARCHAR AS game_date,
                true AS played
            FROM pgl_base
            UNION ALL
            SELECT player_id::VARCHAR, player_name, '', true FROM ps_regular_season_base
            UNION ALL
            SELECT player_id::VARCHAR, player_name, '', true FROM ps_playoffs_base
            UNION ALL
            SELECT player_id, player_name, '', false FROM rosters
        ) p
        LEFT JOIN first_seasons f USING (player_id)
        WHERE player_id IS NOT NULL
        GROUP BY player_id
        ORDER BY player_id
        """
    )


def build_games(con: duckdb.DuckDBPyConnection, season: int) -> None:
    types = ", ".join(f"'{k}': '{v}'" for k, v in GAME_TYPES.items())
    unknown = con.execute(
        f"SELECT DISTINCT left(game_id, 3) FROM team_game_logs "
        f"WHERE left(game_id, 3) NOT IN ({', '.join(repr(k) for k in GAME_TYPES)})"
    ).fetchall()
    if unknown:
        raise ValueError(f"unknown game id prefixes: {sorted(u[0] for u in unknown)}")

    # team_game_logs.home is NULL when the NBA lists neither team as home
    con.execute(
        f"""
        CREATE OR REPLACE TABLE games AS
        SELECT {season}::INTEGER AS season, game_id,
            any_value(game_date) AS game_date,
            MAP {{{types}}}[left(game_id, 3)] AS game_type,
            CASE WHEN left(game_id, 3) IN ('004', '005')
                 THEN substr(game_id, 8, 1)::INTEGER END AS playoff_round,
            CASE WHEN left(game_id, 3) IN ('004', '005')
                 THEN substr(game_id, 9, 1)::INTEGER END AS series_number,
            CASE WHEN left(game_id, 3) IN ('004', '005')
                 THEN substr(game_id, 10, 1)::INTEGER END AS series_game,
            any_value(team_id) FILTER (WHERE home) AS home_team_id,
            any_value(team_id) FILTER (WHERE NOT home) AS away_team_id,
            count(*) FILTER (WHERE home IS NULL) > 0 AS neutral_site
        FROM team_game_logs
        GROUP BY game_id
        ORDER BY game_date, game_id
        """
    )


BUILDERS = {
    "team_seasons": build_team_seasons,
    "player_seasons": build_player_seasons,
    "games": build_games,
}
