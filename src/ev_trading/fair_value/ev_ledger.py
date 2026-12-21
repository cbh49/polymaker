"""NFL EV trade ledger: Convex claim/complete plus fee-adjusted edge filter.

Canonical tradeKey is `nfl-ev|{venue}|{market_id}|{side}`. Polymarket also
claims `{slug}|{outcome}` as a lock-only row so sharp/monitor cannot buy the
same CLOB token.
"""

from __future__ import annotations

from typing import Any, Protocol

from polymaker.trading.convex_trades import ClaimResult, prediction_date_today, trade_key

DEFAULT_MIN_EDGE_PCT = 5.0
NFL_EV_SOURCE = "nfl-ev"
NFL_EV_LEAGUE = "nfl"


class TradeLedger(Protocol):
    configured: bool

    def claim(
        self,
        *,
        trade_key_value: str,
        league: str,
        source: str,
        matchup: str,
        side: str,
        usd: float,
        prediction_date: str,
        slug: str | None = None,
        condition_id: str | None = None,
        venue: str | None = None,
        payload: dict[str, Any] | None = None,
        trade_data: dict[str, Any] | None = None,
    ) -> ClaimResult: ...

    def complete(
        self,
        trade_key_value: str,
        payload: dict[str, Any],
        *,
        token_id: str | None = None,
        start_time: int | None = None,
        buy_price: float | None = None,
        shares: float | None = None,
        venue: str | None = None,
    ) -> None: ...

    def release(self, trade_key_value: str) -> None: ...


def ev_source_for_league(league: str) -> str:
    norm = (league or NFL_EV_LEAGUE).strip().lower() or NFL_EV_LEAGUE
    return f"{norm}-ev"


def ev_trade_key(
    venue: str,
    market_id: str,
    side: str,
    *,
    league: str = NFL_EV_LEAGUE,
) -> str:
    return f"{ev_source_for_league(league)}|{venue}|{market_id.strip()}|{(side or '').strip().lower()}"


def nfl_ev_trade_key(venue: str, market_id: str, side: str) -> str:
    return ev_trade_key(venue, market_id, side, league=NFL_EV_LEAGUE)


def ev_player_lock_key(
    kickoff_date: str,
    matchup: str,
    player: str | None,
    stat: str,
    *,
    league: str = NFL_EV_LEAGUE,
) -> str:
    """Lock key ensuring at most one line per player+stat+game (or game+stat)."""
    import re

    def _norm(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())

    date_part = str(kickoff_date or "").strip()[:10]
    return (
        f"{ev_source_for_league(league)}-lock|{date_part}|{_norm(matchup)}|{_norm(player)}|{_norm(stat)}"
    )


def nfl_ev_player_lock_key(
    kickoff_date: str,
    matchup: str,
    player: str | None,
    stat: str,
) -> str:
    """Lock key ensuring at most one line per player+stat+game (or game+stat)."""
    return ev_player_lock_key(kickoff_date, matchup, player, stat, league=NFL_EV_LEAGUE)


def venues_from_trade_arg(trade: str | None) -> tuple[str, ...]:
    if trade == "both":
        return ("kalshi", "polymarket")
    if trade in {"kalshi", "polymarket"}:
        return (trade,)
    return ()


def poly_slug_lock_key(slug: str | None, outcome: str | None) -> str | None:
    if not slug or not outcome:
        return None
    return trade_key(slug, outcome)


def fee_adjusted_edge(row: dict[str, Any]) -> float | None:
    try:
        if row.get("fee_adjusted_edge") is not None:
            return float(row["fee_adjusted_edge"])
        if row.get("edge_pct") is not None:
            return float(row["edge_pct"]) / 100.0
    except (TypeError, ValueError):
        return None
    return None


def meets_min_edge(row: dict[str, Any], min_edge_pct: float) -> bool:
    edge = fee_adjusted_edge(row)
    if edge is None:
        return False
    return edge >= (min_edge_pct / 100.0)


def resolve_ledger(configured: TradeLedger | None, *, dry_run: bool) -> TradeLedger | None:
    if dry_run:
        return None
    if configured is not None:
        return configured
    from polymaker.trading.convex_trades import ConvexTradeClient

    return ConvexTradeClient()


def live_ledger_block(ledger: TradeLedger | None) -> str | None:
    if ledger is None or not getattr(ledger, "configured", False):
        return "convex unavailable (fail closed)"
    return None


SNAPSHOT_FIELDS = (
    "fair_prob",
    "market_price",
    "raw_edge",
    "fee_adjusted_edge",
    "edge_pct",
    "confidence",
    "rank_score",
    "n_books",
    "sigma_source",
    "role_bucket",
    "fit_r2",
    "line_delta",
    "is_extrapolation",
    "extrapolation_distance",
    "volume",
    "liquidity",
    "low_confidence",
    "stat",
    "player",
    "side",
    "market_line",
    "kickoff",
)


def signal_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """Priced-row metrics kept on tradeData after the fill overwrites payload."""
    snapshot: dict[str, Any] = {}
    for key in SNAPSHOT_FIELDS:
        value = row.get(key)
        if value is not None:
            snapshot[key] = value
    if "edge_pct" not in snapshot:
        edge = snapshot.get("fee_adjusted_edge")
        if isinstance(edge, (int, float)) and not isinstance(edge, bool):
            snapshot["edge_pct"] = round(float(edge) * 100.0, 3)
    return snapshot


def claim_nfl_ev(
    ledger: TradeLedger,
    *,
    venue: str,
    market_id: str,
    side: str,
    matchup: str,
    usd: float,
    payload: dict[str, Any],
    league: str = NFL_EV_LEAGUE,
    slug: str | None = None,
    condition_id: str | None = None,
    slug_lock_key: str | None = None,
    player_lock_key: str | None = None,
    trade_data: dict[str, Any] | None = None,
) -> tuple[list[str], str | None]:
    """Claim the canonical EV key for `league`, then optional slug and player-stat locks."""
    league_norm = (league or NFL_EV_LEAGUE).strip().lower() or NFL_EV_LEAGUE
    source = ev_source_for_league(league_norm)
    canonical = ev_trade_key(venue, market_id, side, league=league_norm)
    claim = ledger.claim(
        trade_key_value=canonical,
        league=league_norm,
        source=source,
        matchup=matchup,
        side=side,
        usd=usd,
        prediction_date=prediction_date_today(),
        slug=slug,
        condition_id=condition_id,
        venue=venue,
        payload=payload,
        trade_data=trade_data,
    )
    if not claim.claimed:
        return [], claim.detail
    claimed = [canonical]
    for lock_key in (slug_lock_key, player_lock_key):
        if not lock_key or lock_key in claimed:
            continue
        lock = ledger.claim(
            trade_key_value=lock_key,
            league=league_norm,
            source=source,
            matchup=matchup,
            side=side,
            usd=0.0,
            prediction_date=prediction_date_today(),
            slug=slug,
            condition_id=condition_id,
            venue=venue,
            payload={**payload, "lockOnly": True},
        )
        if not lock.claimed:
            release_keys(ledger, claimed)
            return [], lock.detail
        claimed.append(lock_key)
    return claimed, None


def release_keys(ledger: TradeLedger | None, keys: list[str]) -> None:
    if ledger is None:
        return
    for key in keys:
        ledger.release(key)
