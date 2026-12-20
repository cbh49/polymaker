"""NBA odds join constants: team names, abbreviation aliases, prop-type maps.

RotoWire, Kalshi, and Polymarket all use three-letter NBA codes (GSW, NOP, NYK,
SAS, PHX, UTA, BKN). Feeds that shorten them (GS, NO, NY, SA, PHO, UTAH, WSH)
are aliased back so one game has one key across sources.
"""

from __future__ import annotations

TEAM_ABBR_TO_NAME: dict[str, str] = {
    "ATL": "Atlanta Hawks",
    "BOS": "Boston Celtics",
    "BKN": "Brooklyn Nets",
    "CHA": "Charlotte Hornets",
    "CHI": "Chicago Bulls",
    "CLE": "Cleveland Cavaliers",
    "DAL": "Dallas Mavericks",
    "DEN": "Denver Nuggets",
    "DET": "Detroit Pistons",
    "GSW": "Golden State Warriors",
    "HOU": "Houston Rockets",
    "IND": "Indiana Pacers",
    "LAC": "Los Angeles Clippers",
    "LAL": "Los Angeles Lakers",
    "MEM": "Memphis Grizzlies",
    "MIA": "Miami Heat",
    "MIL": "Milwaukee Bucks",
    "MIN": "Minnesota Timberwolves",
    "NOP": "New Orleans Pelicans",
    "NYK": "New York Knicks",
    "OKC": "Oklahoma City Thunder",
    "ORL": "Orlando Magic",
    "PHI": "Philadelphia 76ers",
    "PHX": "Phoenix Suns",
    "POR": "Portland Trail Blazers",
    "SAC": "Sacramento Kings",
    "SAS": "San Antonio Spurs",
    "TOR": "Toronto Raptors",
    "UTA": "Utah Jazz",
    "WAS": "Washington Wizards",
}

ABBR_ALIASES: dict[str, str] = {
    **{abbr: abbr for abbr in TEAM_ABBR_TO_NAME},
    "BK": "BKN",
    "BRK": "BKN",
    "CHO": "CHA",
    "GS": "GSW",
    "NO": "NOP",
    "NOR": "NOP",
    "NY": "NYK",
    "PHO": "PHX",
    "SA": "SAS",
    "UTAH": "UTA",
    "WSH": "WAS",
}

ROTOWIRE_PROP_TO_CANONICAL: dict[str, str] = {
    "pts": "points",
    "reb": "rebounds",
    "ast": "assists",
    "threes": "threes",
    "ptsrebast": "pts_reb_ast",
    "ptsreb": "pts_reb",
    "ptsast": "pts_ast",
    "rebast": "reb_ast",
    "stl": "steals",
    "blk": "blocks",
    "stlblk": "stl_blk",
    "turnovers": "turnovers",
}

CANONICAL_PROP_TYPES: frozenset[str] = frozenset(ROTOWIRE_PROP_TO_CANONICAL.values())

# Every NBA prop is an over/under ladder, so venue alternates are matched to
# the sportsbook consensus line rather than to the contract nearest 50¢.
LINE_PROP_TYPES: frozenset[str] = CANONICAL_PROP_TYPES

KALSHI_GAME_LINE_SERIES: dict[str, str] = {
    "KXNBAGAME": "moneyline",
    "KXNBASPREAD": "spread",
    "KXNBATOTAL": "total",
}
KALSHI_PLAYER_PROP_SERIES: dict[str, str] = {
    "KXNBAPTS": "points",
    "KXNBAREB": "rebounds",
    "KXNBAAST": "assists",
    "KXNBA3PT": "threes",
    "KXNBAPRA": "pts_reb_ast",
    "KXNBAPR": "pts_reb",
    "KXNBAPA": "pts_ast",
    "KXNBARA": "reb_ast",
    "KXNBASTL": "steals",
    "KXNBABLK": "blocks",
}
KALSHI_MONEYLINE_SERIES = "KXNBAGAME"


def canonical_abbr(raw: str) -> str:
    upper = (raw or "").strip().upper()
    return ABBR_ALIASES.get(upper, upper)


def team_name(abbr: str) -> str:
    return TEAM_ABBR_TO_NAME.get(canonical_abbr(abbr), abbr)
