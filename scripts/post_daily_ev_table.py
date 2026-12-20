#!/usr/bin/env python3
"""Post one league's top-10 +EV table to X from today's Convex `evOpportunities` log.

  uv run python scripts/post_daily_ev_table.py --league nba
  uv run python scripts/post_daily_ev_table.py --league nfl --dry-run

Scheduled by infra/systemd/polymaker-ev-table-{nba,nfl}.timer (NBA daily 10:00 PT,
NFL Thu/Sat/Sun 08:00 PT). Skips when no plays were logged today or the league
was already posted today (output/ev/.daily_table_posted.json; --force overrides).
"""

from __future__ import annotations

import argparse
import sys

from ev_trading.fair_value.daily_ev_table import post_daily_ev_table
from ev_trading.leagues import LEAGUES


def main() -> int:
    parser = argparse.ArgumentParser(description="Post the daily top-10 +EV table to X")
    parser.add_argument("--league", choices=sorted(LEAGUES), required=True)
    parser.add_argument("--dry-run", action="store_true", help="render the PNG and print the post only")
    parser.add_argument("--force", action="store_true", help="post even if already posted today")
    parser.add_argument("--no-headshots", action="store_true", help="skip ESPN headshot downloads")
    args = parser.parse_args()

    summary = post_daily_ev_table(
        args.league,
        dry_run=args.dry_run,
        force=args.force,
        fetch_headshots=not args.no_headshots,
    )
    print(f"summary: {summary}")
    return 1 if summary.get("reason") in {"convex_error", "x_error"} else 0


if __name__ == "__main__":
    sys.exit(main())
