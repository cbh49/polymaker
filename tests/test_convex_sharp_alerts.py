"""Convex bodies for sharp-money dashboard plays."""

from __future__ import annotations

import sys
from pathlib import Path

AGG = Path(__file__).resolve().parents[1] / "data-aggregation"
if str(AGG) not in sys.path:
    sys.path.insert(0, str(AGG))

from convex_sharp_alerts import (  # noqa: E402
    _CANDIDATE_TRADE_DATA_KEYS,
    candidate_worth_posting,
    convex_body_for_play,
    prepare_sharp_candidates,
    slim_candidate_trade_data,
    start_time_ms,
)


FUTURE = "2099-09-20T17:00:00.000Z"

SAMPLE = {
    "matchup": "GB @ NYJ",
    "matchup_display": "Green Bay Packers @ New York Jets",
    "away_team": "Green Bay Packers",
    "home_team": "New York Jets",
    "game_time_utc": FUTURE,
    "date": "2099-09-20",
    "event_id": "34118196",
    "market": "moneyline",
    "side": "NYJ",
    "home_away": "home",
    "play_label": "New York Jets +165",
    "play_line": 165.0,
    "play_odds": 165.0,
    "line_move": -10.0,
    "public_bet_pct": 14.0,
    "handle_bet_pct": 80.0,
    "public_favors_bet_pct": 86.0,
    "public_favors_name": "Green Bay Packers",
    "tier": "A+",
    "composite_gap": 138.75,
    "agreeing_sources": ["primary", "vsin", "sbd"],
    "n_sources_agreeing": 3,
    "rlm_confirmed": True,
    "rlm_source_used": "thespread",
    "open": 155.0,
    "live": 165.0,
    "implied_fair_prob": 0.38,
    "model_confidence": 88,
    "exchange_confirmation": {"exchange_edge_pct": 2.5},
}


def test_start_time_from_utc() -> None:
    ms = start_time_ms({"game_time_utc": FUTURE})
    assert ms > 2_000_000_000_000


def test_body_includes_splits_and_bet() -> None:
    body = convex_body_for_play(SAMPLE, league="NFL", posted_at=1_700_000_000_000)
    assert body is not None
    assert body["league"] == "NFL"
    assert body["playLabel"] == "New York Jets +165"
    assert body["awayTeam"] == "Green Bay Packers"
    assert body["homeTeam"] == "New York Jets"
    assert body["publicBetPct"] == 14.0
    assert body["handleBetPct"] == 80.0
    assert body["publicFavorsBetPct"] == 86.0
    assert body["open"] == 155.0
    assert body["live"] == 165.0
    assert body["tier"] == "A+"
    assert "primary" in body["agreeingSources"]


def test_skips_started_games() -> None:
    play = {**SAMPLE, "game_time_utc": "2020-01-01T00:00:00.000Z"}
    # Pregame skip is commented out so in-progress games still post.
    body = convex_body_for_play(play, league="NFL", posted_at=1_700_000_000_000)
    assert body is not None
    assert body["playLabel"] == "New York Jets +165"


def test_strips_nan_numbers() -> None:
    play = {**SAMPLE, "open_odds": float("nan"), "vsin_public_bet_pct": None}
    body = convex_body_for_play(play, league="NFL", posted_at=1_700_000_000_000)
    assert body is not None
    assert "openOdds" not in body
    assert "vsinPublicBetPct" not in body


def test_slim_candidate_trade_data_keeps_review_fields_only() -> None:
    fat = {
        **SAMPLE,
        "confidence_note": "noise",
        "matchup_display": SAMPLE["matchup_display"],
        "play_label": SAMPLE["play_label"],
        "public_favors_name": SAMPLE["public_favors_name"],
        "primary_status": "ok",
        "sources_voted": ["primary"],
        "eva_line_moved_toward": "home",
        "polymarket_line_moved_toward": "home",
        "trade_market": "spread",
        "trade_line": 3.5,
        "trade_odds": -110,
        "trade_home_away": "home",
        "signal_market": "moneyline",
        "qualified": True,
        "ml_spread_divergence": True,
        "exchange_confirmation": {
            "exchange_edge_pct": 2.5,
            "exchange_rlm_confirmed": True,
            "low_liquidity": False,
            "raw_book": {"bid": 0.4},
        },
    }
    slim = slim_candidate_trade_data(fat)
    assert set(slim) <= _CANDIDATE_TRADE_DATA_KEYS
    assert "confidence_note" not in slim
    assert "matchup_display" not in slim
    assert "play_label" not in slim
    assert "public_favors_name" not in slim
    assert "primary_status" not in slim
    assert "sources_voted" not in slim
    assert "eva_line_moved_toward" not in slim
    assert slim["trade_line"] == 3.5
    assert slim["signal_market"] == "moneyline"
    assert slim["exchange_confirmation"] == {
        "exchange_edge_pct": 2.5,
        "exchange_rlm_confirmed": True,
        "low_liquidity": False,
    }
    assert "raw_book" not in slim["exchange_confirmation"]


def test_prepare_sharp_candidates_keeps_traded_and_order_skips_only() -> None:
    traded = {
        "candidateKey": "NFL|2099-09-20|1|moneyline|home",
        "league": "NFL",
        "slateDate": "2099-09-20",
        "matchup": "GB @ NYJ",
        "market": "moneyline",
        "side": "NYJ",
        "decision": "traded",
        "dropReasons": [],
        "matchedSystems": ["league_override:NCAAF:spread"],
        "tradeData": {**SAMPLE, "play_label": "drop me", "trade_line": 3.5},
        "loggedAt": 1,
    }
    order_skip = {
        **traded,
        "candidateKey": "NFL|2099-09-20|1|moneyline|away",
        "decision": "dropped",
        "dropReasons": ["ask too high"],
        "matchedSystems": ["exchange_edge:ge_3"],
        "tradeData": {
            **SAMPLE,
            "market": "spread",
            "signal_market": "moneyline",
            "trade_market": "spread",
            "trade_line": 3.5,
            "confidence_note": "x",
        },
    }
    gate_drop = {
        **traded,
        "candidateKey": "NFL|2099-09-20|2|spread|home",
        "decision": "dropped",
        "dropReasons": ["review_gate"],
        "matchedSystems": [],
        "tradeData": SAMPLE,
    }
    unqualified = {
        **traded,
        "candidateKey": "NFL|2099-09-20|3|spread|away",
        "decision": "dropped",
        "dropReasons": ["rlm"],
        "matchedSystems": [],
        "tradeData": {**SAMPLE, "qualified": False},
    }
    avoid = {
        **traded,
        "candidateKey": "NFL|2099-09-20|4|spread|home",
        "decision": "dropped",
        "dropReasons": ["avoid_system"],
        "matchedSystems": ["exchange_edge:ge_3"],
        "tradeData": SAMPLE,
    }
    assert candidate_worth_posting(traded)
    assert candidate_worth_posting(order_skip)
    assert not candidate_worth_posting(gate_drop)
    assert not candidate_worth_posting(unqualified)
    assert not candidate_worth_posting(avoid)

    prepared = prepare_sharp_candidates(
        [traded, order_skip, gate_drop, unqualified, avoid]
    )
    assert [row["candidateKey"] for row in prepared] == [
        traded["candidateKey"],
        order_skip["candidateKey"],
    ]
    for row in prepared:
        assert set(row["tradeData"]) <= _CANDIDATE_TRADE_DATA_KEYS
        assert "play_label" not in row["tradeData"]
        assert "confidence_note" not in row["tradeData"]
    assert prepared[1]["tradeData"]["trade_line"] == 3.5
    assert prepared[1]["tradeData"]["signal_market"] == "moneyline"


def test_slimmed_trade_data_still_extracts_review_signals() -> None:
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from review_sharp_trades import extract_signals  # noqa: E402

    fat = {
        **SAMPLE,
        "play_label": "noise",
        "confidence_note": "noise",
        "qualified": True,
        "ml_spread_divergence": True,
        "sbd_override": False,
        "low_volume_dog_flag": False,
        "line_moved_toward": "home",
    }
    slim = slim_candidate_trade_data(fat)
    signals = extract_signals({"league": "NFL", "tradeData": slim}, "moneyline")
    assert signals["tier"] == "A+"
    assert signals["exchange_edge"] == "1_5_to_3"
    assert signals["plus_pp"] == "ge_40"
    assert signals["handle_pct"] == "ge_70"
    assert signals["ml_spread_divergence"] is True
