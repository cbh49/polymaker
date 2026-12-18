"""Unit tests for EV selection, maker pricing, cross-venue pick, player lock, and kickoff expiry."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ev_trading.fair_value.ev_ledger import nfl_ev_player_lock_key
from ev_trading.fair_value.ev_maker_execute import (
    DEFAULT_EV_USD,
    EvMakerConfig,
    pick_best_ev_candidate,
    quote_ev_candidate,
    run_ev_maker_trades_async,
)
from ev_trading.fair_value.ev_selection import (
    SelectionConfig,
    filter_reason,
    group_ev_candidates,
)
from polymaker.domain import MarketMeta, TokenMeta
from polymaker.trading.convex_trades import ClaimResult
from polymaker.trading.resting import (
    ReconcileConfig,
    RestingBook,
    RestingOrder,
    reconcile_resting_orders,
)


def _future_kickoff(hours: int = 6) -> tuple[str, int]:
    dt = (datetime.now(UTC) + timedelta(hours=hours)).replace(microsecond=0)
    return dt.isoformat(), int(dt.timestamp())


def _sample_row(**overrides: Any) -> dict[str, Any]:
    kickoff, _ = _future_kickoff()
    now_iso = datetime.now(UTC).replace(microsecond=0).isoformat()
    base: dict[str, Any] = {
        "venue": "kalshi",
        "ticker": "KXNFLRECYDS-26DEC20KCBUF-KCTKELCE87-50",
        "market_id": "KXNFLRECYDS-26DEC20KCBUF-KCTKELCE87-50",
        "market": "Travis Kelce receiving_yards 49.5 over",
        "matchup": "KC @ BUF",
        "player": "Travis Kelce",
        "stat": "receiving_yards",
        "side": "over",
        "market_line": 49.5,
        "market_price": 0.54,
        "fair_prob": 0.64,
        "fee_adjusted_edge": 0.08,
        "edge_pct": 8.0,
        "confidence": 0.85,
        "kickoff": kickoff,
        "books_quoted_at": now_iso,
        "venue_quoted_at": now_iso,
    }
    base.update(overrides)
    return base


class FakeLedger:
    configured = True

    def __init__(self) -> None:
        self.claimed: set[str] = set()
        self.released: list[str] = []
        self.completed: list[tuple[str, dict[str, Any]]] = []

    def claim(self, *, trade_key_value: str, **kwargs: Any) -> ClaimResult:
        if trade_key_value in self.claimed:
            return ClaimResult(claimed=False, detail=f"duplicate {trade_key_value}")
        self.claimed.add(trade_key_value)
        return ClaimResult(claimed=True, detail="ok")

    def complete(self, trade_key_value: str, payload: dict[str, Any], **kwargs: Any) -> None:
        self.completed.append((trade_key_value, payload))

    def release(self, trade_key_value: str) -> None:
        self.claimed.discard(trade_key_value)
        self.released.append(trade_key_value)


class FakeKalshiClient:
    def __init__(self, asks: dict[str, float], *, fail_error: str | None = None) -> None:
        self.asks = asks
        self.fail_error = fail_error
        self.orders: list[dict[str, Any]] = []

    def get_market(self, ticker: str) -> dict[str, Any]:
        ask = self.asks[ticker]
        return {"market": {"yes_ask": ask, "yes_bid": round(ask - 0.02, 2)}}

    def create_event_order(self, **kwargs: Any) -> dict[str, Any]:
        self.orders.append(kwargs)
        if self.fail_error:
            raise RuntimeError(self.fail_error)
        return {"order_id": f"k-ord-{len(self.orders)}", "fill_count": "0.00", "remaining_count": kwargs["count"]}

    def get_order(self, order_id: str) -> dict[str, Any]:
        return {"order_id": order_id, "status": "canceled", "fill_count": 0}


class FakeGamma:
    def __init__(self, markets: dict[str, dict[str, Any]]) -> None:
        self.markets = markets

    async def market_by_id(self, market_id: str) -> dict[str, Any] | None:
        return self.markets.get(market_id)

    async def aclose(self) -> None:
        pass


class FakePolyGateway:
    def __init__(self, asks: dict[str, float], *, error: str | None = None) -> None:
        self.asks = asks
        self.error = error
        self.orders: list[dict[str, Any]] = []

    async def get_book(self, token_id: str) -> dict[str, float]:
        return {"best_ask": self.asks[token_id]}

    async def place_limit_buy(
        self,
        token_id: str,
        price: float,
        size: float,
        meta: MarketMeta,
        *,
        post_only: bool = True,
        expiration: int | None = None,
    ) -> dict[str, Any]:
        self.orders.append(
            {
                "token_id": token_id,
                "price": price,
                "size": size,
                "post_only": post_only,
                "expiration": expiration,
            }
        )
        if self.error:
            return {"order_id": None, "status": "failed", "error": self.error, "raw": {}}
        return {"order_id": f"p-ord-{len(self.orders)}", "status": "live", "error": None, "raw": {}}


def _gamma_prop_market(market_id: str, token_id: str, kickoff: str) -> dict[str, Any]:
    return {
        "id": market_id,
        "slug": f"nfl-kc-buf-recyd-{market_id}",
        "conditionId": f"cond-{market_id}",
        "question": "Travis Kelce Over 49.5 Receiving Yards?",
        "outcomes": '["Over", "Under"]',
        "clobTokenIds": f'["{token_id}", "tok-under-{market_id}"]',
        "outcomePrices": '["0.54", "0.46"]',
        "orderPriceMinTickSize": "0.01",
        "orderMinSize": "5",
        "acceptingOrders": True,
        "active": True,
        "closed": False,
        "startTime": kickoff,
    }


# ── 1. Price band & quality filters ──────────────────────────────────────
@pytest.mark.parametrize(
    ("price", "expected_ok"),
    [
        (0.39, False),
        (0.40, True),
        (0.58, True),
        (0.60, True),
        (0.61, False),
    ],
)
def test_price_band_edges(price: float, expected_ok: bool) -> None:
    row = _sample_row(market_price=price)
    reason = filter_reason(row, SelectionConfig())
    assert (reason is None) is expected_ok


def test_edge_and_fair_prob_filters() -> None:
    assert filter_reason(_sample_row(fee_adjusted_edge=0.049, edge_pct=4.9)) is not None
    assert filter_reason(_sample_row(fee_adjusted_edge=0.201, edge_pct=20.1)) is not None
    assert filter_reason(_sample_row(fair_prob=0.81)) is not None
    assert filter_reason(_sample_row(confidence=0.79)) is not None
    assert filter_reason(_sample_row(fee_adjusted_edge=0.20, edge_pct=20.0, fair_prob=0.80)) is None


# ── 2. Worse-price buffer & limit-price rule ─────────────────────────────
def test_worse_price_buffer_and_limit_rule() -> None:
    cfg = EvMakerConfig(usd=25.0)
    row = _sample_row(market_price=0.54, fair_prob=0.64)

    # Live 0.55 (+0.01 worse) passes; limit = min(0.54, 0.54) = 0.54
    cand, err = quote_ev_candidate(row, live_ask=0.55, cfg=cfg)
    assert err is None and cand is not None
    assert cand.quote.limit_price == pytest.approx(0.54)
    assert cand.quote.size == 46.0  # int(25 // 0.54) = 46

    # Live 0.56 (+0.02 worse) is skipped
    cand_bad, err_bad = quote_ev_candidate(row, live_ask=0.56, cfg=cfg)
    assert cand_bad is None and err_bad is not None and "ask moved" in err_bad

    # Live 0.51 (better odds) passes; limit = min(0.54, 0.50) = 0.50
    cand_better, err_better = quote_ev_candidate(row, live_ask=0.51, cfg=cfg)
    assert err_better is None and cand_better is not None
    assert cand_better.quote.limit_price == pytest.approx(0.50)
    assert cand_better.quote.size == 50.0  # int(25 // 0.50) = 50


def test_final_limit_price_respects_band() -> None:
    cfg = EvMakerConfig(usd=25.0)
    # Expected 0.40, live 0.40 -> maker_buy_price = 0.39 -> rejected by [0.40, 0.60]
    row = _sample_row(market_price=0.40, fair_prob=0.55)
    cand, err = quote_ev_candidate(row, live_ask=0.40, cfg=cfg)
    assert cand is None and err is not None and "outside" in err


# ── 3. Grouping & cross-venue selection ──────────────────────────────────
def test_grouping_one_per_player_stat_allows_different_stat() -> None:
    r1 = _sample_row(ticker="KX-20", market_line=20.0)
    r2 = _sample_row(ticker="KX-25", market_line=25.0)
    r3 = _sample_row(ticker="KX-RUSH-10", stat="rushing_yards", market_line=10.0)
    groups = group_ev_candidates([r1, r2, r3])
    assert len(groups) == 2
    sizes = sorted(len(v) for v in groups.values())
    assert sizes == [1, 2]


def test_cross_venue_pick_prefers_better_maker_edge() -> None:
    cfg = EvMakerConfig(usd=DEFAULT_EV_USD)
    # Same ask 0.54, same fair 0.64 -> Polymarket has 0 maker fee, Kalshi pays maker fee
    k_row = _sample_row(venue="kalshi", market_price=0.54, fair_prob=0.64)
    p_row = _sample_row(venue="polymarket", market_id="999", ticker=None, market_price=0.54, fair_prob=0.64)
    k_cand, _ = quote_ev_candidate(k_row, live_ask=0.54, cfg=cfg)
    p_cand, _ = quote_ev_candidate(p_row, live_ask=0.54, cfg=cfg)
    assert k_cand is not None and p_cand is not None
    assert pick_best_ev_candidate([k_cand, p_cand]) is p_cand

    # Kalshi cheaper by 2c overcomes maker fee and wins
    k_cheap, _ = quote_ev_candidate(k_row, live_ask=0.52, cfg=cfg)
    assert k_cheap is not None
    assert pick_best_ev_candidate([k_cheap, p_cand]) is k_cheap


# ── 4. Live placement: one rung, kickoff expiry, post-only cross ─────────
def test_live_kalshi_one_rung_and_kickoff_expiration(tmp_path: Path) -> None:
    kickoff, kickoff_unix = _future_kickoff()
    r20 = _sample_row(ticker="KX-20", market_id="KX-20", market_line=20.0, market_price=0.54, fair_prob=0.66, kickoff=kickoff)
    r25 = _sample_row(ticker="KX-25", market_id="KX-25", market_line=25.0, market_price=0.54, fair_prob=0.62, kickoff=kickoff)
    ledger = FakeLedger()
    k_client = FakeKalshiClient({"KX-20": 0.54, "KX-25": 0.54})
    cfg = EvMakerConfig(
        venues=("kalshi",),
        dry_run=False,
        resting_log=tmp_path / "ev_resting.json",
        filled_log=tmp_path / "ev_filled.jsonl",
        kalshi_filled_log=tmp_path / "k_filled.jsonl",
        poly_filled_log=tmp_path / "p_filled.jsonl",
        convex=ledger,
    )
    results = asyncio.run(
        run_ev_maker_trades_async({"tradable": [r20, r25]}, cfg, kalshi_client=k_client)
    )
    assert len(results) == 1
    assert results[0].action == "resting"
    assert results[0].market_id == "KX-20"
    assert len(k_client.orders) == 1
    assert k_client.orders[0]["post_only"] is True
    assert k_client.orders[0]["expiration_time"] == kickoff_unix

    # Second run for another rung on the same player+stat is blocked by local + Convex lock
    results2 = asyncio.run(
        run_ev_maker_trades_async({"tradable": [r25]}, cfg, kalshi_client=k_client)
    )
    assert results2[0].action == "skipped"
    assert len(k_client.orders) == 1


def test_live_polymarket_gtd_expiration_and_post_only_cross(tmp_path: Path) -> None:
    kickoff, kickoff_unix = _future_kickoff()
    p_row = _sample_row(
        venue="polymarket",
        ticker=None,
        market_id="5001",
        market_price=0.54,
        fair_prob=0.65,
        kickoff=kickoff,
    )
    gamma = FakeGamma({"5001": _gamma_prop_market("5001", "tok-5001", kickoff)})

    # Successful GTD placement
    ledger = FakeLedger()
    gw = FakePolyGateway({"tok-5001": 0.54})
    cfg = EvMakerConfig(
        venues=("polymarket",),
        dry_run=False,
        resting_log=tmp_path / "ev_resting.json",
        filled_log=tmp_path / "ev_filled.jsonl",
        kalshi_filled_log=tmp_path / "k_filled.jsonl",
        poly_filled_log=tmp_path / "p_filled.jsonl",
        convex=ledger,
    )
    res = asyncio.run(run_ev_maker_trades_async({"tradable": [p_row]}, cfg, gamma=gamma, gateway=gw))
    assert res[0].action == "resting"
    assert gw.orders[0]["post_only"] is True
    assert gw.orders[0]["expiration"] == kickoff_unix

    # Post-only cross rejection -> skipped and all claimed keys released
    ledger2 = FakeLedger()
    gw_cross = FakePolyGateway({"tok-5001": 0.54}, error="post-only order would cross book")
    cfg2 = EvMakerConfig(
        venues=("polymarket",),
        dry_run=False,
        resting_log=tmp_path / "ev_resting2.json",
        filled_log=tmp_path / "ev_filled2.jsonl",
        kalshi_filled_log=tmp_path / "k_filled2.jsonl",
        poly_filled_log=tmp_path / "p_filled2.jsonl",
        convex=ledger2,
    )
    res2 = asyncio.run(run_ev_maker_trades_async({"tradable": [p_row]}, cfg2, gamma=gamma, gateway=gw_cross))
    assert res2[0].action == "skipped"
    assert "post-only rejected" in res2[0].detail
    assert len(ledger2.claimed) == 0


# ── 5. Lock held on partial/full fill, released on zero-fill expiry ──────
def test_reconcile_releases_lock_on_zero_fill_and_holds_on_partial_fill(tmp_path: Path) -> None:
    lock_key = nfl_ev_player_lock_key("2026-12-20", "KC @ BUF", "Travis Kelce", "receiving_yards")
    canonical = "nfl-ev|kalshi|KX-20|yes"

    # Zero-fill expired/canceled order -> releases both canonical and player lock
    ledger_zero = FakeLedger()
    ledger_zero.claimed.update({canonical, lock_key})
    book_zero = RestingBook(tmp_path / "zero.json")
    book_zero.add(
        RestingOrder(
            venue="kalshi",
            order_id="ord-zero",
            canonical=canonical,
            limit_price=0.53,
            size=47.0,
            claimed_keys=[canonical, lock_key],
            ticker="KX-20",
            kalshi_side="yes",
        )
    )
    k_zero = FakeKalshiClient({})
    res_zero = asyncio.run(
        reconcile_resting_orders(
            book_zero,
            ReconcileConfig(
                filled_log=str(tmp_path / "zero_fills.jsonl"),
                maker_fills_log=str(tmp_path / "zero_events.jsonl"),
                cancel_window_minutes=0.0,
            ),
            kalshi_client=k_zero,
            convex=ledger_zero,
        )
    )
    assert res_zero[0].action == "cancelled"
    assert lock_key not in ledger_zero.claimed
    assert canonical not in ledger_zero.claimed

    # Partial fill canceled/expired -> completes with actual shares & holds player lock
    ledger_part = FakeLedger()
    ledger_part.claimed.update({canonical, lock_key})
    book_part = RestingBook(tmp_path / "part.json")
    book_part.add(
        RestingOrder(
            venue="kalshi",
            order_id="ord-part",
            canonical=canonical,
            limit_price=0.53,
            size=47.0,
            claimed_keys=[canonical, lock_key],
            ticker="KX-20",
            kalshi_side="yes",
        )
    )

    class PartialKalshi(FakeKalshiClient):
        def get_order(self, order_id: str) -> dict[str, Any]:
            return {"order_id": order_id, "status": "canceled", "fill_count_fp": "20.00"}

    res_part = asyncio.run(
        reconcile_resting_orders(
            book_part,
            ReconcileConfig(
                filled_log=str(tmp_path / "part_fills.jsonl"),
                maker_fills_log=str(tmp_path / "part_events.jsonl"),
                cancel_window_minutes=0.0,
            ),
            kalshi_client=PartialKalshi({}),
            convex=ledger_part,
        )
    )
    assert res_part[0].action == "partial"
    assert lock_key in ledger_part.claimed
    assert ledger_part.completed[0][1]["shares"] == 20.0
