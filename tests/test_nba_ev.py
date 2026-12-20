"""NBA ingest: league spec, RotoWire day param, Kalshi titles, and the cross-venue join."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ev_trading.leagues import NBA, NFL, get_league
from ev_trading.venues.kalshi.kalshi_nfl import _clean_title

_SUPPORT = Path(__file__).resolve().parents[1] / "src" / "ev_trading" / "supporting-lines"
if str(_SUPPORT) not in sys.path:
    sys.path.insert(0, str(_SUPPORT))

from aggregate_nfl_odds import aggregate_slate, kalshi_event_day  # noqa: E402
from scrape_nfl_odds import parse_nba_day, slate_params  # noqa: E402


def test_league_spec_aliases_and_names() -> None:
    assert get_league("nba") is NBA
    assert get_league(None) is NFL
    assert NBA.game_key("GS", "BRK") == ("GSW", "BKN")
    assert NBA.team_name("PHO") == "Phoenix Suns"
    assert NBA.rotowire_prop_to_canonical["ptsrebast"] == "pts_reb_ast"
    assert "points" in NBA.canonical_prop_types
    assert NBA.filters_dst is False
    with pytest.raises(ValueError):
        get_league("mlb")


def test_rotowire_nba_slate_is_keyed_by_day() -> None:
    html = '<script>var dayNBA = "2026-12-20";</script>'
    assert parse_nba_day(html) == "2026-12-20"
    assert slate_params("nba", html) == {"date": "2026-12-20"}


def test_kalshi_event_day_and_title() -> None:
    assert kalshi_event_day("KXNBAGAME-26DEC20WASBKN") == "2026-12-20"
    assert kalshi_event_day("KXNBAPTS-27JAN03LALBOS") == "2027-01-03"
    assert kalshi_event_day("garbage") is None
    assert _clean_title("Stephen Curry: 25+") == "Stephen Curry"


def _rw_games() -> dict:
    return {
        "scraped_at": "2026-12-20T15:00:00Z",
        "periods": [
            {
                "period": "game",
                "games": [
                    {
                        "gameID": "g1",
                        "gameDate": "2026-12-20 19:30:00",
                        "away": {"team": "Golden State Warriors", "abbr": "GS"},
                        "home": {"team": "Boston Celtics", "abbr": "BOS"},
                        "books": {},
                    }
                ],
            }
        ],
    }


def _rw_props() -> dict:
    def player(books: dict) -> dict:
        return {
            "name": "Stephen Curry",
            "team": "Golden State Warriors",
            "playerID": "1",
            "gameID": "g1",
            "books": books,
        }

    return {
        "scraped_at": "2026-12-20T15:00:00Z",
        "markets": [
            # Rebounds first: the player's first RotoWire row must not seed other stats' books.
            {"prop": "reb", "players": [player({"draftkings": {"line": 4.5, "overOdds": -110, "underOdds": -110}})]},
            {"prop": "pts", "players": [player({"draftkings": {"line": 25.5, "overOdds": -115, "underOdds": -105}})]},
        ],
    }


def _kalshi_game(ticker_day: str, ask: float) -> dict:
    return {
        "event_ticker": f"KXNBAGAME-{ticker_day}GSWBOS",
        "sub_title": "GSW vs BOS (Dec 20)",
        "game_lines": [],
        "player_props": [
            {"ticker": f"KXNBAPTS-{ticker_day}GSWBOS-26", "type": "points", "player": "Stephen Curry",
             "line": 25.5, "yes_bid": ask - 0.02, "yes_ask": ask},
            {"ticker": f"KXNBAAST-{ticker_day}GSWBOS-5", "type": "assists", "player": "Stephen Curry",
             "line": 4.5, "yes_bid": 0.45, "yes_ask": 0.47},
        ],
    }


def _poly_game(day: str, over: float) -> dict:
    return {
        "matchup": "GSW @ BOS",
        "away_abbr": "GSW",
        "home_abbr": "BOS",
        "date": day,
        "player_props": [
            {"type": "points", "player": "Stephen Curry", "line": 25.5, "over": over, "under": 1 - over}
        ],
    }


def test_aggregate_nba_pins_venues_to_book_day_and_keeps_stats_apart() -> None:
    kalshi = {"games": [_kalshi_game("26DEC27", 0.90), _kalshi_game("26DEC20", 0.48)]}
    poly = {"games": [_poly_game("2026-12-20", 0.47), _poly_game("2026-12-27", 0.91)]}
    out = aggregate_slate(_rw_games(), _rw_props(), kalshi, poly, league="nba")

    assert out["league"] == "nba"
    assert out["game_count"] == 1
    game = out["games"][0]
    assert game["kalshi_event_ticker"] == "KXNBAGAME-26DEC20GSWBOS"
    props = {p["type"]: p for p in game["player_props"]}

    points = props["points"]
    assert points["books"]["draftkings"]["line"] == 25.5
    assert points["kalshi"]["yes_ask"] == 0.48
    assert points["polymarket"]["over"] == 0.47

    # Kalshi-only stat: no sportsbook books copied over from rebounds.
    assert "books" not in props["assists"]
    assert props["rebounds"]["books"]["draftkings"]["line"] == 4.5
