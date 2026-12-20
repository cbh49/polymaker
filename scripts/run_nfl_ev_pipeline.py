#!/usr/bin/env python3
"""Refresh NFL or NBA odds from every source, then print tradable Kalshi/Polymarket +EV.

  uv run python scripts/run_nfl_ev_pipeline.py
  uv run python scripts/run_nfl_ev_pipeline.py --league nba

NBA writes nba_* files next to the NFL ones, scores with config/fair_value_nba.json,
and never trades (--trade is ignored). Odds scoring and Discord cards always run. Kalshi and Polymarket buys are
paused until ``ev_trading.fair_value.order_placement.ENABLED`` is True.
With that flag on, execution is dry-run until --live or POLYMAKER_LIVE=1:

  uv run python scripts/run_nfl_ev_pipeline.py --trade kalshi
  uv run python scripts/run_nfl_ev_pipeline.py --trade polymarket
  uv run python scripts/run_nfl_ev_pipeline.py --trade both
  uv run python scripts/run_nfl_ev_pipeline.py --trade both --live

The AWS `ev` container still runs `--trade both --min-edge-pct 5`. It posts
alerts and does not send orders while ENABLED is False. Rows need fee-adjusted
edge >= 5 points and confidence >= 0.80.

Steps:
  1. RotoWire game odds  → supporting-lines/nfl_game_odds.json
  2. RotoWire player props → supporting-lines/nfl_player_props.json
  3. Kalshi week markets → venues/kalshi/nfl_week_markets.json
  4. Polymarket NFL odds → data-aggregation/output/polymarket_nfl_odds.json
  5. Join               → supporting-lines/nfl_aggregated_odds.json
  6. Fair-value report  → output/ev/nfl_fair_value.json
  7. Sportsbook/Kalshi/Polymarket +EV >= 5pp → Discord cards (DISCORD_EV_WEBHOOK_URL)
     and Convex `evOpportunities` (CONVEX_HTTP_URL). X gets one daily top-10 table
     from scripts/post_daily_ev_table.py instead of per-card posts.
  8. Optional: buy `tradable` rows on Kalshi and/or Polymarket ($10 each).
     Paused while order_placement.ENABLED is False.

1–4 run in parallel. Pass --sequential to run them one at a time.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ev_trading.fair_value import order_placement
from ev_trading.fair_value.ev_ledger import (
    DEFAULT_MIN_EDGE_PCT,
    venues_from_trade_arg,
)
from ev_trading.fair_value.ev_maker_execute import (
    DEFAULT_EV_USD,
    EvMakerConfig,
    reconcile_ev_resting_orders,
    render_ev_maker_results,
    run_ev_maker_trades,
)
from ev_trading.fair_value.ev_selection import (
    DEFAULT_MAX_EDGE_PCT,
    DEFAULT_MAX_FAIR_PROB,
    DEFAULT_MAX_PRICE,
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_MIN_PRICE,
)
from ev_trading.nfl_refresh import LEAGUE_PATHS, league_paths, run_league_refresh
from polymaker.trading.convex_trades import live_trading_enabled


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Refresh NFL/NBA sportsbook + Kalshi + Polymarket odds and find +EV"
    )
    parser.add_argument("--league", choices=sorted(LEAGUE_PATHS), default="nfl")
    parser.add_argument("--skip-books", action="store_true", help="keep existing RotoWire JSON")
    parser.add_argument("--skip-kalshi", action="store_true", help="keep existing Kalshi JSON")
    parser.add_argument("--skip-poly", action="store_true", help="keep existing Polymarket JSON")
    parser.add_argument("--report-only", action="store_true", help="skip all scrapes; score current aggregate")
    parser.add_argument("--no-report", action="store_true", help="refresh + aggregate only, skip EV tables")
    parser.add_argument("--sequential", action="store_true", help="scrape sources one at a time")
    parser.add_argument("--config", default=None, help="fair-value config (default: per league)")
    parser.add_argument("--out", default=None, help="JSON report path (default: per league)")
    parser.add_argument("--quiet", action="store_true", help="skip console tables")
    parser.add_argument(
        "--trade",
        choices=("kalshi", "polymarket", "both"),
        metavar="VENUE",
        help="after the report, rest post-only maker buys on kalshi, polymarket, or both "
        f"(${DEFAULT_EV_USD:g}, conf >= {DEFAULT_MIN_CONFIDENCE:.2f}, "
        f"edge {DEFAULT_MIN_EDGE_PCT:g}-{DEFAULT_MAX_EDGE_PCT:g} pts, "
        f"price {DEFAULT_MIN_PRICE:.2f}-{DEFAULT_MAX_PRICE:.2f})",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="send orders on --trade venue(s); also on when POLYMAKER_LIVE=1",
    )
    parser.add_argument(
        "--trade-usd",
        type=float,
        default=DEFAULT_EV_USD,
        help=f"stake per row (default ${DEFAULT_EV_USD:g})",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=DEFAULT_MIN_CONFIDENCE,
        help="minimum tradable confidence (default 0.80)",
    )
    parser.add_argument(
        "--min-edge-pct",
        type=float,
        default=DEFAULT_MIN_EDGE_PCT,
        help="minimum fee-adjusted edge in percentage points (default 5)",
    )
    parser.add_argument(
        "--filled-log",
        default=None,
        help="JSONL of filled trades used for dedupe (single-venue --trade only)",
    )
    parser.add_argument(
        "--no-alerts",
        action="store_true",
        help="skip Discord +EV cards (sportsbooks, Kalshi, Polymarket)",
    )
    parser.add_argument(
        "--alerts-dry-run",
        action="store_true",
        help="render +EV cards and print Discord payloads without posting",
    )
    args = parser.parse_args()

    paths = league_paths(args.league)
    args.config = args.config or str(paths.config)
    args.out = args.out or str(paths.report)
    if args.league != "nfl" and args.trade:
        print(f"{args.league.upper()}: --trade ignored (EV buys are NFL-only)")
        args.trade = None

    venues = venues_from_trade_arg(args.trade)
    live = bool(venues) and bool(args.live or live_trading_enabled())
    if args.live and not venues:
        parser.error("--live requires --trade kalshi|polymarket|both")
    if args.trade and args.no_report and not Path(args.out).is_file():
        parser.error("--trade --no-report needs an existing report at --out")
    if args.filled_log and len(venues) > 1:
        parser.error("--filled-log only applies to a single --trade venue, not both")

    result = run_league_refresh(
        args.league,
        sportsbooks=not args.report_only and not args.skip_books,
        kalshi=not args.report_only and not args.skip_kalshi,
        polymarket=not args.report_only and not args.skip_poly,
        aggregate=not args.report_only,
        report=not args.no_report,
        parallel=not args.sequential,
        config_path=args.config,
        report_out=args.out,
        quiet=args.quiet,
    )
    print(f"done in {result.elapsed_s:.1f}s  aggregated={result.aggregated}")

    if not args.no_alerts and result.report is not None:
        from ev_trading.fair_value.config import FairValueConfig
        from ev_trading.fair_value.ev_alerts import post_ev_alerts

        try:
            summary = post_ev_alerts(
                result.report,
                result.aggregated,
                dry_run=args.alerts_dry_run,
                min_edge_pct=DEFAULT_MIN_EDGE_PCT,
                config=FairValueConfig.load(args.config),
                league=args.league,
            )
            print(
                f"EV alerts: posted={summary.get('posted', 0)} "
                f"skipped={summary.get('skipped', 0)} "
                f"reason={summary.get('reason')}"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"EV alerts failed (continuing): {type(exc).__name__}: {exc}", flush=True)

    # +EV buys are paused. Set order_placement.ENABLED = True to buy again.
    if not venues or not order_placement.ENABLED:
        if venues and not order_placement.ENABLED:
            print(
                "EV order placement paused: not buying on "
                f"{'+'.join(venues)} (analysis + Discord still run)"
            )
        return 0

    source = result.report if result.report is not None else Path(args.out)
    mode = "LIVE" if live else "dry-run"
    venue_label = "+".join(venues)
    print(
        f"{venue_label} {mode} (maker): tradable ∩ venue={venue_label} ∩ "
        f"confidence>={args.min_confidence:.2f} ∩ "
        f"edge={args.min_edge_pct:g}-{DEFAULT_MAX_EDGE_PCT:g}pts ∩ "
        f"fair<={DEFAULT_MAX_FAIR_PROB:.2f} ∩ "
        f"price={DEFAULT_MIN_PRICE:.2f}-{DEFAULT_MAX_PRICE:.2f} @ ${args.trade_usd:.2f}/group"
    )

    maker_cfg = EvMakerConfig(
        usd=args.trade_usd,
        venues=venues,
        min_confidence=args.min_confidence,
        min_edge_pct=args.min_edge_pct,
        dry_run=not live,
        filled_log=Path(args.filled_log) if args.filled_log else EvMakerConfig().filled_log,
    )

    if live:
        import asyncio

        reconciled = asyncio.run(reconcile_ev_resting_orders(maker_cfg))
        if reconciled:
            print(f"reconciled {len(reconciled)} EV resting order(s)")

    maker_results = run_ev_maker_trades(source, maker_cfg)
    render_ev_maker_results(maker_results)
    failed = sum(1 for row in maker_results if row.action == "failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
