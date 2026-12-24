"""Alias table integrity and event-ticker parsing."""

from datetime import date

import pytest

from kalshi_edge.sportsbook.teams import (
    DEFAULT_TABLE_PATH,
    AmbiguousTickerError,
    TeamTable,
    TickerParseError,
    UnknownTeamCodeError,
    parse_event_ticker,
)


@pytest.fixture(scope="module")
def table():
    return TeamTable.load(DEFAULT_TABLE_PATH)


def test_checked_in_table_has_32_teams_and_no_code_collisions(table):
    assert table.sport_key == "americanfootball_nfl"
    assert len(table.name_to_codes) == 32
    assert len(set(table.name_to_codes)) == 32
    codes = [code for codes in table.name_to_codes.values() for code in codes]
    assert len(codes) == len(set(codes))
    assert all(code.isupper() and 2 <= len(code) <= 4 for code in codes)
    assert table.name("LA") == table.name("LAR") == "Los Angeles Rams"


@pytest.mark.parametrize(
    ("ticker", "expected_codes", "expected_date"),
    [
        ("KXNFLGAME-26NOV08CINATL", ("CIN", "ATL"), date(2026, 11, 8)),
        ("KXNFLGAME-26NOV16LACBAL", ("LAC", "BAL"), date(2026, 11, 16)),
        ("KXNFLGAME-26OCT05LACHI", ("LA", "CHI"), date(2026, 10, 5)),  # LA+CHI, not LAC+HI
        ("KXNFLGAME-26OCT05LACLA", ("LAC", "LA"), date(2026, 10, 5)),
        ("KXNFLGAME-26OCT05NOLA", ("NO", "LA"), date(2026, 10, 5)),
        ("KXNFLGAME-26AUG06CARARI", ("CAR", "ARI"), date(2026, 8, 6)),
    ],
)
def test_real_tickers_parse(table, ticker, expected_codes, expected_date):
    parsed = parse_event_ticker(ticker, table)
    assert parsed.codes == expected_codes
    assert parsed.game_date == expected_date
    assert parsed.series_ticker == "KXNFLGAME"
    assert parsed.teams == {table.name(expected_codes[0]), table.name(expected_codes[1])}


def test_side_codes_resolve_an_otherwise_ambiguous_split():
    table = TeamTable.from_mapping(
        {"sport_key": "x", "teams": {"Alpha": ["AB"], "Beta": ["CDE"], "Gamma": ["ABC"], "Delta": ["DE"]}}
    )
    with pytest.raises(AmbiguousTickerError):
        parse_event_ticker("S-26NOV08ABCDE", table)
    assert parse_event_ticker("S-26NOV08ABCDE", table, side_codes=frozenset({"AB", "CDE"})).codes == ("AB", "CDE")
    assert parse_event_ticker("S-26NOV08ABCDE", table, side_codes=frozenset({"ABC"})).codes == ("ABC", "DE")


@pytest.mark.parametrize(
    ("ticker", "error"),
    [
        ("KXNFLGAME-26NOV08CINXXX", UnknownTeamCodeError),
        ("KXNFLGAME-26NOV08CIN", TickerParseError),
        ("KXNFLGAME-26XYZ08CINATL", TickerParseError),
        ("KXNFLGAME-26NOV31CINATL", TickerParseError),
        ("KXNFLGAME-26NOV08CINCIN", TickerParseError),
        ("KXNFLANYTD-26NOV08CINATL-J-SMITH", TickerParseError),
        ("", TickerParseError),
    ],
)
def test_malformed_tickers_are_rejected(table, ticker, error):
    with pytest.raises(error):
        parse_event_ticker(ticker, table)


def test_table_validation():
    with pytest.raises(ValueError, match="maps to both"):
        TeamTable.from_mapping({"sport_key": "x", "teams": {"A": ["AA"], "B": ["AA"]}})
    with pytest.raises(ValueError, match="2-4 uppercase"):
        TeamTable.from_mapping({"sport_key": "x", "teams": {"A": ["a"]}})
    with pytest.raises(ValueError):
        TeamTable.from_mapping({"teams": {"A": ["AA"]}})
    with pytest.raises(ValueError, match="not found"):
        TeamTable.load(DEFAULT_TABLE_PATH.with_name("missing.json"))


NBA_TABLE_PATH = DEFAULT_TABLE_PATH.with_name("nba.json")


@pytest.fixture(scope="module")
def nba_table():
    return TeamTable.load(NBA_TABLE_PATH)


def test_checked_in_nba_table_has_30_clubs_and_observed_codes(nba_table):
    assert nba_table.sport_key == "basketball_nba"
    # 30 NBA clubs plus the London Lions, who appeared once in settled KXNBAGAME markets.
    assert len(nba_table.name_to_codes) == 31
    codes = [code for codes in nba_table.name_to_codes.values() for code in codes]
    assert len(codes) == len(set(codes))
    assert all(code.isupper() and 2 <= len(code) <= 4 for code in codes)
    assert nba_table.name("LAL") == "Los Angeles Lakers"
    assert nba_table.name("LAC") == "Los Angeles Clippers"
    assert nba_table.name("GSW") == "Golden State Warriors"
    assert nba_table.name("NYK") == "New York Knicks"
    assert nba_table.name("NOP") == "New Orleans Pelicans"
    assert nba_table.name("LIO") == "London Lions"


@pytest.mark.parametrize(
    ("ticker", "expected_codes", "expected_date"),
    [
        ("KXNBAGAME-26NOV27ATLBOS", ("ATL", "BOS"), date(2026, 11, 27)),
        ("KXNBAGAME-26NOV27NOPLAC", ("NOP", "LAC"), date(2026, 11, 27)),
        ("KXNBAGAME-26NOV27LALSAS", ("LAL", "SAS"), date(2026, 11, 27)),
        ("KXNBAGAME-26NOV25SACGSW", ("SAC", "GSW"), date(2026, 11, 25)),
    ],
)
def test_nba_tickers_parse(nba_table, ticker, expected_codes, expected_date):
    parsed = parse_event_ticker(ticker, nba_table)
    assert parsed.codes == expected_codes
    assert parsed.game_date == expected_date
    assert parsed.series_ticker == "KXNBAGAME"
    assert parsed.teams == {nba_table.name(expected_codes[0]), nba_table.name(expected_codes[1])}


NHL_TABLE_PATH = DEFAULT_TABLE_PATH.with_name("nhl.json")
EPL_TABLE_PATH = DEFAULT_TABLE_PATH.with_name("epl.json")
LALIGA_TABLE_PATH = DEFAULT_TABLE_PATH.with_name("laliga.json")


@pytest.fixture(scope="module")
def nhl_table():
    return TeamTable.load(NHL_TABLE_PATH)


@pytest.fixture(scope="module")
def epl_table():
    return TeamTable.load(EPL_TABLE_PATH)


@pytest.fixture(scope="module")
def laliga_table():
    return TeamTable.load(LALIGA_TABLE_PATH)


def _assert_unique_codes(table, sport_key, clubs):
    assert table.sport_key == sport_key
    assert len(table.name_to_codes) == clubs
    codes = [code for codes in table.name_to_codes.values() for code in codes]
    assert len(codes) == len(set(codes))
    assert all(code.isupper() and 2 <= len(code) <= 4 for code in codes)


def test_checked_in_nhl_table_has_32_clubs(nhl_table):
    _assert_unique_codes(nhl_table, "icehockey_nhl", 32)
    assert nhl_table.three_way is False
    assert nhl_table.name("LA") == "Los Angeles Kings"
    assert nhl_table.name("NJ") == "New Jersey Devils"
    assert nhl_table.name("TB") == "Tampa Bay Lightning"
    assert nhl_table.name("VGK") == "Vegas Golden Knights"
    assert nhl_table.canonical_name("Utah Hockey Club") == "Utah Mammoth"
    assert nhl_table.series_ticker == "KXNHLGAME"


def test_checked_in_epl_table_has_20_clubs_and_draw(epl_table):
    _assert_unique_codes(epl_table, "soccer_epl", 20)
    assert epl_table.three_way is True
    assert epl_table.draw_code == "TIE"
    assert epl_table.draw_outcome == "Draw"
    assert epl_table.name("LFC") == "Liverpool"
    assert epl_table.name("CFC") == "Chelsea"
    assert epl_table.canonical_name("Tottenham") == "Tottenham Hotspur"
    assert epl_table.canonical_name("Brighton") == "Brighton and Hove Albion"


def test_checked_in_laliga_table_has_20_clubs_and_draw(laliga_table):
    _assert_unique_codes(laliga_table, "soccer_spain_la_liga", 20)
    assert laliga_table.three_way is True
    assert laliga_table.name("RMA") == "Real Madrid"
    assert laliga_table.canonical_name("Alaves") == "Alavés"
    assert laliga_table.canonical_name("Alavés") == "Alavés"
    assert laliga_table.canonical_name("Atletico") == "Atlético Madrid"
    assert laliga_table.canonical_name("Vallecano") == "Rayo Vallecano"


@pytest.mark.parametrize(
    ("ticker", "expected_codes", "expected_date"),
    [
        ("KXNHLGAME-26DEC26VGKSJ", ("VGK", "SJ"), date(2026, 12, 26)),
        ("KXNHLGAME-26DEC26UTALA", ("UTA", "LA"), date(2026, 12, 26)),
        ("KXNHLGAME-26DEC26NJBUF", ("NJ", "BUF"), date(2026, 12, 26)),
        ("KXNHLGAME-26DEC26NYIBOS", ("NYI", "BOS"), date(2026, 12, 26)),
    ],
)
def test_nhl_tickers_parse(nhl_table, ticker, expected_codes, expected_date):
    parsed = parse_event_ticker(ticker, nhl_table)
    assert parsed.codes == expected_codes
    assert parsed.game_date == expected_date
    assert parsed.series_ticker == "KXNHLGAME"


@pytest.mark.parametrize(
    ("ticker", "side_codes", "expected_codes"),
    [
        ("KXEPLGAME-26DEC27CRYARS", frozenset({"CRY", "ARS", "TIE"}), ("CRY", "ARS")),
        ("KXEPLGAME-26DEC26HULLFC", frozenset({"HUL", "LFC", "TIE"}), ("HUL", "LFC")),
        ("KXEPLGAME-26DEC27COVCFC", frozenset({"COV", "CFC", "TIE"}), ("COV", "CFC")),
    ],
)
def test_epl_tickers_parse_and_ignore_tie(epl_table, ticker, side_codes, expected_codes):
    parsed = parse_event_ticker(ticker, epl_table, side_codes=side_codes)
    assert parsed.codes == expected_codes
    assert parsed.series_ticker == "KXEPLGAME"
    assert "Tie" not in parsed.teams


@pytest.mark.parametrize(
    ("ticker", "expected_codes", "expected_date"),
    [
        ("KXLALIGAGAME-27JAN02ESPBAR", ("ESP", "BAR"), date(2027, 1, 2)),
        ("KXLALIGAGAME-27JAN03RMAGET", ("RMA", "GET"), date(2027, 1, 3)),
        ("KXLALIGAGAME-27JAN02RVCATM", ("RVC", "ATM"), date(2027, 1, 2)),
        ("KXLALIGAGAME-27JAN03RCCDEP", ("RCC", "DEP"), date(2027, 1, 3)),
    ],
)
def test_laliga_tickers_parse(laliga_table, ticker, expected_codes, expected_date):
    parsed = parse_event_ticker(
        ticker, laliga_table, side_codes=frozenset({*expected_codes, "TIE"})
    )
    assert parsed.codes == expected_codes
    assert parsed.game_date == expected_date
    assert parsed.series_ticker == "KXLALIGAGAME"


def test_series_maps_to_the_matching_table():
    from kalshi_edge.sportsbook.teams import table_path_for_series

    assert table_path_for_series("KXNHLGAME").name == "nhl.json"
    assert table_path_for_series("kxeplgame").name == "epl.json"
    assert table_path_for_series("KXLALIGAGAME").name == "laliga.json"
    assert table_path_for_series("KXNBAGAME").name == "nba.json"
    assert table_path_for_series("KXNFLGAME").name == "nfl.json"
