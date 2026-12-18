"""Selection filters and player+stat grouping for NFL +EV maker trading.

Pure functions shared by Kalshi and Polymarket execution so both venues apply
the exact same quality gates and compete within one group per player+stat+game.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from ev_trading.fair_value.ev_ledger import DEFAULT_MIN_EDGE_PCT, fee_adjusted_edge
from ev_trading.fair_value.models import PricedOpportunity

ALLOWED_VENUES = frozenset({"kalshi", "polymarket"})

DEFAULT_MIN_CONFIDENCE = 0.80
DEFAULT_MAX_EDGE_PCT = 20.0
DEFAULT_MAX_FAIR_PROB = 0.80
DEFAULT_MIN_PRICE = 0.40
DEFAULT_MAX_PRICE = 0.60
DEFAULT_WORSE_PRICE_BUFFER = 0.01

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True, slots=True)
class SelectionConfig:
    venues: tuple[str, ...] = ("kalshi", "polymarket")
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    min_edge_pct: float = DEFAULT_MIN_EDGE_PCT
    max_edge_pct: float = DEFAULT_MAX_EDGE_PCT
    max_fair_prob: float = DEFAULT_MAX_FAIR_PROB
    min_price: float = DEFAULT_MIN_PRICE
    max_price: float = DEFAULT_MAX_PRICE


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_row(raw: PricedOpportunity | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw, PricedOpportunity):
        return raw.to_dict()
    return dict(raw)


def normalize_token(value: Any) -> str:
    """Lowercase alphanumeric slug for stable grouping and lock keys."""
    text = str(value or "").strip().lower()
    return _NON_ALNUM_RE.sub("", text)


def kickoff_date_of(row: dict[str, Any]) -> str:
    """Extract YYYY-MM-DD from `kickoff` (or empty string if missing)."""
    kickoff = str(row.get("kickoff") or "").strip()
    if len(kickoff) >= 10 and kickoff[4:5] == "-" and kickoff[7:8] == "-":
        return kickoff[:10]
    return ""


def price_in_band(
    price: float | None,
    *,
    min_price: float = DEFAULT_MIN_PRICE,
    max_price: float = DEFAULT_MAX_PRICE,
) -> bool:
    """Inclusive price band check (default 0.40 <= price <= 0.60)."""
    if price is None:
        return False
    # Small epsilon avoids 0.6000000000000001 float artifacts rejecting 0.60.
    eps = 1e-9
    return (min_price - eps) <= float(price) <= (max_price + eps)


def ev_group_tuple(row: dict[str, Any]) -> tuple[str, str, str, str]:
    """(kickoff_date, matchup, player, stat) normalized for grouping and locking.

    For game lines (no player), `player` is empty string so all strikes/venues
    for that game's stat share one group.
    """
    date_part = kickoff_date_of(row)
    matchup_part = normalize_token(row.get("matchup"))
    player_part = normalize_token(row.get("player"))
    stat_part = normalize_token(row.get("stat"))
    return (date_part, matchup_part, player_part, stat_part)


def filter_reason(row: dict[str, Any], cfg: SelectionConfig | None = None) -> str | None:
    """Return None if `row` passes all selection gates, else a short reason."""
    c = cfg or SelectionConfig()
    allowed = {v.strip().lower() for v in c.venues} & ALLOWED_VENUES
    venue = str(row.get("venue") or "").strip().lower()
    if venue not in allowed:
        return f"venue {venue!r} excluded"

    conf = _as_float(row.get("confidence"))
    if conf is None or conf < c.min_confidence:
        return f"confidence {conf} < {c.min_confidence}"

    edge = fee_adjusted_edge(row)
    if edge is None:
        return "missing edge"
    edge_pct = edge * 100.0
    if edge_pct < c.min_edge_pct - 1e-9:
        return f"edge {edge_pct:.2f}% < {c.min_edge_pct:g}%"
    if edge_pct > c.max_edge_pct + 1e-9:
        return f"edge {edge_pct:.2f}% > {c.max_edge_pct:g}%"

    fair = _as_float(row.get("fair_prob"))
    if fair is None or fair <= 0.0 or fair >= 1.0:
        return "missing fair_prob"
    if fair > c.max_fair_prob + 1e-9:
        return f"fair_prob {fair:.3f} > {c.max_fair_prob:.2f}"

    price = _as_float(row.get("market_price"))
    if not price_in_band(price, min_price=c.min_price, max_price=c.max_price):
        return f"price {price} outside [{c.min_price:.2f}, {c.max_price:.2f}]"

    market_id = str(row.get("ticker") or row.get("market_id") or "").strip()
    if not market_id:
        return "missing market_id/ticker"

    return None


def select_ev_candidates(
    rows: list[PricedOpportunity] | list[dict[str, Any]],
    cfg: SelectionConfig | None = None,
) -> list[dict[str, Any]]:
    """Keep tradable rows passing all quality filters."""
    c = cfg or SelectionConfig()
    kept: list[dict[str, Any]] = []
    for raw in rows:
        row = _as_row(raw)
        if filter_reason(row, c) is None:
            kept.append(row)
    return kept


def group_ev_candidates(
    rows: list[PricedOpportunity] | list[dict[str, Any]],
    cfg: SelectionConfig | None = None,
) -> dict[tuple[str, str, str, str], list[dict[str, Any]]]:
    """Filter candidates and group by (kickoff_date, matchup, player, stat)."""
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in select_ev_candidates(rows, cfg):
        grouped[ev_group_tuple(row)].append(row)
    return dict(grouped)
