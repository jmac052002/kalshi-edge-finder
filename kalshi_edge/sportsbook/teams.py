"""Team alias table and Kalshi event-ticker parsing.

A game-winner event ticker looks like ``KXNFLGAME-26NOV08CINATL``: the
series, a dash, the game date as ``YYMMMDD``, then the two team codes run
together with nothing between them. The codes are not fixed width. Kalshi
uses ``GB``, ``KC``, ``LA``, ``LV``, ``NE``, ``NO``, ``SF`` and ``TB`` beside
three-letter codes, and the Rams have appeared as both ``LA`` and ``LAR`` in
the same season. So ``LACHI`` could be ``LA``+``CHI`` or ``LAC``+``HI``, and
the only way to split it is to know which codes exist.

That knowledge is a checked-in alias table under ``config/teams/``, keyed
by the full names The Odds API prints. ``nfl.json`` covers ``KXNFLGAME``,
``nba.json`` covers ``KXNBAGAME``, ``nhl.json`` covers ``KXNHLGAME``,
``epl.json`` covers ``KXEPLGAME``, and ``laliga.json`` covers
``KXLALIGAGAME``. The parser tries every split and keeps the ones where
both halves are known codes. When the caller also passes the codes from
the event's market tickers (``...-CIN``, ``...-ATL``), those settle any
split that is still ambiguous. Soccer events also list a ``TIE`` contract;
that code is not a club and is ignored when splitting the ticker. Anything
that does not resolve to exactly one pair is an error, not a guess.

The ticker date is the game's date in US Eastern time. That was checked
against a Thursday night NFL game (``KXNFLGAME-26AUG06CARARI``, kickoff 8 pm
Eastern on 6 August, which is already 7 August in UTC) and against La Liga
kickoffs whose Madrid calendar date is the next day while the ticker still
matches Eastern.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

DEFAULT_TABLE_PATH = Path(__file__).resolve().parents[2] / "config" / "teams" / "nfl.json"
TEAMS_DIR = DEFAULT_TABLE_PATH.parent

# Game-winner series this repository knows how to compare. ``compare`` uses
# this when ``--teams`` is omitted, so NBA no longer silently loads the NFL table.
SERIES_TABLES = {
    "KXNFLGAME": "nfl.json",
    "KXNBAGAME": "nba.json",
    "KXNHLGAME": "nhl.json",
    "KXEPLGAME": "epl.json",
    "KXLALIGAGAME": "laliga.json",
}

DRAW_CODE_DEFAULT = "TIE"
DRAW_OUTCOME_DEFAULT = "Draw"

_EVENT_TICKER_RE = re.compile(
    r"(?P<series>[A-Z0-9]+)-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?P<codes>[A-Z]{4,8})"
)
_CODE_RE = re.compile(r"[A-Z]{2,4}")
_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}  # fmt: skip


class TickerParseError(ValueError):
    """The event ticker does not name one game in a known way."""


class UnknownTeamCodeError(TickerParseError):
    """A code in the ticker is not in the alias table."""


class AmbiguousTickerError(TickerParseError):
    """More than one pair of known codes fits the ticker."""


def fold_name(name: str) -> str:
    """Accent-stripped, case-folded club name for alias lookup. Not fuzzy matching."""
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.casefold().replace(".", "").split())


def table_path_for_series(series_ticker: str) -> Path:
    """Checked-in alias table for a game-winner series, or the NFL default."""
    filename = SERIES_TABLES.get(series_ticker.strip().upper())
    if filename is None:
        return DEFAULT_TABLE_PATH
    return TEAMS_DIR / filename


@dataclass(frozen=True)
class TeamTable:
    """Two-way mapping between Kalshi codes and sportsbook team names."""

    sport_key: str
    code_to_name: dict[str, str]
    name_to_codes: dict[str, tuple[str, ...]]
    three_way: bool = False
    draw_code: str = DRAW_CODE_DEFAULT
    draw_outcome: str = DRAW_OUTCOME_DEFAULT
    series_ticker: str | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    folded_to_name: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, data: dict) -> TeamTable:
        sport_key = data.get("sport_key")
        teams = data.get("teams")
        if not isinstance(sport_key, str) or not sport_key:
            raise ValueError("team table needs a sport_key string")
        if not isinstance(teams, dict) or not teams:
            raise ValueError("team table needs a non-empty 'teams' object")
        code_to_name: dict[str, str] = {}
        name_to_codes: dict[str, tuple[str, ...]] = {}
        for name, codes in teams.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("team names must be non-empty strings")
            if not isinstance(codes, list) or not codes:
                raise ValueError(f"{name}: codes must be a non-empty list")
            cleaned = []
            for code in codes:
                if not isinstance(code, str) or _CODE_RE.fullmatch(code) is None:
                    raise ValueError(f"{name}: code {code!r} must be 2-4 uppercase letters")
                if code in code_to_name:
                    raise ValueError(f"code {code} maps to both {code_to_name[code]} and {name}")
                code_to_name[code] = name
                cleaned.append(code)
            name_to_codes[name] = tuple(cleaned)
        three_way = bool(data.get("three_way", False))
        draw_code = data.get("draw_code", DRAW_CODE_DEFAULT)
        draw_outcome = data.get("draw_outcome", DRAW_OUTCOME_DEFAULT)
        if not isinstance(draw_code, str) or _CODE_RE.fullmatch(draw_code) is None:
            raise ValueError("draw_code must be 2-4 uppercase letters")
        if draw_code in code_to_name:
            raise ValueError(f"draw_code {draw_code} collides with a club code")
        if not isinstance(draw_outcome, str) or not draw_outcome.strip():
            raise ValueError("draw_outcome must be a non-empty string")
        series_ticker = data.get("series_ticker")
        if series_ticker is not None and (not isinstance(series_ticker, str) or not series_ticker.strip()):
            raise ValueError("series_ticker must be a non-empty string when present")
        raw_aliases = data.get("aliases") or {}
        if not isinstance(raw_aliases, dict):
            raise ValueError("aliases must be an object of alternate name to canonical name")  # noqa: TRY004
        aliases: dict[str, str] = {}
        folded_to_name: dict[str, str] = {}
        for name in name_to_codes:
            folded = fold_name(name)
            if folded in folded_to_name and folded_to_name[folded] != name:
                raise ValueError(f"folded name {folded!r} maps to both {folded_to_name[folded]} and {name}")
            folded_to_name[folded] = name
        for alias, canonical in raw_aliases.items():
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError("alias names must be non-empty strings")
            if not isinstance(canonical, str) or canonical not in name_to_codes:
                raise ValueError(f"alias {alias!r} must point at a canonical team name")
            aliases[alias] = canonical
            folded = fold_name(alias)
            existing = folded_to_name.get(folded)
            if existing is not None and existing != canonical:
                raise ValueError(f"folded alias {folded!r} maps to both {existing} and {canonical}")
            folded_to_name[folded] = canonical
        return cls(
            sport_key=sport_key,
            code_to_name=code_to_name,
            name_to_codes=name_to_codes,
            three_way=three_way,
            draw_code=draw_code,
            draw_outcome=draw_outcome.strip(),
            series_ticker=series_ticker.strip().upper() if isinstance(series_ticker, str) else None,
            aliases=aliases,
            folded_to_name=folded_to_name,
        )

    @classmethod
    def load(cls, path: Path = DEFAULT_TABLE_PATH) -> TeamTable:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ValueError(f"team table not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"team table is not JSON: {path}") from exc
        if not isinstance(data, dict):
            # Bad config data, not a programming error, so ValueError like the rest.
            raise ValueError("team table must be a JSON object")  # noqa: TRY004
        return cls.from_mapping(data)

    def name(self, code: str) -> str:
        try:
            return self.code_to_name[code]
        except KeyError:
            raise UnknownTeamCodeError(f"unknown team code {code!r}") from None

    def canonical_name(self, name: str) -> str | None:
        """Sportsbook or Kalshi label to the table's canonical club name, or None."""
        if name in self.name_to_codes:
            return name
        alias = self.aliases.get(name)
        if alias is not None:
            return alias
        return self.folded_to_name.get(fold_name(name))

    def is_draw_code(self, code: str) -> bool:
        return self.three_way and code == self.draw_code

    def club_codes(self, codes: frozenset[str]) -> frozenset[str]:
        """Market-ticker codes with the soccer Tie contract removed."""
        if not self.three_way:
            return codes
        return frozenset(code for code in codes if code != self.draw_code)


@dataclass(frozen=True)
class ParsedEventTicker:
    event_ticker: str
    series_ticker: str
    game_date: date
    codes: tuple[str, str]
    teams: frozenset[str]


def parse_event_ticker(
    event_ticker: str, table: TeamTable, *, side_codes: frozenset[str] = frozenset()
) -> ParsedEventTicker:
    """Split ``KXNFLGAME-26NOV08CINATL`` into its date and two known teams.

    ``side_codes`` are the final segments of the event's market tickers,
    one per contract. They are not required, but they are what resolves a
    ticker whose code string has two valid splits.
    """
    match = _EVENT_TICKER_RE.fullmatch(event_ticker.strip())
    if match is None:
        raise TickerParseError(f"not a game event ticker: {event_ticker!r}")
    month = _MONTHS.get(match["mon"])
    if month is None:
        raise TickerParseError(f"{event_ticker!r}: unknown month {match['mon']!r}")
    try:
        game_date = date(2000 + int(match["yy"]), month, int(match["dd"]))
    except ValueError as exc:
        raise TickerParseError(f"{event_ticker!r}: {exc}") from None

    codes = match["codes"]
    splits = [
        (codes[:i], codes[i:])
        for i in range(2, len(codes) - 1)
        if codes[:i] in table.code_to_name and codes[i:] in table.code_to_name
    ]
    club_sides = table.club_codes(side_codes)
    if club_sides:
        narrowed = [pair for pair in splits if club_sides <= set(pair)]
        if narrowed:
            splits = narrowed
    if not splits:
        raise UnknownTeamCodeError(f"{event_ticker!r}: no known pair of team codes in {codes!r}")
    if len(splits) > 1:
        raise AmbiguousTickerError(f"{event_ticker!r}: {codes!r} splits as {splits}")
    (first, second) = splits[0]
    if table.name(first) == table.name(second):
        raise TickerParseError(f"{event_ticker!r}: both codes name {table.name(first)}")
    return ParsedEventTicker(
        event_ticker=event_ticker.strip(),
        series_ticker=match["series"],
        game_date=game_date,
        codes=(first, second),
        teams=frozenset({table.name(first), table.name(second)}),
    )
