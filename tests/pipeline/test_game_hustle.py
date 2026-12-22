from datetime import date

import duckdb
import pytest

from pipeline import game_hustle, rotations, stats
from pipeline.output import dataset_path

BOS = 1610612738
NYK = 1610612752
GAME = "0022500001"


def stat_line(**values):
    return {"minutes": "30:00", "points": 10} | {
        key: values.get(column, 0) for key, column in game_hustle.COLUMNS.items()
    }


def player(pid, **values):
    return {"personId": pid, "familyName": f"P{pid}", "statistics": stat_line(**values)}


def team(team_id, players):
    return {"teamId": team_id, "teamTricode": "X", "players": players}


def response(home, away, game_id=GAME):
    return {
        "meta": {},
        "boxScoreHustle": {"gameId": game_id, "homeTeam": home, "awayTeam": away},
    }


# an untracked game, or one not published yet
PLACEHOLDER = response(team(0, [player(0)]), team(0, [player(0)]))


def save(outdir, game_id, data, season=2026):
    stats.write_raw(game_hustle.raw_path(outdir, season, game_id), data)


def write_parquet(outdir, dataset, sql, season=2026):
    path = dataset_path(outdir / stats.OUT_DIR, dataset, season)
    path.parent.mkdir(parents=True, exist_ok=True)
    duckdb.default_connection().sql(sql).write_parquet(str(path))


def bench(first):
    """players with no hustle stats, to make a team of five"""
    return [player(p) for p in range(first, first + 3)]


PLAYERS = (1, 2, 3, 4, 5, 21, 22, 23, 24, 25)


def write_lookups(outdir, games=(GAME, "0022500002"), players=PLAYERS):
    write_parquet(
        outdir,
        "games",
        "SELECT * FROM (VALUES "
        + ", ".join(f"('{g}', DATE '2025-10-21')" for g in games)
        + ") t(game_id, game_date)",
    )
    write_parquet(
        outdir,
        "player_seasons",
        "SELECT * FROM (VALUES "
        + ", ".join(f"('{p}')" for p in players)
        + ") t(player_id)",
    )


def read(outdir, season=2026):
    path = dataset_path(outdir / stats.OUT_DIR, game_hustle.NAME, season)
    rel = duckdb.default_connection().sql(
        f"SELECT * FROM read_parquet('{path}', hive_partitioning = false)"
    )
    return [dict(zip(rel.columns, row)) for row in rel.fetchall()], dict(
        zip(rel.columns, map(str, rel.types))
    )


@pytest.mark.parametrize(
    "game_id, season, expected",
    [
        ("0022600001", 2027, True),
        ("0012600001", 2027, True),
        ("0052600001", 2027, True),
        # All-Star games
        ("0032600001", 2027, False),
        # tracking started in the 2016 playoffs
        ("0041500101", 2016, True),
        ("0021500001", 2016, False),
        ("0021400001", 2015, False),
        ("0021600001", 2017, True),
    ],
)
def test_tracked(game_id, season, expected):
    assert game_hustle.tracked(game_id, season) is expected


def test_build(tmp_path, capsys):
    write_lookups(tmp_path)
    save(
        tmp_path,
        GAME,
        response(
            team(
                BOS, [player(1, charges_drawn=2, deflections=3), player(2), *bench(3)]
            ),
            team(NYK, [player(21, box_outs=4), player(99), *bench(22)]),
        ),
    )
    save(tmp_path, "0022500002", PLACEHOLDER)
    # one team's players and not the other's (0011600055)
    save(
        tmp_path,
        "0022500004",
        response(team(BOS, [player(1), *bench(3)]), team(0, []), "0022500004"),
    )
    # fetched before pipeline.stats has it in games
    save(
        tmp_path,
        "0022500003",
        response(
            team(BOS, [player(1), player(2), *bench(3)]),
            team(NYK, [player(21), *bench(22), player(25)]),
            "0022500003",
        ),
    )
    assert game_hustle.build_season(tmp_path, 2026)
    rows, types = read(tmp_path)
    by_player = {r["player_id"]: r for r in rows}
    # player 99 isn't in player_seasons
    assert sorted(by_player) == sorted(str(p) for p in PLAYERS if p != 25)
    assert {r["game_id"] for r in rows} == {GAME}
    a = by_player["1"]
    assert (a["season"], a["game_id"], a["team_id"]) == (2026, GAME, str(BOS))
    assert (a["charges_drawn"], a["deflections"], a["box_outs"]) == (2, 3, 0)
    assert by_player["21"]["team_id"] == str(NYK)
    assert by_player["21"]["box_outs"] == 4
    assert types["charges_drawn"] == types["screen_ast_pts"] == "INTEGER"
    assert types["season"] == "INTEGER"
    assert set(game_hustle.COLUMNS.values()) <= set(types)
    out = capsys.readouterr().out
    assert "2 games have no hustle stats" in out
    assert "holding back ['0022500003']" in out
    assert "('0022500001', '99')" in out


def test_build_with_only_placeholders(tmp_path):
    write_lookups(tmp_path)
    save(tmp_path, GAME, PLACEHOLDER)
    assert not game_hustle.build_season(tmp_path, 2026)
    assert not game_hustle.build_season(tmp_path / "nothing", 2026)


def test_bad_response_fails():
    with pytest.raises(KeyError):
        game_hustle.check({"message": "rate limited"})
    with pytest.raises(TypeError):
        game_hustle.check(response(team(BOS, None), team(NYK, [])))


def test_fetch_saves_in_its_own_directory(tmp_path):
    games = [(GAME, date(2025, 10, 21)), ("0022500002", date(2025, 10, 22))]
    result = rotations.fetch_season(
        tmp_path,
        2026,
        games,
        date(2026, 1, 10),
        fetch=lambda g: response(team(BOS, []), team(NYK, []), g),
        sleep=lambda _: None,
        path=game_hustle.raw_path,
        label="game_hustle",
    )
    assert result == rotations.FetchResult(2, [])
    assert [p.name for p in game_hustle.saved_games(tmp_path, 2026)] == [
        f"{GAME}.json.gz",
        "0022500002.json.gz",
    ]
    assert not rotations.saved_games(tmp_path, 2026)
