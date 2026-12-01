import csv
import gzip
import http.client
import io
import json
import urllib.error
import zipfile
from datetime import date
from email.message import Message

import duckdb
import pytest

from pipeline import torvik
from pipeline.output import dataset_path

SEASON = 2026
TODAY = date(2026, 10, 11)

# a team's values in torvik's columns, in order
TEAM_RESULTS_ROW = {
    "rank": "1",
    "team": "Michigan",
    "conf": "B10",
    "record": "37-3",
    "adjoe": "129.5",
    "oe Rank": "4",
    "adjde": "91.5",
    "de Rank": "1",
    "barthag": "0.98",
    "rank2": "1",
    "proj. W": "37.0",
    "Proj. L": "3.0",
    "Pro Con W": "19.0",
    "Pro Con L": "1.0",
    "Con Rec.": "19-1",
    "sos": "0.81",
    "ncsos": "0.73",
    "consos": "0.82",
    "Proj. SOS": "0.81",
    "Proj. Noncon SOS": "0.73",
    "Proj. Con SOS": "0.82",
    "elite SOS": "0.56",
    "elite noncon SOS": "0.67",
    "Opp OE": "119.8",
    "Opp DE": "102.1",
    "Opp Proj. OE": "119.8",
    "Opp Proj DE": "102.1",
    "Con Adj OE": "129.5",
    "Con Adj DE": "93.8",
    "Qual O": "129.2",
    "Qual D": "88.2",
    "Qual Barthag": "0.99",
    "Qual Games": "26.0",
    "FUN": "0.08",
    "ConPF": "1719.0",
    "ConPA": "1418.0",
    "ConPoss": "1400.4",
    "ConOE": "1.25",
    "ConDE": "1.0",
    "ConSOSRemain": "0.0",
    "Conf Win%": "0.95",
    "WAB": "14.2",
    "WAB Rk": "1",
    "Fun Rk": "21",
    "adjt": "71.1",
}
FOUR_FACTORS_ROW = ["Michigan"] + [
    v for i in range(20) for v in (f"{40 + i}.300000000000004", str(i + 1))
]


def csv_text(file, teams=341, header=None, row=None):
    """a CSV of `teams` rows, team i named Team i"""
    if header is None:
        header = torvik.KNOWN_HEADERS[file][0]
    if row is None:
        row = list(
            TEAM_RESULTS_ROW.values() if file == "team_results" else FOUR_FACTORS_ROW
        )
    name = 1 if file == "team_results" else 0
    rows = [line(header)]
    for i in range(teams):
        r = list(row)
        r[name] = f"Team {i}"
        rows.append(line(r))
    return "\n".join(rows) + "\n"


def line(values):
    return ",".join(f'"{v}"' if "," in v else v for v in values)


def one_row(file, **values):
    """the parsed row of a one-team CSV, with some of torvik's values replaced"""
    row = dict(TEAM_RESULTS_ROW) | values
    text = csv_text(file, row=list(row.values()))
    return torvik.parse(text, file, SEASON)[0]


def test_team_results():
    rows = torvik.parse(csv_text("team_results"), "team_results", SEASON)
    assert len(rows) == 341
    row = rows[0]
    assert set(row) == {name for name, _ in torvik.columns(torvik.TEAM_RESULTS)} - {
        "as_of_date"
    }
    assert row["team"] == "Team 0"
    assert row["conf"] == "B10"
    assert (row["wins"], row["losses"]) == (37, 3)
    assert (row["conf_wins"], row["conf_losses"]) == (19, 1)
    assert row["adj_oe"] == 129.5
    assert row["qual_games"] == 26
    assert row["conf_pts"] == 1719
    # points per possession, stored per 100
    assert row["conf_oe"] == pytest.approx(125)
    # no conference games left
    assert row["conf_sos_remain"] is None
    assert row["wab"] == 14.2


def test_old_team_results_header():
    # before 2022, the last header was one cell over two columns
    old = torvik.KNOWN_HEADERS["team_results"][1]
    assert old[-1] == "Fun Rk, adjt"
    rows = torvik.parse(csv_text("team_results", header=old), "team_results", 2008)
    assert rows[0]["adj_tempo"] == 71.1


def test_preseason_zeros_are_null():
    zeros = {
        h: "0"
        for h in [
            "sos", "ncsos", "consos", "Opp OE", "Opp DE", "Con Adj OE",
            "Con Adj DE", "Qual O", "Qual D", "Qual Barthag", "Qual Games",
            "FUN", "ConPF", "ConPA", "ConPoss", "ConOE", "ConDE", "Conf Win%",
            "WAB", "Fun Rk",
        ]
    }  # fmt: skip
    row = one_row(
        "team_results",
        record="0-0",
        **{"Con Rec.": "0-0", "ConSOSRemain": "0.8"} | zeros,
    )
    for name in [
        "sos", "nc_sos", "conf_sos", "opp_oe", "opp_de", "conf_adj_oe",
        "conf_adj_de", "qual_oe", "qual_de", "qual_barthag", "fun", "conf_pts",
        "conf_opp_pts", "conf_poss", "conf_oe", "conf_de", "conf_win_pct",
    ]:  # fmt: skip
        assert row[name] is None, name
    # counts and WAB are really 0; projections are there before any games
    assert (row["wins"], row["losses"], row["qual_games"], row["wab"]) == (0, 0, 0, 0)
    assert row["proj_sos"] == 0.81
    assert row["conf_sos_remain"] == 0.8


def test_winless_in_conference_is_zero():
    row = one_row("team_results", **{"Con Rec.": "0-18", "Conf Win%": "0"})
    assert row["conf_win_pct"] == 0
    assert row["conf_pts"] == 1719


def test_four_factors():
    rows = torvik.parse(csv_text("fffinal"), "fffinal", SEASON)
    row = rows[0]
    assert set(row) == {name for name, _ in torvik.columns(torvik.FOUR_FACTORS)} - {
        "as_of_date"
    }
    # percentages are fractions, without the float noise
    assert row["efg_pct"] == 0.403
    assert row["opp_efg_pct"] == 0.413
    assert row["opp_ast_rate"] == 0.573
    # the unlabeled columns
    assert row["blk_pct"] == 0.583
    assert row["opp_blk_pct"] == 0.593


@pytest.mark.parametrize(
    "file, text",
    [
        # torvik's bot check, which is also what a 404 returns
        ("team_results", "<!DOCTYPE html>\n<title>Verifying Browser...</title>\n"),
        ("team_results", ""),
        # a changed header
        ("fffinal", csv_text("fffinal").replace("eFG% Def", "eFG% D", 1)),
        ("team_results", csv_text("team_results").replace(",adjt", ",tempo", 1)),
        # too few teams
        ("team_results", csv_text("team_results", teams=250)),
        # a column more than the header
        ("fffinal", csv_text("fffinal", row=FOUR_FACTORS_ROW + ["1"])),
        # not a number, not a record, a fractional count, no team name
        ("fffinal", csv_text("fffinal", row=["A", "x", *FOUR_FACTORS_ROW[2:]])),
        ("team_results", csv_text("team_results").replace("37-3", "37", 1)),
        ("team_results", csv_text("team_results").replace("26.0", "26.5", 1)),
        ("team_results", csv_text("team_results").replace(",B10,", ",,", 1)),
    ],
)
def test_bad_csv_fails(file, text):
    with pytest.raises(ValueError):
        torvik.parse(text, file, SEASON)


class FakeFetcher:
    def __init__(self, files):
        self.files = files
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        return self.files.get(path)


def test_season_files_fetch_and_reuse(tmp_path):
    fetcher = FakeFetcher(
        {
            "/2026_team_results.csv": csv_text("team_results"),
            "/2026_fffinal.csv": csv_text("fffinal"),
        }
    )
    files = torvik.season_files(fetcher, tmp_path, SEASON, TODAY, refresh=False)
    assert fetcher.paths == ["/2026_team_results.csv", "/2026_fffinal.csv"]
    assert files["fffinal"][0] == TODAY
    raw = tmp_path / "ncaam/raw/torvik/2026/four_factors/2026-10-11.csv.gz"
    with gzip.open(raw, "rt") as f:
        assert f.read() == csv_text("fffinal")

    # a past season is fetched once
    torvik.season_files(fetcher, tmp_path, SEASON, date(2026, 10, 12), refresh=False)
    assert len(fetcher.paths) == 2
    # the current one every run, kept under each day
    torvik.season_files(fetcher, tmp_path, SEASON, date(2026, 10, 12), refresh=True)
    assert len(fetcher.paths) == 4
    assert len(list(raw.parent.glob("*.csv.gz"))) == 2


def test_missing_file_is_skipped(tmp_path):
    # the four factors before the season starts are a 404
    fetcher = FakeFetcher({"/2027_team_results.csv": csv_text("team_results")})
    files = torvik.season_files(fetcher, tmp_path, 2027, TODAY, refresh=True)
    assert list(files) == ["team_results"]
    paths = torvik.build_season(tmp_path, 2027, files)
    assert [p.parent.parent.name for p in paths] == ["torvik_team_results"]


def test_a_bad_file_is_not_saved(tmp_path):
    good = csv_text("team_results")
    raw = torvik.raw_dir(tmp_path, SEASON, "team_results")
    fetcher = FakeFetcher({"/2026_team_results.csv": good})
    torvik.season_files(fetcher, tmp_path, SEASON, TODAY, refresh=True)

    fetcher.files["/2026_team_results.csv"] = "<html>Verifying Browser...</html>"
    with pytest.raises(ValueError):
        torvik.season_files(fetcher, tmp_path, SEASON, date(2026, 10, 12), True)
    # the good one is still the latest
    assert [p.name for p in raw.iterdir()] == ["2026-10-11.csv.gz"]
    assert torvik.latest_file(tmp_path, SEASON, "team_results") == (TODAY, good)


def test_build_season(tmp_path):
    files = {
        "team_results": (date(2026, 4, 1), csv_text("team_results")),
        "fffinal": (date(2026, 4, 7), csv_text("fffinal")),
    }
    paths = torvik.build_season(tmp_path, SEASON, files)
    assert paths == [
        dataset_path(tmp_path / "ncaam/torvik", "torvik_team_results", SEASON),
        dataset_path(tmp_path / "ncaam/torvik", "torvik_four_factors", SEASON),
    ]
    rel = duckdb.default_connection().sql(
        f"SELECT * FROM read_parquet('{paths[1]}', hive_partitioning = false)"
    )
    assert rel.count("*").fetchall()[0] == (341,)
    assert rel.select("as_of_date::VARCHAR").distinct().fetchall() == [("2026-04-07",)]
    types = {c: str(t) for c, t in zip(rel.columns, rel.types, strict=True)}
    assert types["season"] == "INTEGER"
    assert types["team"] == "VARCHAR"
    assert types["efg_pct"] == "DOUBLE"
    assert types["as_of_date"] == "DATE"
    # no NBA key columns, which the NBA integrity check would look up
    assert not any(c.endswith("_id") for c in rel.columns)


def test_duplicate_team_writes_nothing(tmp_path):
    text = csv_text("fffinal").replace("Team 1,", "Team 0,", 1)
    with pytest.raises(ValueError, match="duplicate"):
        torvik.build_season(tmp_path, SEASON, {"fffinal": (TODAY, text)})
    assert not (tmp_path / "ncaam" / "torvik").exists()


class FlakyResponse:
    def __init__(self, error, url=None):
        self.error = error
        self.url = url

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        if self.error:
            raise self.error
        return b"ok"


def fetcher_with(monkeypatch, *responses):
    """a Fetcher whose requests get `responses` in turn (an exception is raised)"""
    queue = list(responses)

    def urlopen(req, timeout):
        r = queue.pop(0)
        if isinstance(r, urllib.error.HTTPError):
            raise r
        # a str is where the request was redirected
        if isinstance(r, str):
            return FlakyResponse(None, torvik.BASE_URL + r)
        return FlakyResponse(r, req.full_url)

    monkeypatch.setattr(torvik.urllib.request, "urlopen", urlopen)
    return torvik.Fetcher(delay=0, sleep=lambda s: None, clock=lambda: 0.0)


def http_error(code, body=b""):
    return urllib.error.HTTPError("u", code, "x", Message(), io.BytesIO(body))


def test_fetcher_retries_a_truncated_response(monkeypatch):
    truncated = http.client.IncompleteRead(b"x", 10)
    retries = [truncated] * (torvik.ATTEMPTS - 1)
    assert fetcher_with(monkeypatch, *retries, None).get("/a") == "ok"
    with pytest.raises(http.client.IncompleteRead):
        fetcher_with(monkeypatch, *retries, truncated).get("/a")


def test_fetcher_redirect_is_none_for_a_csv_only(monkeypatch):
    # torvik redirects a CSV it doesn't have to its home page
    assert fetcher_with(monkeypatch, "/").get("/2027_fffinal.csv") is None
    # a snapshot isn't recorded as missing: the run fails instead
    with pytest.raises(torvik.Redirected):
        fetcher_with(monkeypatch, "/").get_bytes("/a.zip")


def test_a_file_that_was_there_is_never_missing(tmp_path):
    fetcher = FakeFetcher({"/2026_team_results.csv": csv_text("team_results")})
    torvik.season_files(fetcher, tmp_path, SEASON, TODAY, refresh=True)
    del fetcher.files["/2026_team_results.csv"]
    with pytest.raises(ValueError, match="team_results for 2026 is gone"):
        torvik.season_files(fetcher, tmp_path, SEASON, date(2026, 10, 12), True)


def test_fetcher_404_is_none(monkeypatch):
    assert fetcher_with(monkeypatch, http_error(404)).get("/a") is None
    # other HTTP errors aren't retried
    with pytest.raises(urllib.error.HTTPError):
        fetcher_with(monkeypatch, http_error(500), None).get("/a")


def snapshot(teams=341, record="10-2", **values):
    """a time machine snapshot: gzipped JSON rows, with numbers as numbers"""
    row = dict(TEAM_RESULTS_ROW) | {"record": record} | values
    out = []
    for i in range(teams):
        r: list = []
        for v in row.values():
            try:
                r.append(int(v))
            except ValueError:
                try:
                    r.append(float(v))
                except ValueError:
                    r.append(v)
        r[1] = f"Team {i}"
        out.append(r)
    return gzip.compress(json.dumps(out).encode())


def test_parse_daily():
    rows = torvik.parse_daily(snapshot(), SEASON, date(2026, 1, 5))
    assert len(rows) == 341
    row = rows[0]
    assert row["date"] == date(2026, 1, 5)
    assert row["team"] == "Team 0"
    assert (row["wins"], row["losses"]) == (10, 2)
    assert row["qual_games"] == 26
    assert row["adj_oe"] == 129.5
    assert set(row) == {name for name, _ in torvik.DAILY_COLUMNS}


@pytest.mark.parametrize(
    "data",
    [
        b"<!DOCTYPE html><title>Verifying Browser...</title>",
        gzip.compress(b"not json"),
        gzip.compress(b'{"a": 1}'),
        snapshot(teams=100),
        snapshot(adjoe="x"),
    ],
)
def test_bad_snapshot_fails(data):
    with pytest.raises(ValueError):
        torvik.parse_daily(data, SEASON, date(2026, 1, 5))


def bundle_csv(days, teams=341, **values):
    """a bundle's CSV: `teams` rows for each of `days`"""
    row = list((dict(TEAM_RESULTS_ROW) | values).values())
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(torvik.BUNDLE_HEADER)
    for day in days:
        for i in range(teams):
            w.writerow([f"{day:%Y%m%d}", row[0], f"Team {i}", *row[2:]])
    return out.getvalue()


def zipped(text):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{SEASON}_team_results_daily.csv", text)
    return data.getvalue()


def bundle(days, **kwargs):
    """a season's bundle: its CSV, zipped"""
    return zipped(bundle_csv(days, **kwargs))


class FakeBundle:
    """serves a bundle with `days`, or a 404 if `days` is None"""

    def __init__(self, days, data=None):
        self.days = None if days is None else set(days)
        self.data = data
        self.paths = []

    def get_bytes(self, path):
        self.paths.append(path)
        if self.data is not None:
            return self.data
        return None if self.days is None else bundle(sorted(self.days))


def test_season_days():
    days = torvik.season_days(2026)
    assert (days[0], days[-1]) == (date(2025, 11, 1), date(2026, 4, 15))
    assert torvik.bundle_path(2026) == (
        "/timemachine/bundles/2026_team_results_daily.zip"
    )


def test_split_bundle():
    days = [date(2025, 11, 3), date(2025, 11, 4)]
    split = torvik.split_bundle(bundle(days), SEASON)
    assert list(split) == days
    text = split[date(2025, 11, 4)]
    lines = text.splitlines()
    assert lines[0] == ",".join(torvik.BUNDLE_HEADER)
    assert len(lines) == 342
    assert all(line.startswith("20251104,") for line in lines[1:])
    rows = torvik.parse_day(text, SEASON, date(2025, 11, 4))
    assert len(rows) == 341
    row = rows[0]
    assert row["date"] == date(2025, 11, 4)
    assert row["team"] == "Team 0"
    assert (row["wins"], row["losses"]) == (37, 3)
    assert row["qual_games"] == 26
    assert row["adj_oe"] == 129.5
    assert set(row) == {name for name, _ in torvik.DAILY_COLUMNS}


@pytest.mark.parametrize(
    "data",
    [
        b"<!DOCTYPE html><title>Verifying Browser...</title>",
        torvik.ZIP_MAGIC + b"not a zip",
        zipped(bundle_csv([date(2025, 11, 3)]).replace("adjt", "adjT")),
        zipped(bundle_csv([date(2025, 11, 3)]).replace("\n2025", "\nNov 2025")),
    ],
)
def test_bad_bundle_fails(data):
    with pytest.raises(ValueError):
        torvik.split_bundle(data, SEASON)


@pytest.mark.parametrize(
    "text",
    [
        bundle_csv([date(2025, 11, 3)], teams=100),
        bundle_csv([date(2025, 11, 3)], adjoe="x"),
        bundle_csv([date(2025, 11, 3), date(2025, 11, 4)]),
        bundle_csv([date(2025, 11, 3)]).replace("date,", "day,", 1),
    ],
)
def test_bad_day_fails(text):
    with pytest.raises(ValueError):
        torvik.parse_day(text, SEASON, date(2025, 11, 3))


def test_fetch_days(tmp_path):
    # the season so far: snapshots from Nov 3; Nov 8's isn't published yet
    today = date(2025, 11, 9)
    fetcher = FakeBundle([date(2025, 11, d) for d in range(3, 8)])
    assert torvik.fetch_days(fetcher, tmp_path, SEASON, today) == 5
    assert fetcher.paths == [torvik.bundle_path(SEASON)]
    directory = torvik.daily_dir(tmp_path, SEASON)
    with gzip.open(directory / "2025-11-03.csv.gz", "rt") as f:
        assert f.read() == bundle_csv([date(2025, 11, 3)])
    # the old absent days are recorded, Nov 8 will be looked for again
    assert torvik.missing_days(tmp_path, SEASON) == {
        date(2025, 11, 1): "absent",
        date(2025, 11, 2): "absent",
    }
    assert (directory / "missing.txt").read_text() == (
        "2025-11-01 absent\n2025-11-02 absent\n"
    )

    # Nov 8's is out now, and a saved day isn't rewritten from a revised bundle
    assert fetcher.days is not None
    fetcher.days.add(date(2025, 11, 8))
    fetcher.data = None
    (directory / "2025-11-03.csv.gz").write_bytes(b"kept")
    assert torvik.fetch_days(fetcher, tmp_path, SEASON, date(2025, 11, 10)) == 1
    assert (directory / "2025-11-03.csv.gz").read_bytes() == b"kept"
    assert (directory / "2025-11-08.csv.gz").exists()

    # with nothing missing, there's no request
    fetcher.paths = []
    (directory / "2025-11-09.csv.gz").write_bytes(b"")
    assert torvik.fetch_days(fetcher, tmp_path, SEASON, date(2025, 11, 10)) == 0
    assert fetcher.paths == []


def test_fetch_days_keeps_the_old_json_days(tmp_path):
    directory = torvik.daily_dir(tmp_path, SEASON)
    directory.mkdir(parents=True)
    (directory / "2025-11-01.json.gz").write_bytes(snapshot())
    (directory / "missing.txt").write_text("2025-11-02 404\n")
    fetcher = FakeBundle([date(2025, 11, d) for d in range(1, 5)])
    assert torvik.fetch_days(fetcher, tmp_path, SEASON, date(2025, 11, 5)) == 2
    assert sorted(p.name for p in directory.iterdir()) == [
        "2025-11-01.json.gz",
        "2025-11-03.csv.gz",
        "2025-11-04.csv.gz",
        "missing.txt",
    ]
    path = torvik.build_daily(tmp_path, SEASON)
    dates = duckdb.execute(
        f"SELECT date::VARCHAR, count(*) FROM read_parquet('{path}') GROUP BY 1 ORDER BY 1"
    ).fetchall()
    assert dates == [("2025-11-01", 341), ("2025-11-03", 341), ("2025-11-04", 341)]


def test_fetch_days_without_a_bundle(tmp_path):
    fetcher = FakeBundle(None)
    assert torvik.fetch_days(fetcher, tmp_path, SEASON, date(2025, 11, 2)) == 0
    assert torvik.missing_days(tmp_path, SEASON) == {}


def test_fetch_days_before_the_first_season(tmp_path):
    fetcher = FakeBundle([])
    assert torvik.fetch_days(fetcher, tmp_path, 2009, date(2026, 10, 11)) == 0
    assert fetcher.paths == []


def test_corrupt_snapshot():
    # gzip that fails its CRC check, like torvik's 2013-03-17
    corrupt = snapshot()[:-8] + bytes(8)
    with pytest.raises(torvik.CorruptSnapshot):
        torvik.parse_daily(corrupt, SEASON, date(2025, 11, 1))


def test_a_bad_bundle_saves_nothing(tmp_path):
    fetcher = FakeBundle([], data=b"<html>Verifying Browser...</html>")
    with pytest.raises(ValueError):
        torvik.fetch_days(fetcher, tmp_path, SEASON, date(2025, 11, 2))
    assert not torvik.daily_dir(tmp_path, SEASON).exists()


def test_build_daily(tmp_path):
    assert torvik.build_daily(tmp_path, SEASON) is None
    days = [date(2025, 11, 3), date(2025, 11, 4)]
    torvik.fetch_days(FakeBundle(days), tmp_path, SEASON, date(2025, 11, 5))
    path = torvik.build_daily(tmp_path, SEASON)
    assert path == dataset_path(
        tmp_path / "ncaam/torvik", "torvik_ratings_daily", SEASON
    )
    rel = duckdb.default_connection().sql(
        f"SELECT * FROM read_parquet('{path}', hive_partitioning = false)"
    )
    assert rel.count("*").fetchall()[0] == (682,)
    assert rel.columns[:4] == ["season", "date", "team", "conf"]
    types = {c: str(t) for c, t in zip(rel.columns, rel.types, strict=True)}
    assert types["date"] == "DATE"
    assert types["wins"] == "INTEGER"
    assert "as_of_date" not in types


def test_snapshots_use_current_names():
    data = gzip.compress(
        json.dumps(
            [
                [1, "North Carolina St." if i == 0 else f"Team {i}"]
                + json.loads(gzip.decompress(snapshot(teams=1)))[0][2:]
                for i in range(341)
            ]
        ).encode()
    )
    rows = torvik.parse_daily(data, 2015, date(2015, 1, 31))
    assert rows[0]["team"] == "N.C. State"
    # every old name maps to a current one, which isn't itself renamed
    names = torvik.current_names()
    assert names["IPFW"] == names["Fort Wayne"] == "Purdue Fort Wayne"
    assert not set(names.values()) & set(names)


def test_next_seasons_preseason_is_dropped(tmp_path):
    # after the title game, 2020-2023's snapshots are the next preseason
    directory = torvik.daily_dir(tmp_path, SEASON)
    directory.mkdir(parents=True)
    (directory / "2026-04-06.json.gz").write_bytes(snapshot())
    (directory / "2026-04-07.json.gz").write_bytes(
        snapshot(record="0-0", **{"Con Rec.": "0-0"})
    )
    # but this season's own preseason is kept
    (directory / "2025-11-01.json.gz").write_bytes(
        snapshot(record="0-0", **{"Con Rec.": "0-0"})
    )
    path = torvik.build_daily(tmp_path, SEASON)
    dates = duckdb.execute(
        f"SELECT DISTINCT date::VARCHAR FROM read_parquet('{path}') ORDER BY 1"
    ).fetchall()
    assert dates == [("2025-11-01",), ("2026-04-06",)]


def test_fetcher_prints_an_errors_body(monkeypatch, capsys):
    error = http_error(403, b"<title>Verifying Browser...</title>")
    with pytest.raises(urllib.error.HTTPError):
        fetcher_with(monkeypatch, error).get("/2027_team_results.csv")
    assert "HTTP 403 for /2027_team_results.csv: '<title>Verifying Browser" in (
        capsys.readouterr().out
    )
