"""Cross-venue post-only maker execution for NFL +EV opportunities.

Replaces the legacy taker (Kalshi IOC / Polymarket FAK) paths with resting
post-only limit orders expiring at kickoff, one line per player+stat+game,
comparing Kalshi and Polymarket on fee-adjusted maker edge.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ev_trading.fair_value import order_placement
from ev_trading.fair_value.ev_ledger import (
    DEFAULT_MIN_EDGE_PCT,
    NFL_EV_LEAGUE,
    TradeLedger,
    claim_nfl_ev,
    ev_player_lock_key,
    ev_trade_key,
    live_ledger_block,
    poly_slug_lock_key,
    release_keys,
    resolve_ledger,
    signal_snapshot,
)
from ev_trading.fair_value.ev_selection import (
    DEFAULT_MAX_EDGE_PCT,
    DEFAULT_MAX_FAIR_PROB,
    DEFAULT_MAX_PRICE,
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_MIN_PRICE,
    DEFAULT_WORSE_PRICE_BUFFER,
    SelectionConfig,
    ev_group_tuple,
    group_ev_candidates,
    price_in_band,
)
from ev_trading.fair_value.freshness import (
    MAX_BOOK_VENUE_LAG_SECONDS,
    execution_block,
    parse_utc,
)
from ev_trading.fair_value.kalshi_execute import (
    DEFAULT_FILLED_LOG as DEFAULT_KALSHI_FILLED_LOG,
    KalshiTradingClient,
    _live_ask as kalshi_live_ask,
    kalshi_outcome_side,
    load_tradable_rows,
    send_kalshi_maker,
)
from ev_trading.fair_value.polymarket_execute import (
    DEFAULT_FILLED_LOG as DEFAULT_POLY_FILLED_LOG,
    GammaMarketSource,
    poly_trade_side,
    token_for_poly_side,
)
from ev_trading.fair_value.report import FairValueReport
from polymaker.catalog.gamma import parse_market
from polymaker.catalog.sports import DEFAULT_PREGAME_BUFFER_MINUTES, is_pre_game
from polymaker.config import KalshiMakerFeeConfig
from polymaker.domain import MarketMeta, TokenMeta
from polymaker.trading.maker import (
    DEFAULT_OFFSET,
    DEFAULT_TICK,
    TIE_EPSILON,
    MakerQuote,
    VenueName,
    assert_below_ask,
    effective_price,
    kalshi_maker_fee,
    kalshi_size,
    maker_buy_price,
    polymarket_maker_fee,
    polymarket_size,
)
from polymaker.trading.resting import (
    ReconcileConfig,
    ReconcileResult,
    RestingBook,
    RestingOrder,
    cancel_resting,
    reconcile_resting_orders,
)

DEFAULT_EV_USD = 25.0
_BOT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EV_RESTING_LOG = _BOT_ROOT / "journal" / "ev_resting_orders.json"
DEFAULT_EV_FILLED_LOG = _BOT_ROOT / "journal" / "ev_maker_fills.jsonl"
DEFAULT_EV_MAKER_FILLS_LOG = _BOT_ROOT / "journal" / "ev_maker_fill_events.jsonl"


@dataclass(frozen=True, slots=True)
class EvMakerConfig:
    league: str = NFL_EV_LEAGUE
    usd: float = DEFAULT_EV_USD
    venues: tuple[str, ...] = ("kalshi", "polymarket")
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    min_edge_pct: float = DEFAULT_MIN_EDGE_PCT
    max_edge_pct: float = DEFAULT_MAX_EDGE_PCT
    max_fair_prob: float = DEFAULT_MAX_FAIR_PROB
    min_price: float = DEFAULT_MIN_PRICE
    max_price: float = DEFAULT_MAX_PRICE
    worse_price_buffer: float = DEFAULT_WORSE_PRICE_BUFFER
    maker_offset: float = DEFAULT_OFFSET
    post_only: bool = True
    tie_venue: VenueName = "polymarket"
    dry_run: bool = True
    refresh_quote: bool = True
    pregame_buffer_minutes: float = DEFAULT_PREGAME_BUFFER_MINUTES
    max_lag_seconds: float = MAX_BOOK_VENUE_LAG_SECONDS
    resting_log: Path = DEFAULT_EV_RESTING_LOG
    filled_log: Path = DEFAULT_EV_FILLED_LOG
    maker_fills_log: Path = DEFAULT_EV_MAKER_FILLS_LOG
    kalshi_filled_log: Path = DEFAULT_KALSHI_FILLED_LOG
    poly_filled_log: Path = DEFAULT_POLY_FILLED_LOG
    config_dir: str = "config"
    kalshi_fees: KalshiMakerFeeConfig | None = None
    convex: TradeLedger | None = None

    def selection_config(self) -> SelectionConfig:
        return SelectionConfig(
            venues=self.venues,
            min_confidence=self.min_confidence,
            min_edge_pct=self.min_edge_pct,
            max_edge_pct=self.max_edge_pct,
            max_fair_prob=self.max_fair_prob,
            min_price=self.min_price,
            max_price=self.max_price,
        )


@dataclass(frozen=True, slots=True)
class QuotedEvCandidate:
    row: dict[str, Any]
    venue: VenueName
    market_id: str
    side: str
    expected_price: float
    live_ask: float
    quote: MakerQuote
    maker_edge: float
    meta: MarketMeta | None = None
    token: TokenMeta | None = None


@dataclass(slots=True)
class EvMakerResult:
    group_key: str
    venue: str
    market: str
    market_id: str
    side: str
    action: str  # resting | dry_run | skipped | failed
    detail: str = ""
    usd: float = 0.0
    size: float = 0.0
    limit_price: float | None = None
    effective_price: float | None = None
    maker_edge: float | None = None
    order_id: str | None = None
    response: dict[str, Any] = field(default_factory=dict)


def quote_ev_candidate(
    row: dict[str, Any],
    *,
    live_ask: float,
    cfg: EvMakerConfig,
    tick: float = DEFAULT_TICK,
    min_size: float = 0.0,
    meta: MarketMeta | None = None,
    token: TokenMeta | None = None,
) -> tuple[QuotedEvCandidate | None, str | None]:
    """Validate live ask against buffer, compute maker limit & fee-adjusted edge."""
    venue_raw = str(row.get("venue") or "").strip().lower()
    if venue_raw not in {"kalshi", "polymarket"}:
        return None, f"unsupported venue {venue_raw!r}"
    venue: VenueName = venue_raw  # type: ignore[assignment]

    try:
        expected = float(row.get("market_price"))
        fair_prob = float(row.get("fair_prob"))
    except (TypeError, ValueError):
        return None, "missing market_price or fair_prob"

    ask = float(live_ask)
    if not 0.0 < ask < 1.0:
        return None, f"invalid live ask {ask}"

    # Worse-price buffer: skip if live ask moved above expected + buffer.
    # Better prices (lower ask) always pass.
    if ask > expected + cfg.worse_price_buffer + 1e-9:
        return None, f"ask moved {expected:.2f} -> {ask:.2f} (>{cfg.worse_price_buffer:.2f} buffer)"

    below_ask = maker_buy_price(ask, tick=tick, offset=cfg.maker_offset)
    if below_ask is None:
        return None, f"no valid maker price below ask {ask:.4f}"

    limit_price = min(expected, below_ask)
    try:
        assert_below_ask(limit_price, ask)
    except ValueError as exc:
        return None, str(exc)

    if not price_in_band(limit_price, min_price=cfg.min_price, max_price=cfg.max_price):
        return (
            None,
            f"limit {limit_price:.2f} outside [{cfg.min_price:.2f}, {cfg.max_price:.2f}]",
        )

    market_id = str(row.get("ticker") or row.get("market_id") or "").strip()
    if not market_id:
        return None, "missing market_id/ticker"

    try:
        side = (
            kalshi_outcome_side(str(row.get("side") or ""))
            if venue == "kalshi"
            else poly_trade_side(row)
        )
    except ValueError as exc:
        return None, str(exc)

    if venue == "polymarket":
        size: float = polymarket_size(cfg.usd, limit_price, min_size)
        if size <= 0:
            return None, f"cannot size ${cfg.usd:.2f} at {limit_price:.4f} (min {min_size:g})"
        fee = polymarket_maker_fee(size, limit_price)
    else:
        size = float(kalshi_size(cfg.usd, limit_price))
        if size < 1:
            return None, f"cannot size ${cfg.usd:.2f} at {limit_price:.4f}"
        fee_cfg = cfg.kalshi_fees or KalshiMakerFeeConfig()
        fee = kalshi_maker_fee(
            int(size),
            limit_price,
            enabled=fee_cfg.enabled_for(market_id),
            rate=fee_cfg.rate,
        )

    eff = effective_price(limit_price, fee, size)
    maker_edge = fair_prob - eff
    if maker_edge * 100.0 < cfg.min_edge_pct - 1e-9:
        return (
            None,
            f"maker edge {maker_edge * 100.0:.2f}% < {cfg.min_edge_pct:g}%",
        )

    quote = MakerQuote(
        venue=venue,
        ask=ask,
        limit_price=limit_price,
        size=size,
        fee=fee,
        effective_price=eff,
        usd=round(limit_price * size, 4),
    )
    return (
        QuotedEvCandidate(
            row=row,
            venue=venue,
            market_id=market_id,
            side=side,
            expected_price=expected,
            live_ask=ask,
            quote=quote,
            maker_edge=maker_edge,
            meta=meta,
            token=token,
        ),
        None,
    )


def pick_best_ev_candidate(
    candidates: list[QuotedEvCandidate],
    *,
    tie_venue: VenueName = "polymarket",
    epsilon: float = TIE_EPSILON,
) -> QuotedEvCandidate | None:
    """Highest fee-adjusted maker_edge wins; ties within epsilon go to tie_venue."""
    if not candidates:
        return None
    best_edge = max(c.maker_edge for c in candidates)
    near = [c for c in candidates if best_edge - c.maker_edge <= epsilon]
    for c in near:
        if c.venue == tie_venue:
            return c
    return max(near, key=lambda c: c.maker_edge)


async def reconcile_ev_resting_orders(
    cfg: EvMakerConfig | None = None,
    *,
    kalshi_client: Any = None,
    gateway: Any = None,
    convex: Any = None,
) -> list[ReconcileResult]:
    """Reconcile open EV resting orders; never cancel for proximity (orders expire at kickoff)."""
    c = cfg or EvMakerConfig()
    book = RestingBook(c.resting_log)
    if not book.load():
        return []
    rec_cfg = ReconcileConfig(
        filled_log=str(c.filled_log),
        maker_fills_log=str(c.maker_fills_log),
        cancel_window_minutes=0.0,
    )
    return await reconcile_resting_orders(
        book,
        rec_cfg,
        gateway=gateway,
        kalshi_client=kalshi_client,
        convex=convex,
        dry_run=c.dry_run,
    )


def run_ev_maker_trades(
    source: FairValueReport | dict[str, Any] | Path | str,
    cfg: EvMakerConfig | None = None,
    *,
    kalshi_client: KalshiTradingClient | None = None,
    gamma: GammaMarketSource | None = None,
    gateway: Any = None,
) -> list[EvMakerResult]:
    """Sync wrapper for `run_ev_maker_trades_async`."""
    return asyncio.run(
        run_ev_maker_trades_async(
            source,
            cfg,
            kalshi_client=kalshi_client,
            gamma=gamma,
            gateway=gateway,
        )
    )


async def run_ev_maker_trades_async(
    source: FairValueReport | dict[str, Any] | Path | str,
    cfg: EvMakerConfig | None = None,
    *,
    kalshi_client: KalshiTradingClient | None = None,
    gamma: GammaMarketSource | None = None,
    gateway: Any = None,
) -> list[EvMakerResult]:
    """Filter, group by player+stat, quote live, pick best venue/line, rest post-only."""
    c = cfg or EvMakerConfig()
    grouped = group_ev_candidates(load_tradable_rows(source), c.selection_config())
    if not grouped:
        return []

    if not c.dry_run and not order_placement.ENABLED:
        return [
            EvMakerResult(
                group_key=_group_lock_key(gkey, league=c.league),
                venue=str(rows[0].get("venue") or ""),
                market=str(rows[0].get("market") or ""),
                market_id=str(rows[0].get("ticker") or rows[0].get("market_id") or ""),
                side=str(rows[0].get("side") or ""),
                action="skipped",
                detail=order_placement.PAUSE_DETAIL,
            )
            for gkey, rows in grouped.items()
        ]

    local_locks = _load_local_locks(c)
    ledger = resolve_ledger(c.convex, dry_run=c.dry_run)

    owns_kalshi = False
    owns_gamma = False
    owns_gw = False
    k_client = kalshi_client
    g_client = gamma
    gw_client = gateway
    need_kalshi = "kalshi" in {v.lower() for v in c.venues}
    need_poly = "polymarket" in {v.lower() for v in c.venues}

    if not c.dry_run:
        if need_kalshi and k_client is None:
            from ev_trading.venues.kalshi.api import KalshiClient

            k_client = KalshiClient.from_env(require_auth=True)
            owns_kalshi = True
        if need_poly and g_client is None:
            from polymaker.catalog.gamma import GammaClient

            g_client = GammaClient()
            owns_gamma = True
        if need_poly and gw_client is None:
            from polymaker.config import Config
            from polymaker.execution.gateway import ExecutionGateway

            gw_client = ExecutionGateway(Config.load(c.config_dir), paper=False)
            owns_gw = True
            await gw_client.connect()

    results: list[EvMakerResult] = []
    try:
        for gkey, rows in grouped.items():
            res = await _trade_group(
                gkey,
                rows,
                c,
                local_locks,
                k_client,
                g_client,
                gw_client,
                ledger,
            )
            results.append(res)
    finally:
        if owns_kalshi and k_client is not None:
            close = getattr(k_client, "close", None)
            if callable(close):
                close()
        if owns_gamma and g_client is not None:
            await g_client.aclose()
        if owns_gw and gw_client is not None:
            gw_client.close()

    return results


async def _trade_group(
    gkey: tuple[str, str, str, str],
    rows: list[dict[str, Any]],
    cfg: EvMakerConfig,
    local_locks: set[str],
    kalshi_client: KalshiTradingClient | None,
    gamma: GammaMarketSource | None,
    gateway: Any,
    ledger: TradeLedger | None,
) -> EvMakerResult:
    lock_key = _group_lock_key(gkey, league=cfg.league)
    first = rows[0]
    first_id = str(first.get("ticker") or first.get("market_id") or "")
    first_market = str(first.get("market") or first_id)

    if lock_key in local_locks:
        return EvMakerResult(
            group_key=lock_key,
            venue=str(first.get("venue") or ""),
            market=first_market,
            market_id=first_id,
            side=str(first.get("side") or ""),
            action="skipped",
            detail="player+stat already resting or filled",
        )

    quoted: list[QuotedEvCandidate] = []
    skip_notes: list[str] = []
    for row in rows:
        cand, why = await _quote_row(row, cfg, kalshi_client, gamma, gateway)
        if cand is not None:
            quoted.append(cand)
        elif why:
            skip_notes.append(f"{row.get('venue')}:{why}")

    chosen = pick_best_ev_candidate(quoted, tie_venue=cfg.tie_venue)
    if chosen is None:
        return EvMakerResult(
            group_key=lock_key,
            venue=str(first.get("venue") or ""),
            market=first_market,
            market_id=first_id,
            side=str(first.get("side") or ""),
            action="skipped",
            detail="; ".join(skip_notes[:3]) or "no valid maker quote",
        )

    market_label = str(chosen.row.get("market") or chosen.market_id)
    if cfg.dry_run:
        return EvMakerResult(
            group_key=lock_key,
            venue=chosen.venue,
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="dry_run",
            detail=f"post-only limit (edge {chosen.maker_edge * 100.0:.2f}%)",
            usd=chosen.quote.usd,
            size=chosen.quote.size,
            limit_price=chosen.quote.limit_price,
            effective_price=chosen.quote.effective_price,
            maker_edge=chosen.maker_edge,
        )

    blocked = live_ledger_block(ledger)
    if blocked:
        return EvMakerResult(
            group_key=lock_key,
            venue=chosen.venue,
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="skipped",
            detail=blocked,
        )

    clock_block = execution_block(
        chosen.row,
        buffer_minutes=cfg.pregame_buffer_minutes,
        max_lag_seconds=cfg.max_lag_seconds,
    )
    if clock_block:
        return EvMakerResult(
            group_key=lock_key,
            venue=chosen.venue,
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="skipped",
            detail=clock_block,
        )

    kickoff_iso = str(chosen.row.get("kickoff") or "")
    kickoff_dt = parse_utc(kickoff_iso)
    if kickoff_dt is None:
        return EvMakerResult(
            group_key=lock_key,
            venue=chosen.venue,
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="skipped",
            detail="missing kickoff",
        )
    kickoff_unix = int(kickoff_dt.timestamp())

    slug = chosen.meta.slug if chosen.meta is not None else None
    condition_id = chosen.meta.condition_id if chosen.meta is not None else None
    slug_lock = (
        poly_slug_lock_key(slug, chosen.token.outcome)
        if chosen.venue == "polymarket" and chosen.token is not None
        else None
    )

    assert ledger is not None
    claimed, claim_err = claim_nfl_ev(
        ledger,
        venue=chosen.venue,
        market_id=chosen.market_id,
        side=chosen.side,
        matchup=str(chosen.row.get("matchup") or market_label),
        usd=chosen.quote.usd,
        league=cfg.league,
        slug=slug,
        condition_id=condition_id,
        slug_lock_key=slug_lock,
        player_lock_key=lock_key,
        payload={
            "market_id": chosen.market_id,
            "ticker": chosen.market_id if chosen.venue == "kalshi" else None,
            "side": chosen.side,
            "ask": chosen.live_ask,
            "limit_price": chosen.quote.limit_price,
            "effective_price": chosen.quote.effective_price,
            "size": chosen.quote.size,
            "fee": chosen.quote.fee,
            "maker": True,
            "expiration_time": kickoff_unix,
            "fee_adjusted_edge": chosen.maker_edge,
            "confidence": chosen.row.get("confidence"),
            "venue": chosen.venue,
            "player_lock_key": lock_key,
        },
        trade_data=signal_snapshot(chosen.row),
    )
    if claim_err:
        return EvMakerResult(
            group_key=lock_key,
            venue=chosen.venue,
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="skipped",
            detail=claim_err,
        )

    if chosen.venue == "kalshi":
        return await _place_kalshi_maker(
            chosen,
            lock_key,
            kickoff_iso,
            kickoff_unix,
            claimed,
            local_locks,
            cfg,
            kalshi_client,
            ledger,
        )
    return await _place_poly_maker(
        chosen,
        lock_key,
        kickoff_iso,
        kickoff_unix,
        claimed,
        local_locks,
        cfg,
        gateway,
        ledger,
    )


async def _quote_row(
    row: dict[str, Any],
    cfg: EvMakerConfig,
    kalshi_client: KalshiTradingClient | None,
    gamma: GammaMarketSource | None,
    gateway: Any,
) -> tuple[QuotedEvCandidate | None, str | None]:
    venue = str(row.get("venue") or "").strip().lower()
    market_id = str(row.get("ticker") or row.get("market_id") or "").strip()
    try:
        expected = float(row.get("market_price"))
    except (TypeError, ValueError):
        return None, "missing market_price"

    if cfg.dry_run or not cfg.refresh_quote:
        return quote_ev_candidate(row, live_ask=expected, cfg=cfg)

    if venue == "kalshi":
        if kalshi_client is None:
            return None, "no Kalshi client"
        try:
            live = kalshi_client.get_market(market_id)
        except Exception as exc:  # noqa: BLE001
            return None, f"quote refresh failed: {exc}"
        live_ask = kalshi_live_ask(live, str(row.get("side") or ""))
        if live_ask is None:
            return None, "live ask missing"
        return quote_ev_candidate(row, live_ask=live_ask, cfg=cfg)

    if venue == "polymarket":
        if gamma is None or gateway is None:
            return None, "no Polymarket client"
        try:
            raw = await gamma.market_by_id(market_id)
        except Exception as exc:  # noqa: BLE001
            return None, f"gamma fetch failed: {exc}"
        if not raw:
            return None, "gamma market missing"
        meta = parse_market(raw)
        if meta is None:
            return None, "market not accepting orders"
        if meta.start_time_iso and not is_pre_game(
            {"startTime": meta.start_time_iso},
            cfg.pregame_buffer_minutes,
        ):
            return None, "not pre-game (startTime)"
        try:
            side = poly_trade_side(row)
            token = token_for_poly_side(meta, side, str(row.get("matchup") or ""))
        except ValueError as exc:
            return None, str(exc)
        book = await gateway.get_book(token.token_id)
        live = book.get("best_ask") if book else None
        if live is None or live <= 0 or live >= 1:
            return None, "live ask missing"
        return quote_ev_candidate(
            row,
            live_ask=float(live),
            cfg=cfg,
            tick=float(meta.tick_size or DEFAULT_TICK),
            min_size=float(meta.min_order_size or 0.0),
            meta=meta,
            token=token,
        )

    return None, f"unsupported venue {venue!r}"


async def _place_kalshi_maker(
    chosen: QuotedEvCandidate,
    lock_key: str,
    kickoff_iso: str,
    kickoff_unix: int,
    claimed: list[str],
    local_locks: set[str],
    cfg: EvMakerConfig,
    kalshi_client: KalshiTradingClient | None,
    ledger: TradeLedger,
) -> EvMakerResult:
    market_label = str(chosen.row.get("market") or chosen.market_id)
    if kalshi_client is None:
        release_keys(ledger, claimed)
        return EvMakerResult(
            group_key=lock_key,
            venue="kalshi",
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="failed",
            detail="no Kalshi client",
        )
    try:
        placed = send_kalshi_maker(
            kalshi_client,
            ticker=chosen.market_id,
            side=chosen.side,
            limit_price=chosen.quote.limit_price,
            contracts=int(chosen.quote.size),
            post_only=cfg.post_only,
            expiration_time=kickoff_unix,
        )
    except Exception as exc:  # noqa: BLE001
        release_keys(ledger, claimed)
        text = str(exc)
        crossed = any(w in text.lower() for w in ("post_only", "post-only", "cross"))
        return EvMakerResult(
            group_key=lock_key,
            venue="kalshi",
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="skipped" if crossed else "failed",
            detail=(f"post-only rejected (would cross): {text}" if crossed else text),
        )

    order_id = placed.get("order_id")
    if not order_id:
        release_keys(ledger, claimed)
        return EvMakerResult(
            group_key=lock_key,
            venue="kalshi",
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="failed",
            detail="kalshi returned no order_id",
            response=placed.get("response") or {},
        )

    rec = RestingOrder(
        venue="kalshi",
        order_id=str(order_id),
        canonical=ev_trade_key("kalshi", chosen.market_id, chosen.side, league=cfg.league),
        limit_price=chosen.quote.limit_price,
        size=chosen.quote.size,
        claimed_keys=list(claimed),
        league=cfg.league,
        matchup=str(chosen.row.get("matchup") or market_label),
        side=chosen.side,
        usd=chosen.quote.usd,
        ask=chosen.live_ask,
        start_time=kickoff_iso,
        ticker=chosen.market_id,
        kalshi_side=chosen.side,
        client_order_id=placed.get("client_order_id"),
    )
    return await _save_resting(
        chosen,
        lock_key,
        rec,
        claimed,
        local_locks,
        cfg,
        kalshi_client=kalshi_client,
        gateway=None,
        ledger=ledger,
        response=placed.get("response") or {},
    )


async def _place_poly_maker(
    chosen: QuotedEvCandidate,
    lock_key: str,
    kickoff_iso: str,
    kickoff_unix: int,
    claimed: list[str],
    local_locks: set[str],
    cfg: EvMakerConfig,
    gateway: Any,
    ledger: TradeLedger,
) -> EvMakerResult:
    market_label = str(chosen.row.get("market") or chosen.market_id)
    if gateway is None or chosen.meta is None or chosen.token is None:
        release_keys(ledger, claimed)
        return EvMakerResult(
            group_key=lock_key,
            venue="polymarket",
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="failed",
            detail="polymarket client/meta missing",
        )
    try:
        placed = await gateway.place_limit_buy(
            chosen.token.token_id,
            chosen.quote.limit_price,
            chosen.quote.size,
            chosen.meta,
            post_only=cfg.post_only,
            expiration=kickoff_unix,
        )
    except Exception as exc:  # noqa: BLE001
        release_keys(ledger, claimed)
        return EvMakerResult(
            group_key=lock_key,
            venue="polymarket",
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="failed",
            detail=f"order error: {exc}",
        )

    order_id = placed.get("order_id")
    error = placed.get("error")
    if error or not order_id:
        release_keys(ledger, claimed)
        text = str(error or "no order id")
        crossed = any(
            w in text.lower() for w in ("cross", "post only", "post-only", "taker")
        )
        return EvMakerResult(
            group_key=lock_key,
            venue="polymarket",
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="skipped" if crossed else "failed",
            detail=(f"post-only rejected (would cross): {text}" if crossed else f"order error: {text}"),
            response=placed.get("raw") or {},
        )

    rec = RestingOrder(
        venue="polymarket",
        order_id=str(order_id),
        canonical=ev_trade_key("polymarket", chosen.market_id, chosen.side, league=cfg.league),
        limit_price=chosen.quote.limit_price,
        size=chosen.quote.size,
        claimed_keys=list(claimed),
        slug_key=poly_slug_lock_key(chosen.meta.slug, chosen.token.outcome),
        league=cfg.league,
        matchup=str(chosen.row.get("matchup") or market_label),
        side=chosen.token.outcome,
        usd=chosen.quote.usd,
        ask=chosen.live_ask,
        start_time=kickoff_iso,
        token_id=chosen.token.token_id,
        slug=chosen.meta.slug,
    )
    return await _save_resting(
        chosen,
        lock_key,
        rec,
        claimed,
        local_locks,
        cfg,
        kalshi_client=None,
        gateway=gateway,
        ledger=ledger,
        response=placed.get("raw") or {},
    )


async def _save_resting(
    chosen: QuotedEvCandidate,
    lock_key: str,
    rec: RestingOrder,
    claimed: list[str],
    local_locks: set[str],
    cfg: EvMakerConfig,
    *,
    kalshi_client: Any,
    gateway: Any,
    ledger: TradeLedger,
    response: dict[str, Any],
) -> EvMakerResult:
    market_label = str(chosen.row.get("market") or chosen.market_id)
    try:
        RestingBook(cfg.resting_log).add(rec)
    except Exception as exc:  # noqa: BLE001
        ok, _reason, _ = await cancel_resting(rec, gateway, kalshi_client)
        if ok:
            release_keys(ledger, claimed)
        return EvMakerResult(
            group_key=lock_key,
            venue=chosen.venue,
            market=market_label,
            market_id=chosen.market_id,
            side=chosen.side,
            action="failed",
            detail=f"could not save resting order ({exc}); {'cancelled' if ok else 'cancel failed'}",
            order_id=rec.order_id,
            response=response,
        )

    local_locks.add(lock_key)
    local_locks.update(claimed)
    return EvMakerResult(
        group_key=lock_key,
        venue=chosen.venue,
        market=market_label,
        market_id=chosen.market_id,
        side=chosen.side,
        action="resting",
        detail=f"resting {rec.size:g} @ {rec.limit_price:.2f} (ask {rec.ask:.2f}) order={rec.order_id}",
        usd=chosen.quote.usd,
        size=chosen.quote.size,
        limit_price=chosen.quote.limit_price,
        effective_price=chosen.quote.effective_price,
        maker_edge=chosen.maker_edge,
        order_id=rec.order_id,
        response=response,
    )


def render_ev_maker_results(results: list[EvMakerResult]) -> None:
    if not results:
        print("ev maker trades: none matched selection filters")
        return
    print(f"ev maker trades: {len(results)}")
    for row in results:
        px = f"{row.limit_price:.2f}" if row.limit_price is not None else "—"
        edge = f"{row.maker_edge * 100.0:.1f}%" if row.maker_edge is not None else "—"
        print(
            f"  {row.action:<8} {row.venue:<10} ${row.usd:<6.2f} {row.size:>5.1f} @{px} "
            f"edge={edge:<5} {row.side:<6} {row.market_id}  {row.market}  {row.detail}"
        )


def _group_lock_key(gkey: tuple[str, str, str, str], *, league: str = NFL_EV_LEAGUE) -> str:
    date_part, matchup_part, player_part, stat_part = gkey
    return ev_player_lock_key(date_part, matchup_part, player_part, stat_part, league=league)


def _load_local_locks(cfg: EvMakerConfig) -> set[str]:
    locks: set[str] = set()
    for order in RestingBook(cfg.resting_log).load():
        locks.add(order.canonical)
        locks.update(order.claimed_keys)
    for log_path in (cfg.filled_log, cfg.kalshi_filled_log, cfg.poly_filled_log):
        path = Path(log_path)
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            for field_name in ("key", "trade_key", "canonical", "player_lock_key"):
                val = row.get(field_name)
                if val:
                    locks.add(str(val))
            claimed = row.get("claimed_keys")
            if isinstance(claimed, list):
                locks.update(str(k) for k in claimed if k)
    return locks
