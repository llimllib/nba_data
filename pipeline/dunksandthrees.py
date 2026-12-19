"""
Fetch and parse dunksandthrees.com's public EPM tables, and build

    nba/dunksandthrees/epm/season=<season>/data.parquet
    nba/dunksandthrees/epm_predictive/season=<season>/data.parquet
    nba/dunksandthrees/epm_daily/season=<season>/data.parquet
    nba/dunksandthrees/epm_predictive_daily/season=<season>/data.parquet
    nba/dunksandthrees/team_epm/season=<season>/data.parquet
    nba/dunksandthrees/team_epm_daily/season=<season>/data.parquet

`epm` is season ("actual") EPM, one row per player and season type, from
/epm/actual for the regular season and ?seasontype=4 for the playoffs.
`epm_predictive` is the site's predictive EPM, one row per player, from
/epm: a prediction as of a date, recomputed daily, so the file holds the
latest one. `epm` keeps only players who played (the site also lists
rostered players with no games and no EPM); `epm_predictive` keeps everyone
in the season's player_seasons, which includes rostered players who haven't
played, read from out/ or else from the bucket. `epm_daily` and
`epm_predictive_daily` are the same with a row for every day we fetched
the page, for the current season only, so a player's EPM can be followed
through the season. `team_epm` is the site's team ratings, from /ratings:
EPM weighted by each team's expected minutes, one row per team as of the
latest day, and `team_epm_daily` the same for every day fetched.

usage: python -m pipeline.dunksandthrees [--out out] [--no-fetch]

Only the site's current season is public: other seasons redirect to a
subscribe page. So there's no backfill, and we fetch the default pages and
take the season from their data. The regular-season page decides which
season's EPM is written; the playoffs page is only used if it's for the same
season (between seasons it may still show the previous playoffs, whose file
is already final). The predictive page is written for its own season unless
it's behind the regular-season page: it moves on to a new season before the
season pages do, which stay on the last season until the first games. When
the site moves on to a new season, the previous season's files stay as they
were last written.

The pages are SvelteKit apps with their data embedded as a javascript
object literal. The season pages have `data:{stats:[[...], ...],k:{season:0,
...}, ...}`: rows as arrays, and `k` mapping column names to indexes. The
predictive page has `{type:"data",data:{date:"2026-06-13",stats:[{...},
...], season:2026, ...}}`: rows as objects. That format changes from time to
time, so the parser accepts only the literal syntax it knows, and the rows
are validated before anything is written. Raw pages are kept, gzipped, even
when parsing fails (under unparsed-<date>/), at

    nba/raw/dunksandthrees/<season>/epm_<season_type>.html.gz
    nba/raw/dunksandthrees/<season>/epm_<season_type>/<date>.html.gz
    nba/raw/dunksandthrees/<season>/epm_predictive/<date>.html.gz
    nba/raw/dunksandthrees/<season>/epm_team_ratings/<date>.html.gz

The ratings page embeds other dates' and seasons' ratings when asked for
them (?date=, ?season=), but shows them only to subscribers, and the
site's terms forbid scraping subscriber-only content. So we fetch only
the default page, today's ratings, which is free, and refuse a page
without `has_access:1`. Its "Next Game" ratings are subscriber-only too
(the `*_next` columns, absent without `next_access`).

The daily datasets are built from every saved day, so CI downloads the
season's raw pages first. The season pages have no date of their own, so
their day is the day they were fetched (Eastern); the predictive pages
have the site's date.
"""

import argparse
import gzip
import re
import traceback
import urllib.request
from datetime import date
from pathlib import Path

import duckdb
import pyarrow as pa

from .catalog import URL
from .output import check_keys, dataset_path, write_atomic, write_parquet
from .seasons import current_season, today_eastern

BASE_URL = "https://dunksandthrees.com"
USER_AGENT = "nba_data (https://github.com/llimllib/nba_data)"
RAW_DIR = Path("nba/raw/dunksandthrees")
OUT_DIR = Path("nba/dunksandthrees")
STATS_DIR = Path("nba/stats")

# our season type -> the site's seasontype parameter and value in the data
SEASON_TYPES = {"regular_season": 2, "playoffs": 4}


# the javascript literal parser's constants -> their values
JS_WORDS = {
    "true": True,
    "false": False,
    "null": None,
    "void 0": None,
    "!0": True,
    "!1": False,
    "NaN": float("nan"),
    "Infinity": float("inf"),
    "-Infinity": float("-inf"),
}
JS_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
}


class JSLiteralError(ValueError):
    pass


class JSLiteral:
    """
    A parser for the subset of javascript object literals SvelteKit embeds
    (devalue's output): objects with bare or quoted keys, arrays, strings,
    numbers (`.5`, `-.5`, `1e-5`), true/false/null, `void 0` (undefined, read
    as None), `!0`/`!1`, NaN and Infinity. Anything else raises
    JSLiteralError, so a format change fails loudly
    """

    NUMBER = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
    KEY = re.compile(r"[A-Za-z_$][\w$]*")

    def __init__(self, text: str, pos: int = 0):
        self.s = text
        self.i = pos

    def error(self, msg: str) -> JSLiteralError:
        return JSLiteralError(f"{msg} at {self.i}: {self.s[self.i : self.i + 40]!r}")

    def value(self):
        c = self.s[self.i : self.i + 1]
        if c == "{":
            return self.object()
        if c == "[":
            return self.array()
        if c in "\"'":
            return self.string()
        if m := self.NUMBER.match(self.s, self.i):
            self.i = m.end()
            text = m.group()
            return float(text) if any(ch in text for ch in ".eE") else int(text)
        for word, val in JS_WORDS.items():
            if self.s.startswith(word, self.i):
                self.i += len(word)
                return val
        raise self.error("unexpected value")

    def expect(self, c: str) -> None:
        if self.s[self.i : self.i + 1] != c:
            raise self.error(f"expected {c!r}")
        self.i += 1

    def object(self) -> dict:
        self.expect("{")
        obj = {}
        while self.s[self.i : self.i + 1] != "}":
            if obj:
                self.expect(",")
            if self.s[self.i : self.i + 1] in "\"'":
                key = self.string()
            elif m := self.KEY.match(self.s, self.i):
                key = m.group()
                self.i = m.end()
            else:
                raise self.error("expected a key")
            self.expect(":")
            obj[key] = self.value()
        self.i += 1
        return obj

    def array(self) -> list:
        self.expect("[")
        arr = []
        while self.s[self.i : self.i + 1] != "]":
            if arr:
                self.expect(",")
            arr.append(self.value())
        self.i += 1
        return arr

    def string(self) -> str:
        quote = self.s[self.i]
        self.i += 1
        out = []
        while True:
            if self.i >= len(self.s):
                raise self.error("unterminated string")
            c = self.s[self.i]
            if c == quote:
                self.i += 1
                return "".join(out)
            if c == "\\":
                e = self.s[self.i + 1 : self.i + 2]
                if e == "u":
                    if self.s[self.i + 2 : self.i + 3] == "{":
                        end = self.s.index("}", self.i)
                        out.append(chr(int(self.s[self.i + 3 : end], 16)))
                        self.i = end + 1
                        continue
                    out.append(chr(int(self.s[self.i + 2 : self.i + 6], 16)))
                    self.i += 6
                    continue
                if e == "x":
                    out.append(chr(int(self.s[self.i + 2 : self.i + 4], 16)))
                    self.i += 4
                    continue
                out.append(JS_ESCAPES.get(e, e))
                self.i += 2
                continue
            out.append(c)
            self.i += 1


def page_data(html: str) -> dict:
    """
    The page's EPM data: the object holding `stats`, `k`, `season` and
    `seasontype`. Raises ValueError if it isn't there
    """
    start = html.find("data:{stats:[")
    if start == -1:
        raise ValueError("dunksandthrees: no `data:{stats:[` in the page")
    data = JSLiteral(html, start + len("data:")).object()
    missing = {"stats", "k", "season", "seasontype"} - data.keys()
    if missing:
        raise ValueError(f"dunksandthrees: page data has no {sorted(missing)}")
    return data


# the page's columns we keep -> our name and type. Everything else (names,
# abbreviations, the *_attr z-scores, ranks and percentiles) is left out:
# names come from the lookup tables, and ranks are a query away
COLUMNS = {
    "player_id": ("player_id", "VARCHAR"),
    "team_id": ("team_id", "VARCHAR"),
    "age": ("age", "INTEGER"),
    "pos_text": ("position", "VARCHAR"),
    "rookie_year": ("rookie_year", "INTEGER"),
    "inches": ("height_inches", "INTEGER"),
    "weight": ("weight", "INTEGER"),
    "gp": ("gp", "INTEGER"),
    "start": ("gs", "INTEGER"),
    "roster_games": ("roster_games", "INTEGER"),
    "mp": ("min", "DOUBLE"),
    "mpg": ("min_per_game", "DOUBLE"),
    "off": ("o_epm", "DOUBLE"),
    "def": ("d_epm", "DOUBLE"),
    "tot": ("epm", "DOUBLE"),
    "ewins": ("ewins", "DOUBLE"),
    "usg": ("usg_pct", "DOUBLE"),
    "tspct": ("ts_pct", "DOUBLE"),
    "efg": ("efg_pct", "DOUBLE"),
    "fgpct_rim": ("fg_pct_rim", "DOUBLE"),
    "fgpct_mid": ("fg_pct_mid", "DOUBLE"),
    "fg2pct": ("fg2_pct", "DOUBLE"),
    "fg3pct": ("fg3_pct", "DOUBLE"),
    "ftpct": ("ft_pct", "DOUBLE"),
    "orbpct": ("oreb_pct", "DOUBLE"),
    "drbpct": ("dreb_pct", "DOUBLE"),
    "astpct": ("ast_pct", "DOUBLE"),
    "topct": ("tov_pct", "DOUBLE"),
    "stlpct": ("stl_pct", "DOUBLE"),
    "blkpct": ("blk_pct", "DOUBLE"),
    "fga_rim_75": ("fga_rim_per_75", "DOUBLE"),
    "fga_mid_75": ("fga_mid_per_75", "DOUBLE"),
    "fg3a_75": ("fg3a_per_75", "DOUBLE"),
    "fta_75": ("fta_per_75", "DOUBLE"),
    "fga_75": ("fga_per_75", "DOUBLE"),
}

# the page is useless without these columns, so a missing one fails the
# build; any other missing column is NULL, with a warning. Every row needs
# a value for NOT_NULL; players with few minutes have no EPM
REQUIRED = {
    "season",
    "seasontype",
    "player_id",
    "team_id",
    "gp",
    "mp",
    "off",
    "def",
    "tot",
}
NOT_NULL = {"season", "seasontype", "player_id", "team_id", "gp", "mp"}

EPM_COLUMNS = [
    ("season", "INTEGER"),
    ("season_type", "VARCHAR"),
    *COLUMNS.values(),
]
EPM_DAILY_COLUMNS = [EPM_COLUMNS[0], ("as_of_date", "DATE"), *EPM_COLUMNS[1:]]

# more rows than this means we're not reading what we think we are
MAX_ROWS = 1000


def convert(value, type_: str):
    if value is None or value == "":
        return None
    if type_ == "VARCHAR":
        # ids come as numbers; never through a float
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError(f"{value!r} isn't an id")
            value = int(value)
        return str(value)
    if type_ == "BOOLEAN":
        # devalue writes booleans as !0/!1, the site's database as 0/1
        if value not in (0, 1):
            raise ValueError(f"{value!r} isn't a boolean")
        return bool(value)
    if type_ == "INTEGER":
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{value!r} isn't an integer")
        return int(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    raise ValueError(f"{value!r} isn't a number")


def epm_rows(data: dict, season_type: str) -> list[dict]:
    """
    The page data's rows as dicts of our columns. Raises ValueError if the
    data isn't as expected, so nothing is written from a changed page
    """
    keys: dict = data["k"]
    seasontype = SEASON_TYPES[season_type]
    if data["seasontype"] != seasontype:
        raise ValueError(
            f"dunksandthrees {season_type}: page is for seasontype "
            f"{data['seasontype']}, expected {seasontype}"
        )
    missing = REQUIRED - keys.keys()
    if missing:
        raise ValueError(f"dunksandthrees {season_type}: no {sorted(missing)} column")
    absent = sorted(c for c in COLUMNS if c not in keys)
    if absent:
        print(f"dunksandthrees: {season_type}: columns missing, left NULL: {absent}")
    if len(data["stats"]) > MAX_ROWS:
        raise ValueError(
            f"dunksandthrees {season_type}: {len(data['stats'])} rows, expected at "
            f"most {MAX_ROWS}"
        )

    rows = []
    for raw in data["stats"]:
        if not isinstance(raw, list) or len(raw) <= max(keys.values()):
            raise ValueError(
                f"dunksandthrees {season_type}: malformed row {raw!r:.200}"
            )
        get = {name: raw[i] for name, i in keys.items()}
        if (get["season"], get["seasontype"]) != (data["season"], seasontype):
            raise ValueError(
                f"dunksandthrees {season_type}: row for season {get['season']} "
                f"type {get['seasontype']} on the page for {data['season']}"
            )
        row = {"season": data["season"], "season_type": season_type}
        for col, (name, type_) in COLUMNS.items():
            try:
                row[name] = convert(get.get(col), type_)
            except ValueError as e:
                raise ValueError(
                    f"dunksandthrees {season_type} player {get['player_id']}: {col} {e}"
                ) from e
        nulls = [c for c in NOT_NULL if get[c] is None]
        if nulls:
            raise ValueError(
                f"dunksandthrees {season_type}: row with no {sorted(nulls)}: {raw!r:.200}"
            )
        rows.append(row)
    return rows


def played(rows: list[dict]) -> list[dict]:
    """
    Only players who played. The season pages also list rostered players
    who haven't (gp = 0), who have no season EPM, and coaches who were
    players under their player id, with a game and no minutes (J.J. Redick,
    2027, perhaps for a technical), who aren't in player_seasons
    """
    return [r for r in rows if r["gp"] and r["min"]]


# --- predictive EPM ----------------------------------------------------------

PREDICTIVE_START = '{type:"data",data:{date'

# the predictive page's columns we keep -> our name and type. Every stat is
# the site's prediction, so the names have no prefix
PREDICTIVE_COLUMNS = {
    "player_id": ("player_id", "VARCHAR"),
    "team_id": ("team_id", "VARCHAR"),
    "age": ("age", "INTEGER"),
    "position": ("position", "VARCHAR"),
    "rookie_year": ("rookie_year", "INTEGER"),
    "inches": ("height_inches", "INTEGER"),
    "weight": ("weight", "INTEGER"),
    "off": ("o_epm", "DOUBLE"),
    "def": ("d_epm", "DOUBLE"),
    "tot": ("epm", "DOUBLE"),
    "tot_change": ("epm_change", "DOUBLE"),
    "p_pct_start": ("start_pct", "DOUBLE"),
    "p_t_poss_48": ("poss_per_48", "DOUBLE"),
    "p_mp_48": ("min_per_48", "DOUBLE"),
    "p_usg": ("usg_pct", "DOUBLE"),
    "p_pts_100": ("pts_per_100", "DOUBLE"),
    "p_tspct": ("ts_pct", "DOUBLE"),
    "p_efg": ("efg_pct", "DOUBLE"),
    "p_fga_rim_100": ("fga_rim_per_100", "DOUBLE"),
    "p_fga_mid_100": ("fga_mid_per_100", "DOUBLE"),
    "p_fg2a_100": ("fg2a_per_100", "DOUBLE"),
    "p_fg3a_100": ("fg3a_per_100", "DOUBLE"),
    "p_fta_100": ("fta_per_100", "DOUBLE"),
    "p_fgpct_rim": ("fg_pct_rim", "DOUBLE"),
    "p_fgpct_mid": ("fg_pct_mid", "DOUBLE"),
    "p_fg2pct": ("fg2_pct", "DOUBLE"),
    "p_fg3pct": ("fg3_pct", "DOUBLE"),
    "p_ftpct": ("ft_pct", "DOUBLE"),
    "p_ast_100": ("ast_per_100", "DOUBLE"),
    "p_tov_100": ("tov_per_100", "DOUBLE"),
    "p_orb_100": ("oreb_per_100", "DOUBLE"),
    "p_drb_100": ("dreb_per_100", "DOUBLE"),
    "p_stl_100": ("stl_per_100", "DOUBLE"),
    "p_blk_100": ("blk_per_100", "DOUBLE"),
}
PREDICTIVE_REQUIRED = {"season", "player_id", "team_id", "off", "def", "tot", "p_mp_48"}
PREDICTIVE_NOT_NULL = {"season", "player_id", "team_id"}

PREDICTIVE_EPM_COLUMNS = [
    ("season", "INTEGER"),
    ("as_of_date", "DATE"),
    *PREDICTIVE_COLUMNS.values(),
]


def predictive_data(html: str) -> dict:
    """
    The predictive page's data: the object holding `date`, `season` and
    `stats`. Raises ValueError if it isn't there
    """
    start = html.find(PREDICTIVE_START)
    if start == -1:
        raise ValueError(f"dunksandthrees: no `{PREDICTIVE_START}` in the page")
    data = JSLiteral(html, start + len('{type:"data",data:')).object()
    missing = {"date", "season", "stats"} - data.keys()
    if missing:
        raise ValueError(f"dunksandthrees: predictive data has no {sorted(missing)}")
    try:
        date.fromisoformat(data["date"])
    except (TypeError, ValueError) as e:
        raise ValueError(f"dunksandthrees: predictive date {data['date']!r}") from e
    return data


def predictive_rows(data: dict) -> list[dict]:
    """
    The predictive page's rows as dicts of our columns. Raises ValueError if
    the data isn't as expected
    """
    stats = data["stats"]
    if not isinstance(stats, list) or len(stats) > MAX_ROWS:
        raise ValueError(
            f"dunksandthrees predictive: expected at most {MAX_ROWS} rows, got "
            f"{len(stats) if isinstance(stats, list) else type(stats).__name__}"
        )
    absent = sorted(c for c in PREDICTIVE_COLUMNS if not any(c in r for r in stats))
    if stats and absent:
        print(f"dunksandthrees: predictive: columns missing, left NULL: {absent}")

    malformed = [r for r in stats if not isinstance(r, dict)]
    if malformed:
        raise ValueError(
            f"dunksandthrees predictive: malformed row {malformed[0]!r:.200}"
        )

    as_of = date.fromisoformat(data["date"])
    rows = []
    for raw in stats:
        missing = PREDICTIVE_REQUIRED - raw.keys()
        if missing:
            raise ValueError(f"dunksandthrees predictive: no {sorted(missing)} column")
        nulls = [c for c in PREDICTIVE_NOT_NULL if raw[c] is None]
        if nulls:
            raise ValueError(
                f"dunksandthrees predictive: row with no {sorted(nulls)}: {raw!r:.200}"
            )
        if raw["season"] != data["season"]:
            raise ValueError(
                f"dunksandthrees predictive: row for season {raw['season']} on the "
                f"page for {data['season']}"
            )
        row = {"season": data["season"], "as_of_date": as_of}
        for col, (name, type_) in PREDICTIVE_COLUMNS.items():
            try:
                row[name] = convert(raw.get(col), type_)
            except ValueError as e:
                raise ValueError(
                    f"dunksandthrees predictive player {raw['player_id']}: {col} {e}"
                ) from e
        rows.append(row)
    return rows


# --- team ratings ------------------------------------------------------------

TEAM_START = '{type:"data",data:{date:'

# the ratings page's columns we keep -> our name and type: its "Typical
# Rotation" ratings, which are free. Names, records, ranks, z-scores, the
# next game, the trend's line and the players behind each rating are left
# out, as are team_*_season, which the page doesn't show or explain
TEAM_COLUMNS = {
    "team_id": ("team_id", "VARCHAR"),
    "is_projection": ("is_projection", "BOOLEAN"),
    "team_epm": ("epm", "DOUBLE"),
    "team_oepm": ("o_epm", "DOUBLE"),
    "team_depm": ("d_epm", "DOUBLE"),
    "trend_chg": ("epm_change_10g", "DOUBLE"),
    "sos": ("sos", "DOUBLE"),
    "sos_opp_oepm": ("o_sos", "DOUBLE"),
    "sos_opp_depm": ("d_sos", "DOUBLE"),
    "sos_games": ("sos_games", "INTEGER"),
}
TEAM_REQUIRED = {"season", "asof_dt", "team_id", "team_epm", "team_oepm", "team_depm"}
TEAM_NOT_NULL = TEAM_REQUIRED

TEAM_EPM_COLUMNS = [
    ("season", "INTEGER"),
    ("as_of_date", "DATE"),
    *TEAM_COLUMNS.values(),
]

# there have been 29 or 30 teams; more means we're not reading what we
# think we are
MAX_TEAMS = 32


def team_data(html: str) -> dict:
    """
    The ratings page's data: the object holding `date`, `season` and
    `ratings`. Raises ValueError if it isn't there, or isn't the free page
    """
    start = html.find(TEAM_START)
    if start == -1:
        raise ValueError(f"dunksandthrees: no `{TEAM_START}` in the page")
    data = JSLiteral(html, start + len('{type:"data",data:')).object()
    missing = {"date", "season", "ratings", "has_access"} - data.keys()
    if missing:
        raise ValueError(f"dunksandthrees: team ratings data has no {sorted(missing)}")
    # the page carries subscriber-only dates' ratings too, with has_access:0
    if data["has_access"] != 1:
        raise ValueError(
            f"dunksandthrees: team ratings for {data['date']!r} are for subscribers"
        )
    try:
        date.fromisoformat(data["date"])
    except (TypeError, ValueError) as e:
        raise ValueError(f"dunksandthrees: team ratings date {data['date']!r}") from e
    return data


def team_rows(data: dict) -> list[dict]:
    """
    The ratings page's rows as dicts of our columns. Raises ValueError if the
    data isn't as expected
    """
    ratings = data["ratings"]
    if not isinstance(ratings, list) or not 0 < len(ratings) <= MAX_TEAMS:
        raise ValueError(
            f"dunksandthrees team ratings: expected 1 to {MAX_TEAMS} teams, got "
            f"{len(ratings) if isinstance(ratings, list) else type(ratings).__name__}"
        )
    malformed = [r for r in ratings if not isinstance(r, dict)]
    if malformed:
        raise ValueError(
            f"dunksandthrees team ratings: malformed row {malformed[0]!r:.200}"
        )
    absent = sorted(c for c in TEAM_COLUMNS if not any(c in r for r in ratings))
    if absent:
        print(f"dunksandthrees: team ratings: columns missing, left NULL: {absent}")

    as_of = date.fromisoformat(data["date"])
    rows = []
    for raw in ratings:
        missing = TEAM_REQUIRED - raw.keys()
        if missing:
            raise ValueError(
                f"dunksandthrees team ratings: no {sorted(missing)} column"
            )
        nulls = [c for c in TEAM_NOT_NULL if raw[c] is None]
        if nulls:
            raise ValueError(
                f"dunksandthrees team ratings: row with no {sorted(nulls)}: {raw!r:.200}"
            )
        if (raw["season"], raw["asof_dt"]) != (data["season"], data["date"]):
            raise ValueError(
                f"dunksandthrees team ratings: row for {raw['season']} as of "
                f"{raw['asof_dt']} on the page for {data['season']} as of {data['date']}"
            )
        row = {"season": data["season"], "as_of_date": as_of}
        for col, (name, type_) in TEAM_COLUMNS.items():
            try:
                row[name] = convert(raw.get(col), type_)
            except ValueError as e:
                raise ValueError(
                    f"dunksandthrees team ratings team {raw['team_id']}: {col} {e}"
                ) from e
        rows.append(row)
    return rows


# --- fetching and building ---------------------------------------------------

PAGES = {
    "regular_season": "/epm/actual",
    "playoffs": f"/epm/actual?seasontype={SEASON_TYPES['playoffs']}",
    "predictive": "/epm",
    # today's ratings only: other dates are for subscribers
    "team_ratings": "/ratings",
}

PA_TYPES = {
    "INTEGER": pa.int32(),
    "DOUBLE": pa.float64(),
    "VARCHAR": pa.string(),
    "DATE": pa.date32(),
    "BOOLEAN": pa.bool_(),
}


def fetch(page: str) -> str:
    path = PAGES[page]
    print(f"dunksandthrees: fetching {path}", flush=True)
    req = urllib.request.Request(BASE_URL + path, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read().decode("utf-8")


def raw_path(outdir: Path, season: int | str, page: str) -> Path:
    return outdir / RAW_DIR / str(season) / f"epm_{page}.html.gz"


def daily_raw_path(outdir: Path, season: int, page: str, as_of: str) -> Path:
    """one per day, for the daily datasets"""
    return outdir / RAW_DIR / str(season) / f"epm_{page}" / f"{as_of}.html.gz"


def saved_days(outdir: Path, season: int, page: str) -> list[tuple[date, Path]]:
    """a page's saved days for `season`, oldest first"""
    days = daily_raw_path(outdir, season, page, "x").parent.glob("*.html.gz")
    return sorted((date.fromisoformat(p.name.split(".")[0]), p) for p in days)


def save_raw(path: Path, html: str) -> None:
    def write(tmp):
        with gzip.open(tmp, "wt") as f:
            f.write(html)

    write_atomic(path, write)


def read_raw(path: Path) -> str:
    with gzip.open(path, "rt") as f:
        return f.read()


def fetch_page(outdir: Path, page: str, today: date, parse) -> dict:
    """
    Fetch a page and parse it with `parse`. A page we can't parse is saved
    under `unparsed-<today>/`, since we can't tell its season, before the
    error is raised; the caller saves the others
    """
    html = fetch(page)
    try:
        data = parse(html)
    except ValueError:
        save_raw(raw_path(outdir, f"unparsed-{today.isoformat()}", page), html)
        raise
    data["html"] = html
    return data


def saved_pages(outdir: Path) -> dict[int, dict[str, dict]]:
    """season -> season type -> page data, from every saved raw page"""
    seasons: dict[int, dict[str, dict]] = {}
    for season_dir in sorted((outdir / RAW_DIR).glob("[0-9][0-9][0-9][0-9]")):
        for season_type in SEASON_TYPES:
            path = raw_path(outdir, season_dir.name, season_type)
            if path.is_file():
                data = page_data(read_raw(path))
                seasons.setdefault(data["season"], {})[season_type] = data
    return seasons


def latest_predictive(outdir: Path, season: int) -> dict | None:
    """the newest saved predictive page's data for `season`, if any"""
    saved = saved_days(outdir, season, "predictive")
    return predictive_data(read_raw(saved[-1][1])) if saved else None


def write_table(
    outdir: Path, dataset: str, columns: list, rows: list[dict], keys: list[str]
) -> Path:
    table = pa.table(
        {name: pa.array([r[name] for r in rows], PA_TYPES[t]) for name, t in columns}
    )
    con = duckdb.connect()
    con.register("arrow", table)
    con.execute(
        f"CREATE TABLE {dataset} AS SELECT * FROM arrow ORDER BY {', '.join(keys)}"
    )
    check_keys(con, dataset, keys, f"dunksandthrees {dataset}")
    path = dataset_path(outdir / OUT_DIR, dataset, rows[0]["season"])
    write_parquet(con, dataset, path)
    print(f"dunksandthrees: wrote {path} ({len(rows)} rows)")
    return path


def epm_names(data: dict) -> dict[str, str | None]:
    """player id -> name on a season page, for reporting dropped players"""
    k = data["k"]
    if "player_name" not in k:
        return {}
    return {str(r[k["player_id"]]): r[k["player_name"]] for r in data["stats"]}


def build_epm(
    outdir: Path, season: int, pages: dict[str, dict], known: set[str] | None
) -> Path | None:
    """
    Write a season's EPM from its pages (season type -> page data), which
    must include the regular season. Only players in `known`, the season's
    player_seasons, are kept, so the integrity check passes: the site has
    credited a game to a player who has never played one (Shareef O'Neal,
    DAL, 2027). With no player_seasons (None), everyone who played is kept.
    Returns the path, or None if no one has played yet
    """
    rows = []
    for season_type, data in pages.items():
        page_rows = played(epm_rows(data, season_type))
        if known is not None:
            page_rows = known_only(
                page_rows, known, f"{season_type} {season}", epm_names(data)
            )
        rows += page_rows
    if not any(r["season_type"] == "regular_season" for r in rows):
        print(f"dunksandthrees: no regular-season games in {season} yet")
        return None
    return write_table(outdir, "epm", EPM_COLUMNS, rows, ["season_type", "player_id"])


def build_epm_daily(outdir: Path, season: int, known: set[str] | None) -> Path | None:
    """
    Write a season's EPM as of each day, from every saved day's pages,
    keeping players in `known` as build_epm does. Returns the path, or None
    if no one has played on any of them
    """
    rows = []
    for season_type in SEASON_TYPES:
        for as_of, path in saved_days(outdir, season, season_type):
            data = page_data(read_raw(path))
            if data["season"] != season:
                raise ValueError(f"dunksandthrees: {path} is for {data['season']}")
            day = played(epm_rows(data, season_type))
            if known is not None:
                day = known_only(day, known, f"{season_type} {as_of}")
            rows += [{**r, "as_of_date": as_of} for r in day]
    if not rows:
        print(f"dunksandthrees: no daily EPM for {season} yet")
        return None
    return write_table(
        outdir,
        "epm_daily",
        EPM_DAILY_COLUMNS,
        rows,
        ["as_of_date", "season_type", "player_id"],
    )


def known_players(outdir: Path, season: int, url: str = URL) -> set[str] | None:
    """
    The player ids in a season's player_seasons: from `outdir` if it has the
    file, else from the bucket at `url` (a sources run has only its own
    files). None if neither has it
    """
    local = dataset_path(outdir / STATS_DIR, "player_seasons", season)
    source = (
        str(local)
        if local.is_file()
        else f"{url}/{STATS_DIR}/player_seasons/season={season}/data.parquet"
    )
    try:
        rows = duckdb.execute(
            f"SELECT player_id FROM read_parquet('{source}', hive_partitioning = false)"
        ).fetchall()
    except duckdb.HTTPException as e:
        # Spaces answers 403 for a file that doesn't exist
        if getattr(e, "status_code", None) in (403, 404):
            return None
        raise
    return {r[0] for r in rows}


def build_predictive(
    outdir: Path, season: int, data: dict, known: set[str] | None
) -> Path | None:
    """
    Write a season's predictive EPM from the predictive page's data. Only
    players in `known`, the season's player_seasons, are kept, so the
    integrity check passes: that's everyone who played or is on a roster,
    but not players who left a team without playing. Returns the path, or
    None if there's no player_seasons for the season yet
    """
    if not known:
        print(f"dunksandthrees: no player_seasons for {season} yet")
        return None
    kept = known_rows(data, season, known, report=True)
    return write_table(
        outdir, "epm_predictive", PREDICTIVE_EPM_COLUMNS, kept, ["player_id"]
    )


def build_predictive_daily(
    outdir: Path, season: int, known: set[str] | None
) -> Path | None:
    """
    Write a season's predictive EPM as of each day, from every saved day's
    predictive page, keeping players in `known` as build_predictive does.
    Returns the path, or None if there's no player_seasons or no saved page
    """
    if not known:
        print(f"dunksandthrees: no player_seasons for {season} yet")
        return None
    rows = []
    for _, path in saved_days(outdir, season, "predictive"):
        rows += known_rows(predictive_data(read_raw(path)), season, known)
    if not rows:
        return None
    return write_table(
        outdir,
        "epm_predictive_daily",
        PREDICTIVE_EPM_COLUMNS,
        rows,
        ["as_of_date", "player_id"],
    )


def known_rows(
    data: dict, season: int, known: set[str], report: bool = False
) -> list[dict]:
    """
    The predictive page's rows for players in `known`, listing the others if
    `report`. Raises ValueError if the page isn't for `season`, or if fewer
    than half its players are known
    """
    if data["season"] != season:
        raise ValueError(
            f"dunksandthrees: predictive page is for {data['season']}, not {season}"
        )
    names = None
    if report:
        names = {str(r.get("player_id")): r.get("player_name") for r in data["stats"]}
    return known_only(predictive_rows(data), known, f"predictive {data['date']}", names)


def known_only(
    rows: list[dict],
    known: set[str],
    label: str,
    names: dict[str, str | None] | None = None,
) -> list[dict]:
    """
    The rows for players in `known`, listing the others if given their
    `names`. Raises ValueError if fewer than half the players are known
    """
    kept = [r for r in rows if r["player_id"] in known]
    if names is not None and len(kept) < len(rows):
        dropped = sorted(
            f"{names.get(r['player_id']) or '?'} ({r['player_id']})"
            for r in rows
            if r["player_id"] not in known
        )
        print(
            f"dunksandthrees: {label}: dropped {len(dropped)} "
            f"players not in player_seasons: {dropped}"
        )
    # nearly every player is in player_seasons; fewer means one of the two
    # isn't what we think it is
    if len(kept) < len(rows) / 2:
        raise ValueError(
            f"dunksandthrees {label}: only {len(kept)} of "
            f"{len(rows)} players are in player_seasons"
        )
    return kept


def build_team_epm(outdir: Path, season: int, data: dict) -> Path:
    """Write a season's team ratings from the ratings page's data"""
    if data["season"] != season:
        raise ValueError(
            f"dunksandthrees: team ratings page is for {data['season']}, not {season}"
        )
    return write_table(
        outdir, "team_epm", TEAM_EPM_COLUMNS, team_rows(data), ["team_id"]
    )


def build_team_epm_daily(outdir: Path, season: int) -> Path | None:
    """
    Write a season's team ratings as of each day, from every saved day's
    ratings page. Returns the path, or None if there's no saved page
    """
    rows = []
    for _, path in saved_days(outdir, season, "team_ratings"):
        data = team_data(read_raw(path))
        if data["season"] != season:
            raise ValueError(f"dunksandthrees: {path} is for {data['season']}")
        rows += team_rows(data)
    if not rows:
        return None
    return write_table(
        outdir,
        "team_epm_daily",
        TEAM_EPM_COLUMNS,
        rows,
        ["as_of_date", "team_id"],
    )


def latest_team_ratings(outdir: Path, season: int) -> dict | None:
    """the newest saved ratings page's data for `season`, if any"""
    saved = saved_days(outdir, season, "team_ratings")
    return team_data(read_raw(saved[-1][1])) if saved else None


def update_teams(outdir: Path, today: date) -> None:
    """
    Fetch today's team ratings and build `team_epm` for the season they're
    for, and `team_epm_daily` if that's the current season (a run in CI
    downloads only the current season's saved days)
    """
    data = fetch_page(outdir, "team_ratings", today, team_data)
    season = data["season"]
    save_raw(
        daily_raw_path(outdir, season, "team_ratings", data["date"]), data.pop("html")
    )
    build_team_epm(outdir, season, data)
    if season == current_season(today):
        build_team_epm_daily(outdir, season)


def update(outdir: Path, today: date) -> None:
    """
    Fetch every page and build every dataset. The players' and the teams'
    pages are independent, so a failure in one still writes the other; the
    first error is raised once both have run
    """
    errors = []
    for part in (update_players, update_teams):
        try:
            part(outdir, today)
        # fetching, parsing and validating, and writing
        except (OSError, ValueError, duckdb.Error) as e:
            traceback.print_exception(e)
            errors.append(e)
    if errors:
        raise errors[0]


def update_players(outdir: Path, today: date) -> None:
    """
    Fetch the player pages and build their datasets for the season the site
    is on. The season pages come first: they decide the season, and a
    failure on the predictive page leaves the season's EPM written.

    The daily datasets are only built for the current season: a run in CI
    downloads only its saved days, so an older season's would be rebuilt
    from today's page alone. A finished season's EPM doesn't change anyway
    """
    pages, html = {}, {}
    for season_type in SEASON_TYPES:
        data = fetch_page(outdir, season_type, today, page_data)
        html[season_type] = data.pop("html")
        save_raw(raw_path(outdir, data["season"], season_type), html[season_type])
        pages[season_type] = data
    season = pages["regular_season"]["season"]
    if pages["playoffs"]["season"] != season:
        print(
            f"dunksandthrees: the playoffs page is for {pages['playoffs']['season']}, "
            f"not {season}; skipping it"
        )
        del pages["playoffs"]
    if season < current_season(today):
        print(f"dunksandthrees: the site is still on {season}")
    known = known_players(outdir, season)
    build_epm(outdir, season, pages, known)
    if season == current_season(today):
        # the pages have no date of their own: they're as of the day fetched
        for season_type in pages:
            path = daily_raw_path(outdir, season, season_type, today.isoformat())
            save_raw(path, html[season_type])
        build_epm_daily(outdir, season, known)

    predictive = fetch_page(outdir, "predictive", today, predictive_data)
    save_raw(
        daily_raw_path(outdir, predictive["season"], "predictive", predictive["date"]),
        predictive.pop("html"),
    )
    # before the new season's first games, the predictive page is on the new
    # season while the season pages are still on the last one
    if predictive["season"] < season:
        print(
            f"dunksandthrees: the predictive page is for {predictive['season']}, "
            f"not {season}; skipping it"
        )
        return
    if predictive["season"] != season:
        season = predictive["season"]
        known = known_players(outdir, season)
    build_predictive(outdir, season, predictive, known)
    if season == current_season(today):
        build_predictive_daily(outdir, season, known)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="dunksandthrees EPM")
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        help="rebuild every season from the saved pages",
    )
    args = parser.parse_args(argv)

    if not args.no_fetch:
        update(args.out, today_eastern())
        return
    for season, pages in sorted(saved_pages(args.out).items()):
        if "regular_season" in pages:
            build_epm(args.out, season, pages, known_players(args.out, season))
    # a season's predictive pages may be saved before its season pages are
    for season_dir in sorted((args.out / RAW_DIR).glob("[0-9][0-9][0-9][0-9]")):
        season = int(season_dir.name)
        known = known_players(args.out, season)
        if any(saved_days(args.out, season, t) for t in SEASON_TYPES):
            build_epm_daily(args.out, season, known)
        if predictive := latest_predictive(args.out, season):
            build_predictive(args.out, season, predictive, known)
            build_predictive_daily(args.out, season, known)
        if ratings := latest_team_ratings(args.out, season):
            build_team_epm(args.out, season, ratings)
            build_team_epm_daily(args.out, season)


if __name__ == "__main__":
    main()
