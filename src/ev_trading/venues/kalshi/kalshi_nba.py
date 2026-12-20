"""Pull today's NBA game lines and player props from the Kalshi public API.

Writes `nba_day_markets.json` next to this file. Series, subtitles
("Brooklyn wins by over 3.5 points", "Danny Wolf: 10+") and `floor_strike`
lines match the NFL feed, so the NFL grouping and record builders are reused.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ev_trading.nba_odds import (
    KALSHI_GAME_LINE_SERIES,
    KALSHI_MONEYLINE_SERIES,
    KALSHI_PLAYER_PROP_SERIES,
)
from ev_trading.venues.kalshi.api import KalshiClient
from ev_trading.venues.kalshi.kalshi_nfl import _summarize_game, fetch_series_games

SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_PATH = SCRIPT_DIR / "nba_day_markets.json"


def fetch_nba_markets(client: KalshiClient) -> list[dict[str, Any]]:
    return fetch_series_games(
        client,
        game_line_series=KALSHI_GAME_LINE_SERIES,
        player_prop_series=KALSHI_PLAYER_PROP_SERIES,
        moneyline_series=KALSHI_MONEYLINE_SERIES,
    )


def main() -> int:
    client = KalshiClient.from_env()
    try:
        games = fetch_nba_markets(client)
    finally:
        client.close()

    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "league": "nba",
        "games": games,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, indent=2) + "\n")

    print(f"\nWrote {len(games)} NBA game(s) to {OUTPUT_PATH}")
    if not games:
        print("No open NBA games found.")
        return 0
    print()
    for game in games:
        print(_summarize_game(game))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
