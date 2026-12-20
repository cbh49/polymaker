#!/usr/bin/env python3
"""Build public/{nba,nfl}-player-espn-ids.json (player name key → ESPN id) for table headshots.

  uv run python scripts/build_player_headshot_ids.py

Reads the sibling NBA/ and NFL/ repos (../NBA/data/players.json and
../NFL/static-json/players/*.json). Rerun when rosters change.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ev_trading.fair_value.daily_ev_table import player_key

ROOT = Path(__file__).resolve().parents[1]
BRETON = ROOT.parent
PUBLIC = ROOT / "public"


def _nba() -> dict[str, str]:
    raw = json.loads((BRETON / "NBA" / "data" / "players.json").read_text(encoding="utf-8"))
    return {
        player_key(p["name"]): str(p["id"])
        for p in raw.get("players", [])
        if p.get("name") and p.get("id")
    }


def _nfl() -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted((BRETON / "NFL" / "static-json" / "players").glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        for p in raw.get("players", []) if isinstance(raw, dict) else []:
            if p.get("name") and p.get("espn_id"):
                out[player_key(p["name"])] = str(p["espn_id"])
    return out


def main() -> int:
    for league, build in (("nba", _nba), ("nfl", _nfl)):
        ids = build()
        dest = PUBLIC / f"{league}-player-espn-ids.json"
        dest.write_text(json.dumps(dict(sorted(ids.items())), indent=0) + "\n", encoding="utf-8")
        print(f"{league}: {len(ids)} players → {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
