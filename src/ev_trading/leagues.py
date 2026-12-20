"""Per-league constants for the +EV pipeline (NFL, NBA)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ev_trading import nba_odds, nfl_odds


@dataclass(frozen=True, slots=True)
class LeagueSpec:
    key: str
    label: str
    team_names: Mapping[str, str]
    abbr_aliases: Mapping[str, str]
    rotowire_prop_to_canonical: Mapping[str, str]
    line_prop_types: frozenset[str]
    filters_dst: bool = False

    @property
    def canonical_prop_types(self) -> frozenset[str]:
        return frozenset(self.rotowire_prop_to_canonical.values())

    def canonical_abbr(self, raw: str) -> str:
        upper = (raw or "").strip().upper()
        return self.abbr_aliases.get(upper, upper)

    def game_key(self, away_abbr: str, home_abbr: str) -> tuple[str, str]:
        return self.canonical_abbr(away_abbr), self.canonical_abbr(home_abbr)

    def team_name(self, abbr: str) -> str:
        return self.team_names.get(self.canonical_abbr(abbr), abbr)


NFL = LeagueSpec(
    key="nfl",
    label="NFL",
    team_names=nfl_odds.TEAM_ABBR_TO_NAME,
    abbr_aliases=nfl_odds.ABBR_ALIASES,
    rotowire_prop_to_canonical=nfl_odds.ROTOWIRE_PROP_TO_CANONICAL,
    line_prop_types=nfl_odds.YARDAGE_PROP_TYPES,
    filters_dst=True,
)

NBA = LeagueSpec(
    key="nba",
    label="NBA",
    team_names=nba_odds.TEAM_ABBR_TO_NAME,
    abbr_aliases=nba_odds.ABBR_ALIASES,
    rotowire_prop_to_canonical=nba_odds.ROTOWIRE_PROP_TO_CANONICAL,
    line_prop_types=nba_odds.LINE_PROP_TYPES,
)

LEAGUES: dict[str, LeagueSpec] = {spec.key: spec for spec in (NFL, NBA)}


def get_league(key: str | LeagueSpec | None) -> LeagueSpec:
    if isinstance(key, LeagueSpec):
        return key
    name = (key or "nfl").strip().lower()
    try:
        return LEAGUES[name]
    except KeyError as exc:
        raise ValueError(f"unknown league {key!r}; expected one of {sorted(LEAGUES)}") from exc
