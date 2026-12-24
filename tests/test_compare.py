"""End to end: a fixture database with one Kalshi snapshot and one odds capture."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from kalshi_edge.compare import caveats_for, format_report, main, report_to_json, run
from kalshi_edge.fees import UnknownFeeTypeError
from kalshi_edge.parse import SeriesFee, parse_market, parse_snapshot
from kalshi_edge.sportsbook.parse import SOURCE, OddsCapture, parse_odds_payload
from kalshi_edge.sportsbook.teams import DEFAULT_TABLE_PATH, TeamTable
from kalshi_edge.store import MarketStore

FIXTURE = Path(__file__).parent / "fixtures" / "odds_api_nfl.json"
KALSHI_AT = "2026-11-08T17:35:30Z"
ODDS_AT = "2026-11-08T17:31:02Z"
TABLE = TeamTable.load(DEFAULT_TABLE_PATH)


def _contract(ticker, event, yes_ask, no_ask, result=""):
    payload = {
        "ticker": ticker,
        "event_ticker": event,
        "status": "finalized" if result else "active",
        "result": result,
        "yes_bid_dollars": str(Decimal(yes_ask) - Decimal("0.02")) if yes_ask else None,
        "yes_ask_dollars": yes_ask,
        "no_bid_dollars": str(Decimal(no_ask) - Decimal("0.02")) if no_ask else None,
        "no_ask_dollars": no_ask,
        "notional_value_dollars": "1.0000",
    }
    market = parse_market(payload, series_ticker="KXNFLGAME", source="live", fetched_at=KALSHI_AT)
    snapshot = parse_snapshot(payload, series_ticker="KXNFLGAME", captured_at=KALSHI_AT)
    return market, snapshot


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "kalshi.db"
    rows = [
        _contract("KXNFLGAME-26NOV08CINATL-CIN", "KXNFLGAME-26NOV08CINATL", "0.4500", "0.5600"),
        _contract("KXNFLGAME-26NOV08CINATL-ATL", "KXNFLGAME-26NOV08CINATL", "0.5600", "0.4500"),
        # Night game: ticker date Nov 16, kickoff 01:15Z Nov 17. No Pinnacle line -> median.
        _contract("KXNFLGAME-26NOV16LACBAL-LAC", "KXNFLGAME-26NOV16LACBAL", "0.3300", "0.6900"),
        _contract("KXNFLGAME-26NOV16LACBAL-BAL", "KXNFLGAME-26NOV16LACBAL", "0.6800", "0.3400"),
        # No sportsbook game for this one.
        _contract("KXNFLGAME-26NOV08KCBUF-KC", "KXNFLGAME-26NOV08KCBUF", "0.5000", "0.5200"),
        # One-sided book: no ask to buy.
        _contract("KXNFLGAME-26NOV08KCBUF-BUF", "KXNFLGAME-26NOV08KCBUF", None, "0.5300"),
        # Already settled: must be ignored even though it is in the snapshot.
        _contract("KXNFLGAME-26NOV01DALNYG-DAL", "KXNFLGAME-26NOV01DALNYG", "0.9900", "0.0200", result="yes"),
    ]
    with MarketStore(path) as store:
        store.save_page([m for m, _ in rows], [s for _, s in rows])
        # An older snapshot that must not be used.
        old = parse_snapshot(
            {"ticker": "KXNFLGAME-26NOV08CINATL-CIN", "yes_ask_dollars": "0.9000"},
            series_ticker="KXNFLGAME",
            captured_at="2026-11-07T12:00:00Z",
        )
        store.save_page([], [old])
        odds_rows = parse_odds_payload(json.loads(FIXTURE.read_text()), captured_at=ODDS_AT)
        store.save_odds(OddsCapture(SOURCE, "americanfootball_nfl", ODDS_AT, "us,eu", 2, len(odds_rows)), odds_rows)
        store.save_series_fee(SeriesFee("KXNFLGAME", "quadratic", "1", KALSHI_AT))
    return path


def _side(report, ticker, side):
    for event in report.events:
        for row in event.sides:
            if row.ticker == ticker and row.side == side:
                return row
    raise AssertionError(f"{ticker} {side} not in report")


def test_report_matches_design_doc_worked_example(db_path):
    with MarketStore(db_path) as store:
        report = run(series_ticker="KXNFLGAME", store=store, table=TABLE, now="2026-11-08T17:36:00Z", contracts=10, budget=None)
        matches = store.conn.execute("SELECT event_ticker, event_id, kickoff_delta_s FROM line_matches ORDER BY 1").fetchall()

    assert report.kalshi_captured_at == KALSHI_AT and report.odds_captured_at == ODDS_AT
    assert report.gap_minutes == pytest.approx(4.47, abs=0.01)
    assert not report.stale
    assert report.open_contracts == 6  # the settled contract is not counted
    assert "quadratic x1" in report.fee_source
    assert [e.event_ticker for e in report.events] == ["KXNFLGAME-26NOV08CINATL", "KXNFLGAME-26NOV16LACBAL"]
    assert [(u.event_ticker, u.reason[:12]) for u in report.unmatched] == [("KXNFLGAME-26NOV08KCBUF", "Buffalo Bill")]

    cin = _side(report, "KXNFLGAME-26NOV08CINATL-CIN", "YES")
    assert cin.team == "Cincinnati Bengals"
    e = cin.evaluation
    # Design doc section 6.3: fee $0.18 on ten, cost 0.468, fair 0.4597 (power), edge -0.8pp, EV -$0.0083.
    assert e.fee_total == Decimal("0.18")
    assert e.cost == Decimal("0.468")
    assert e.fair_probability == pytest.approx(0.4597, abs=5e-5)
    assert cin.alt_fair == pytest.approx(0.4615, abs=5e-5)
    assert e.edge == pytest.approx(-0.0083, abs=1e-4)
    assert e.ev == pytest.approx(-0.0083, abs=1e-4)
    # NO on CIN is the Falcons at 0.56 with fair 1 - 0.4597.
    cin_no = _side(report, "KXNFLGAME-26NOV08CINATL-CIN", "NO")
    assert cin_no.evaluation.price == Decimal("0.56")
    assert cin_no.evaluation.fair_probability == pytest.approx(1 - 0.4597, abs=5e-5)
    assert report.events[0].reference == "pinnacle" and report.events[0].books == 3
    assert report.events[0].reference_updated == "2026-11-08T17:30:00Z"

    # Night game had no Pinnacle: median of DraftKings, FanDuel, BetMGM.
    night = report.events[1]
    assert night.reference == "median of 3 books" and night.reference_updated is None
    lac = _side(report, "KXNFLGAME-26NOV16LACBAL-LAC", "YES")
    assert 0.33 < lac.evaluation.fair_probability < 0.37

    assert [tuple(m) for m in matches] == [
        ("KXNFLGAME-26NOV08CINATL", "evt-cinatl", 13 * 3600),
        ("KXNFLGAME-26NOV16LACBAL", "evt-lacbal", 20 * 3600 + 15 * 60),
    ]


def test_budget_sizing_and_median_reference(db_path):
    with MarketStore(db_path) as store:
        report = run(
            series_ticker="KXNFLGAME", store=store, table=TABLE, now="2026-11-08T17:36:00Z",
            reference="median", devig_method="multiplicative", budget=Decimal(10), contracts=None,
        )
    cin = _side(report, "KXNFLGAME-26NOV08CINATL-CIN", "YES")
    assert cin.evaluation.contracts == 21  # $10 at 0.45 with the fee
    assert cin.evaluation.stake <= Decimal(10)
    assert report.events[0].reference == "median of 2 books"  # Pinnacle excluded from the median
    # Multiplicative primary, power alternate: the long shot looks better under multiplicative.
    assert cin.evaluation.fair_probability > cin.alt_fair


def test_main_prints_table_and_json_and_flags_stale(db_path, tmp_path, capsys):
    out_json = tmp_path / "report.json"
    # main() uses the real clock, which is after the fixture's kickoffs, so ask for live games.
    code = main([
        "--series", "kxnflgame", "--db", str(db_path), "--contracts", "10", "--json", str(out_json),
        "--max-gap-minutes", "2", "--include-live",
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "STALE" in out
    assert "KXNFLGAME-26NOV08CINATL  Cincinnati Bengals at Atlanta Falcons" in out
    assert "IN PLAY" in out
    assert " CIN      YES    0.45   10  0.0180  0.4680 0.4597 0.4615  -0.8pp  -0.0083   -1.8%" in out
    assert "skipped KXNFLGAME-26NOV08KCBUF-BUF YES: no ask to buy at" not in out  # unmatched events have no rows
    assert "unmatched (1; the odds feed covered kickoffs from" in out
    assert "read this honestly:" in out
    data = json.loads(out_json.read_text())
    assert data["stale"] is True
    # Sides are ordered by ticker, so ATL comes first: 0.5600 + 0.018 fee.
    assert data["events"][0]["sides"][0]["evaluation"]["cost"] == "0.5780"
    assert len(data["caveats"]) == 4


def test_missing_data_is_explained(tmp_path, capsys):
    path = tmp_path / "empty.db"
    with MarketStore(path):
        pass
    assert main(["--series", "KXNFLGAME", "--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "no open-market snapshot" in out and "no sportsbook capture" in out
    assert "published default" in out
    assert main(["--series", "KXNFLGAME", "--db", str(tmp_path / "nope.db")]) == 2


def test_unknown_fee_type_fails_loudly(db_path):
    with MarketStore(db_path) as store:
        store.save_series_fee(SeriesFee("KXNFLGAME", "flat", "1", KALSHI_AT))
        with pytest.raises(UnknownFeeTypeError):
            run(series_ticker="KXNFLGAME", store=store, table=TABLE, now="2026-11-08T17:36:00Z", contracts=1, budget=None)
    assert main(["--series", "KXNFLGAME", "--db", str(db_path)]) == 1


def test_report_json_roundtrip_has_strings_for_money(db_path):
    with MarketStore(db_path) as store:
        report = run(series_ticker="KXNFLGAME", store=store, table=TABLE, now="2026-11-08T17:36:00Z", contracts=10, budget=None)
    data = json.loads(report_to_json(report))
    side = data["events"][0]["sides"][0]
    assert side["evaluation"]["fee_total"] == "0.18"  # ATL YES at 0.56 x 10: 0.07*10*0.2464 = 0.17248 -> $0.18
    assert isinstance(side["evaluation"]["ev"], float)


def test_empty_capture_supersedes_older_odds(db_path, capsys):
    """Codex review: a successful run with no lines must not leave compare on stale odds."""
    with MarketStore(db_path) as store:
        store.save_odds(OddsCapture(SOURCE, "americanfootball_nfl", "2026-11-08T17:40:00Z", "us,eu", 0, 0), [])
        report = run(series_ticker="KXNFLGAME", store=store, table=TABLE, now="2026-11-08T17:41:00Z", contracts=1, budget=None)
    assert report.odds_captured_at == "2026-11-08T17:40:00Z"
    assert report.odds_rows == 0
    assert report.events == [] and report.unmatched == []
    assert main(["--series", "KXNFLGAME", "--db", str(db_path)]) == 0
    assert "newest sportsbook capture has no moneylines" in capsys.readouterr().out


def test_in_play_games_are_listed_not_priced_unless_asked(db_path, capsys):
    """Live book lines lag Kalshi's live market by a changing amount; a gap there is latency."""
    during_cinatl = "2026-11-08T18:30:00Z"  # CIN@ATL kicked off at 18:00Z; LAC@BAL is 8 days out
    with MarketStore(db_path) as store:
        report = run(series_ticker="KXNFLGAME", store=store, table=TABLE, now=during_cinatl, contracts=1, budget=None)
        assert [e.event_ticker for e in report.events] == ["KXNFLGAME-26NOV16LACBAL"]
        assert report.live_skipped == [("KXNFLGAME-26NOV08CINATL", "2026-11-08T18:00:00Z")]
        assert report.feed_window == ("2026-11-08T18:00:00Z", "2026-11-17T01:15:00Z")
        live = run(
            series_ticker="KXNFLGAME", store=store, table=TABLE, now=during_cinatl,
            contracts=1, budget=None, include_live=True,
        )
    assert [(e.event_ticker, e.in_play) for e in live.events] == [
        ("KXNFLGAME-26NOV08CINATL", True),
        ("KXNFLGAME-26NOV16LACBAL", False),
    ]
    assert live.live_skipped == []
    text = format_report(live)
    assert "KXNFLGAME-26NOV08CINATL" in text and "IN PLAY" in text
    text = format_report(report)
    assert "in play, not priced (1;" in text
    assert "the odds feed covered kickoffs from 2026-11-08T18:00:00Z to 2026-11-17T01:15:00Z" in text



def test_caveats_name_the_sport():
    nfl = caveats_for("americanfootball_nfl")
    nba = caveats_for("basketball_nba")
    nhl = caveats_for("icehockey_nhl")
    epl = caveats_for("soccer_epl")
    assert any("NFL ties" in line for line in nfl)
    assert not any("NFL ties" in line for line in nba)
    assert any("overtime" in line for line in nba)
    assert any("including overtime" in line for line in nhl)
    assert any("three-way" in line for line in epl)
    assert nfl[0] == nba[0] and nfl[1] == nba[1]


def _nba_contract(ticker, event, yes_ask, no_ask):
    payload = {
        "ticker": ticker,
        "event_ticker": event,
        "status": "active",
        "result": "",
        "yes_bid_dollars": str(Decimal(yes_ask) - Decimal("0.02")),
        "yes_ask_dollars": yes_ask,
        "no_bid_dollars": str(Decimal(no_ask) - Decimal("0.02")),
        "no_ask_dollars": no_ask,
        "notional_value_dollars": "1.0000",
    }
    market = parse_market(payload, series_ticker="KXNBAGAME", source="live", fetched_at="2026-11-26T14:00:00Z")
    snapshot = parse_snapshot(payload, series_ticker="KXNBAGAME", captured_at="2026-11-26T14:00:00Z")
    return market, snapshot


def test_nba_compare_matches_and_skips_live_games(tmp_path, capsys):
    """KXNBAGAME uses the same fee math and live-game skip as KXNFLGAME."""
    path = tmp_path / "nba.db"
    event = "KXNBAGAME-26NOV27ATLBOS"
    rows = [
        _nba_contract(f"{event}-BOS", event, "0.7500", "0.2600"),
        _nba_contract(f"{event}-ATL", event, "0.2500", "0.7600"),
        # Already underway at the report clock; must be listed, not priced.
        _nba_contract("KXNBAGAME-26NOV26MIANYK-NYK", "KXNBAGAME-26NOV26MIANYK", "0.6100", "0.4000"),
        _nba_contract("KXNBAGAME-26NOV26MIANYK-MIA", "KXNBAGAME-26NOV26MIANYK", "0.4000", "0.6100"),
    ]
    odds_payload = [
        {
            "id": "evt-atlbos",
            "sport_key": "basketball_nba",
            "sport_title": "NBA",
            "commence_time": "2026-11-28T00:30:00Z",
            "home_team": "Boston Celtics",
            "away_team": "Atlanta Hawks",
            "bookmakers": [
                {
                    "key": "pinnacle",
                    "title": "Pinnacle",
                    "last_update": "2026-11-26T14:00:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Boston Celtics", "price": 1.30},
                                {"name": "Atlanta Hawks", "price": 3.60},
                            ],
                        }
                    ],
                }
            ],
        },
        {
            "id": "evt-mianyk",
            "sport_key": "basketball_nba",
            "sport_title": "NBA",
            "commence_time": "2026-11-26T17:00:00Z",
            "home_team": "New York Knicks",
            "away_team": "Miami Heat",
            "bookmakers": [
                {
                    "key": "pinnacle",
                    "title": "Pinnacle",
                    "last_update": "2026-11-26T16:50:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "New York Knicks", "price": 1.65},
                                {"name": "Miami Heat", "price": 2.30},
                            ],
                        }
                    ],
                }
            ],
        },
    ]
    captured = "2026-11-26T14:01:00Z"
    with MarketStore(path) as store:
        store.save_page([m for m, _ in rows], [s for _, s in rows])
        odds_rows = parse_odds_payload(odds_payload, captured_at=captured)
        store.save_odds(OddsCapture(SOURCE, "basketball_nba", captured, "us,eu", 2, len(odds_rows)), odds_rows)
        store.save_series_fee(SeriesFee("KXNBAGAME", "quadratic_with_maker_fees", "1", captured))
        table = TeamTable.load(DEFAULT_TABLE_PATH.with_name("nba.json"))
        report = run(
            series_ticker="KXNBAGAME",
            store=store,
            table=table,
            now="2026-11-26T18:00:00Z",
            contracts=10,
            budget=None,
        )
    assert report.sport_key == "basketball_nba"
    assert [e.event_ticker for e in report.events] == ["KXNBAGAME-26NOV27ATLBOS"]
    assert report.live_skipped == [("KXNBAGAME-26NOV26MIANYK", "2026-11-26T17:00:00Z")]
    bos = _side(report, "KXNBAGAME-26NOV27ATLBOS-BOS", "YES")
    # Break-even is ask plus taker fee / contracts; a positive edge means fair > break-even.
    assert bos.evaluation.break_even == pytest.approx(
        float(bos.evaluation.price + bos.evaluation.fee_per_contract)
    )
    assert (bos.evaluation.edge > 0) == (bos.evaluation.fair_probability > bos.evaluation.break_even)
    out_json = tmp_path / "compare-nba.json"
    code = main([
        "--series", "KXNBAGAME",
        "--teams", str(DEFAULT_TABLE_PATH.with_name("nba.json")),
        "--db", str(path),
        "--contracts", "10",
        "--json", str(out_json),
        "--include-live",
    ])
    out = capsys.readouterr().out
    assert code == 0
    assert "sport=basketball_nba" in out
    assert "Atlanta Hawks at Boston Celtics" in out
    assert "NFL ties" not in out
    assert "overtime" in out
    data = json.loads(out_json.read_text())
    assert data["sport_key"] == "basketball_nba"
    assert any("overtime" in line for line in data["caveats"])
    assert not any("NFL ties" in line for line in data["caveats"])


def test_nba_compare_infers_the_team_table_from_the_series(tmp_path, capsys):
    path = tmp_path / "nba.db"
    event = "KXNBAGAME-26NOV27ATLBOS"
    rows = [
        _nba_contract(f"{event}-BOS", event, "0.7500", "0.2600"),
        _nba_contract(f"{event}-ATL", event, "0.2500", "0.7600"),
    ]
    captured = "2026-11-26T14:01:00Z"
    odds_payload = [
        {
            "id": "evt-atlbos",
            "sport_key": "basketball_nba",
            "commence_time": "2026-11-28T00:30:00Z",
            "home_team": "Boston Celtics",
            "away_team": "Atlanta Hawks",
            "bookmakers": [
                {
                    "key": "pinnacle",
                    "last_update": "2026-11-26T14:00:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Boston Celtics", "price": 1.30},
                                {"name": "Atlanta Hawks", "price": 3.60},
                            ],
                        }
                    ],
                }
            ],
        }
    ]
    with MarketStore(path) as store:
        store.save_page([m for m, _ in rows], [s for _, s in rows])
        odds_rows = parse_odds_payload(odds_payload, captured_at=captured)
        store.save_odds(OddsCapture(SOURCE, "basketball_nba", captured, "us,eu", 1, len(odds_rows)), odds_rows)
        store.save_series_fee(SeriesFee("KXNBAGAME", "quadratic", "1", captured))
    code = main(["--series", "KXNBAGAME", "--db", str(path), "--contracts", "10", "--include-live"])
    out = capsys.readouterr().out
    assert code == 0
    assert "sport=basketball_nba" in out
    assert "Atlanta Hawks at Boston Celtics" in out


def _epl_contract(ticker, event, yes_ask, no_ask, captured="2026-12-24T15:00:00Z"):
    payload = {
        "ticker": ticker,
        "event_ticker": event,
        "status": "active",
        "result": "",
        "yes_bid_dollars": str(Decimal(yes_ask) - Decimal("0.02")),
        "yes_ask_dollars": yes_ask,
        "no_bid_dollars": str(Decimal(no_ask) - Decimal("0.02")),
        "no_ask_dollars": no_ask,
        "notional_value_dollars": "1.0000",
    }
    market = parse_market(payload, series_ticker="KXEPLGAME", source="live", fetched_at=captured)
    snapshot = parse_snapshot(payload, series_ticker="KXEPLGAME", captured_at=captured)
    return market, snapshot


def test_epl_three_way_devig_matches_tie_and_complementary_no(tmp_path):
    """Soccer YES is that outcome; NO is the other two. Two-way de-vig would be wrong."""
    from kalshi_edge.odds_math import devig_power

    path = tmp_path / "epl.db"
    event = "KXEPLGAME-26DEC27CRYARS"
    captured = "2026-12-24T15:00:00Z"
    rows = [
        _epl_contract(f"{event}-CRY", event, "0.1400", "0.8700", captured),
        _epl_contract(f"{event}-TIE", event, "0.2200", "0.7900", captured),
        _epl_contract(f"{event}-ARS", event, "0.6800", "0.3300", captured),
    ]
    odds_payload = [
        {
            "id": "evt-cryars",
            "sport_key": "soccer_epl",
            "commence_time": "2026-12-27T17:00:00Z",
            "home_team": "Crystal Palace",
            "away_team": "Arsenal",
            "bookmakers": [
                {
                    "key": "pinnacle",
                    "last_update": "2026-12-24T14:55:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Crystal Palace", "price": 8.00},
                                {"name": "Draw", "price": 4.50},
                                {"name": "Arsenal", "price": 1.40},
                            ],
                        }
                    ],
                },
                {
                    # Two-way book with no Draw: unusable for a 1X2 soccer market.
                    "key": "draftkings",
                    "last_update": "2026-12-24T14:55:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Crystal Palace", "price": 7.50},
                                {"name": "Arsenal", "price": 1.45},
                            ],
                        }
                    ],
                },
            ],
        }
    ]
    with MarketStore(path) as store:
        store.save_page([m for m, _ in rows], [s for _, s in rows])
        odds_rows = parse_odds_payload(odds_payload, captured_at=captured)
        store.save_odds(OddsCapture(SOURCE, "soccer_epl", captured, "us,eu", 1, len(odds_rows)), odds_rows)
        store.save_series_fee(SeriesFee("KXEPLGAME", "quadratic_with_maker_fees", "1", captured))
        table = TeamTable.load(DEFAULT_TABLE_PATH.with_name("epl.json"))
        report = run(
            series_ticker="KXEPLGAME",
            store=store,
            table=table,
            now="2026-12-24T15:05:00Z",
            contracts=10,
            budget=None,
        )
    assert report.sport_key == "soccer_epl"
    assert [e.event_ticker for e in report.events] == [event]
    fair = dict(zip(("Crystal Palace", "Draw", "Arsenal"), devig_power(["8.00", "4.50", "1.40"]), strict=True))
    cry_yes = _side(report, f"{event}-CRY", "YES")
    cry_no = _side(report, f"{event}-CRY", "NO")
    tie_yes = _side(report, f"{event}-TIE", "YES")
    tie_no = _side(report, f"{event}-TIE", "NO")
    ars_yes = _side(report, f"{event}-ARS", "YES")
    assert cry_yes.evaluation.fair_probability == pytest.approx(fair["Crystal Palace"], abs=1e-9)
    assert ars_yes.evaluation.fair_probability == pytest.approx(fair["Arsenal"], abs=1e-9)
    assert tie_yes.team == "Tie"
    assert tie_yes.evaluation.fair_probability == pytest.approx(fair["Draw"], abs=1e-9)
    # NO on Palace is Draw or Arsenal, not "Arsenal wins".
    assert cry_no.evaluation.fair_probability == pytest.approx(1.0 - fair["Crystal Palace"], abs=1e-9)
    assert cry_no.evaluation.fair_probability == pytest.approx(fair["Draw"] + fair["Arsenal"], abs=1e-9)
    assert tie_no.evaluation.fair_probability == pytest.approx(1.0 - fair["Draw"], abs=1e-9)
    assert report.events[0].reference == "pinnacle"
    # Break-even is still ask plus fee, same as the two-way sports.
    assert cry_yes.evaluation.break_even == pytest.approx(
        float(cry_yes.evaluation.price + cry_yes.evaluation.fee_per_contract)
    )
    text = format_report(report)
    assert "three-way" in text
    assert "TIE" in text


def test_laliga_matches_accented_odds_api_names(tmp_path):
    path = tmp_path / "laliga.db"
    event = "KXLALIGAGAME-27JAN04RBBALA"
    captured = "2026-12-24T15:00:00Z"

    def contract(ticker, yes_ask, no_ask):
        payload = {
            "ticker": ticker,
            "event_ticker": event,
            "status": "active",
            "result": "",
            "yes_bid_dollars": str(Decimal(yes_ask) - Decimal("0.02")),
            "yes_ask_dollars": yes_ask,
            "no_bid_dollars": str(Decimal(no_ask) - Decimal("0.02")),
            "no_ask_dollars": no_ask,
            "notional_value_dollars": "1.0000",
        }
        market = parse_market(payload, series_ticker="KXLALIGAGAME", source="live", fetched_at=captured)
        snapshot = parse_snapshot(payload, series_ticker="KXLALIGAGAME", captured_at=captured)
        return market, snapshot

    rows = [
        contract(f"{event}-RBB", "0.4800", "0.5300"),
        contract(f"{event}-TIE", "0.2700", "0.7400"),
        contract(f"{event}-ALA", "0.2800", "0.7300"),
    ]
    odds_payload = [
        {
            "id": "evt-rbbala",
            "sport_key": "soccer_spain_la_liga",
            "commence_time": "2027-01-04T20:00:00Z",
            "home_team": "Real Betis",
            "away_team": "Alavés",
            "bookmakers": [
                {
                    "key": "pinnacle",
                    "last_update": "2026-12-24T14:55:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Real Betis", "price": 2.05},
                                {"name": "Draw", "price": 3.40},
                                {"name": "Alavés", "price": 3.60},
                            ],
                        }
                    ],
                }
            ],
        }
    ]
    with MarketStore(path) as store:
        store.save_page([m for m, _ in rows], [s for _, s in rows])
        odds_rows = parse_odds_payload(odds_payload, captured_at=captured)
        store.save_odds(
            OddsCapture(SOURCE, "soccer_spain_la_liga", captured, "us,eu", 1, len(odds_rows)), odds_rows
        )
        store.save_series_fee(SeriesFee("KXLALIGAGAME", "quadratic", "1", captured))
        table = TeamTable.load(DEFAULT_TABLE_PATH.with_name("laliga.json"))
        report = run(
            series_ticker="KXLALIGAGAME",
            store=store,
            table=table,
            now="2026-12-24T15:05:00Z",
            contracts=1,
            budget=None,
        )
    assert [e.event_ticker for e in report.events] == [event]
    ala = _side(report, f"{event}-ALA", "YES")
    assert ala.team == "Alavés"


def test_nhl_skips_three_way_regulation_books(tmp_path):
    """Kalshi NHL pays the winner including OT; a book that quotes Draw is the wrong market."""
    path = tmp_path / "nhl.db"
    event = "KXNHLGAME-26DEC26UTALA"
    captured = "2026-12-24T15:00:00Z"

    def contract(ticker, yes_ask, no_ask):
        payload = {
            "ticker": ticker,
            "event_ticker": event,
            "status": "active",
            "result": "",
            "yes_bid_dollars": str(Decimal(yes_ask) - Decimal("0.02")),
            "yes_ask_dollars": yes_ask,
            "no_bid_dollars": str(Decimal(no_ask) - Decimal("0.02")),
            "no_ask_dollars": no_ask,
            "notional_value_dollars": "1.0000",
        }
        market = parse_market(payload, series_ticker="KXNHLGAME", source="live", fetched_at=captured)
        snapshot = parse_snapshot(payload, series_ticker="KXNHLGAME", captured_at=captured)
        return market, snapshot

    rows = [
        contract(f"{event}-UTA", "0.5300", "0.4900"),
        contract(f"{event}-LA", "0.4800", "0.5300"),
    ]
    odds_payload = [
        {
            "id": "evt-utala",
            "sport_key": "icehockey_nhl",
            "commence_time": "2026-12-27T03:00:00Z",
            "home_team": "Los Angeles Kings",
            "away_team": "Utah Mammoth",
            "bookmakers": [
                {
                    "key": "pinnacle",
                    "last_update": "2026-12-24T14:55:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Utah Mammoth", "price": 2.40},
                                {"name": "Draw", "price": 3.80},
                                {"name": "Los Angeles Kings", "price": 2.70},
                            ],
                        }
                    ],
                },
                {
                    "key": "draftkings",
                    "last_update": "2026-12-24T14:55:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Utah Mammoth", "price": 1.91},
                                {"name": "Los Angeles Kings", "price": 1.91},
                            ],
                        }
                    ],
                },
            ],
        }
    ]
    with MarketStore(path) as store:
        store.save_page([m for m, _ in rows], [s for _, s in rows])
        odds_rows = parse_odds_payload(odds_payload, captured_at=captured)
        store.save_odds(OddsCapture(SOURCE, "icehockey_nhl", captured, "us,eu", 1, len(odds_rows)), odds_rows)
        store.save_series_fee(SeriesFee("KXNHLGAME", "quadratic", "1", captured))
        table = TeamTable.load(DEFAULT_TABLE_PATH.with_name("nhl.json"))
        report = run(
            series_ticker="KXNHLGAME",
            store=store,
            table=table,
            now="2026-12-24T15:05:00Z",
            contracts=10,
            budget=None,
        )
    assert [e.event_ticker for e in report.events] == [event]
    assert report.events[0].reference.startswith("median")
    uta = _side(report, f"{event}-UTA", "YES")
    # Two-way 1.91 / 1.91 de-vigs to 0.5, not the regulation three-way price.
    assert uta.evaluation.fair_probability == pytest.approx(0.5, abs=1e-9)
    text = format_report(report)
    assert "including overtime" in text
