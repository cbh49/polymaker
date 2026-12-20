#!/usr/bin/env python3
"""
Pull Polymarket moneyline / spread / total prices and attach them to splits games.

Share price `implied_prob_pct` is Gamma's outcomePrices mid (always sums to 100).
Tradable CLOB quotes are stored as `bid` / `ask` on game sides and
`over_bid` / `over_ask` / `under_bid` / `under_ask` on player props (Gamma
`bestBid`/`bestAsk` on token 0; the other outcome is the complement). American
odds are converted from the mid. History is the CLOB 24h price series
(collapsed to line-change timestamps), same role as eva_history.

If a market is missing or liquidity is 0/null, the polymarket object is omitted.

Usage:
  python scrape_polymarket_odds.py
  python scrape_polymarket_odds.py --league WNBA --out output/polymarket_wnba_odds.json
  python scrape_polymarket_odds.py --league NFL --out output/polymarket_nfl_odds.json
  python scrape_polymarket_odds.py --league NHL --out output/polymarket_nhl_odds.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
_SRC = SCRIPT_DIR.parent / "src"
_TEAMS_PATH = SCRIPT_DIR.parent / "src" / "polymaker" / "trading" / "teams.py"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from polymaker.catalog.sports import (  # noqa: E402,F401,I001
    EVENT_SLUG_RE as _EVENT_SLUG_RE,
    PLAYER_PROPS_EVENT_RE as _PLAYER_PROPS_EVENT_RE,
    SPREAD_SLUG_RE as _SPREAD_SLUG_RE,
    TOTAL_SLUG_RE as _TOTAL_SLUG_RE,
    classify_event_markets as _classify_markets,
    classify_player_prop_markets,
    implied_home_spread,
    parse_pt_number,
    pick_spread_market,
    pick_total_market,
    player_props_slug_for_event,
)


def _load_resolve_team():
    spec = importlib.util.spec_from_file_location("polymaker_trading_teams", _TEAMS_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load team map from {_TEAMS_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.resolve_team


resolve_team = _load_resolve_team()

GAMMA_HOST = "https://gamma-api.polymarket.com"
CLOB_HOST = "https://clob.polymarket.com"
PAGE_TZ = ZoneInfo("America/New_York")
HISTORY_INTERVAL = "1d"
HISTORY_FIDELITY_MIN = 5
DEFAULT_OUT = {
    "MLB": SCRIPT_DIR / "output" / "polymarket_mlb_odds.json",
    "WNBA": SCRIPT_DIR / "output" / "polymarket_wnba_odds.json",
    "UFC": SCRIPT_DIR / "output" / "polymarket_ufc_odds.json",
    "NCAAF": SCRIPT_DIR / "output" / "polymarket_ncaaf_odds.json",
    "NCAAB": SCRIPT_DIR / "output" / "polymarket_ncaab_odds.json",
    "NBA": SCRIPT_DIR / "output" / "polymarket_nba_odds.json",
    "NFL": SCRIPT_DIR / "output" / "polymarket_nfl_odds.json",
    "NHL": SCRIPT_DIR / "output" / "polymarket_nhl_odds.json",
}

# Polymarket ticker/series is CFB; NCAAF is the league name we expose.
# Men's college basketball event slugs use `cbb-`; the live series is `ncaa-cbb`.
_POLY_EVENT_PREFIX = {
    "MLB": "mlb",
    "WNBA": "wnba",
    "UFC": "ufc",
    "NCAAF": "cfb",
    "CFB": "cfb",
    "NCAAB": "cbb",
    "CBB": "cbb",
    "NBA": "nba",
    "NFL": "nfl",
    "NHL": "nhl",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

_CFB_GENERIC_NICKS = frozenset({"state", "univ", "university", "college", "tech", "a&m", "am"})


def normalize_league(league: str) -> str:
    key = (league or "MLB").strip().upper()
    if key == "CFB":
        return "NCAAF"
    if key == "CBB":
        return "NCAAB"
    return key


def poly_event_prefix(league: str) -> str:
    key = normalize_league(league)
    return _POLY_EVENT_PREFIX.get(key, key.lower())


def poly_series_slugs(league: str, day: date | None = None) -> tuple[str, ...]:
    """Gamma `series_slug` values. CFB/NFL are year-tagged (`cfb-2026`, `nfl-2026`).

    NBA event slugs use the `nba-` prefix. The bare `nba` series is empty;
    the live board is `nba-YYYY`, tried after the untagged slug.
    NHL is the same: bare `nhl` is empty and the live board is `nhl-YYYY`.
    Men's college basketball event slugs start with `cbb-`. The live board
    is the `ncaa-cbb` series; the older `cbb` series has no open games.
    """
    prefix = poly_event_prefix(league)
    year = (day or datetime.now(PAGE_TZ).date()).year
    if prefix == "cbb":
        return ("ncaa-cbb", "cbb")
    if prefix in {"nba", "nhl"}:
        return (prefix, f"{prefix}-{year}", f"{prefix}-{year - 1}", f"{prefix}-{year + 1}")
    if prefix not in {"cfb", "nfl"}:
        return (prefix,)
    return (f"{prefix}-{year}", f"{prefix}-{year - 1}", f"{prefix}-{year + 1}", prefix)


def _event_date_max_delta(league: str) -> int:
    # CFB/NFL/UFC slates cluster on weekends; ±1 day would drop Saturday from a Thursday run.
    key = normalize_league(league)
    if key in {"NBA", "NHL", "NCAAB"}:
        return 7
    if key in {"NCAAF", "NFL"}:
        return 4
    if key == "UFC":
        return 14
    return 1


def _json_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def share_to_american(share: float) -> int | None:
    """Convert a 0–1 share price (implied probability) to American odds."""
    if share <= 0 or share >= 1:
        return None
    if share >= 0.5:
        return int(round(-100.0 * share / (1.0 - share)))
    return int(round(100.0 * (1.0 - share) / share))


def _parse_share(value: Any) -> float | None:
    try:
        share = float(value)
    except (TypeError, ValueError):
        return None
    if share <= 0 or share >= 1:
        return None
    return share


def _token_book(raw: dict[str, Any], idx: int | None) -> tuple[float | None, float | None]:
    """CLOB bid/ask for outcomes[idx]. Gamma bestBid/bestAsk are token 0 only."""
    if idx is None or idx < 0:
        return None, None
    bid0 = _parse_share(raw.get("bestBid"))
    ask0 = _parse_share(raw.get("bestAsk"))
    if idx == 0:
        return bid0, ask0
    if idx == 1:
        bid1 = None if ask0 is None else _parse_share(round(1.0 - ask0, 4))
        ask1 = None if bid0 is None else _parse_share(round(1.0 - bid0, 4))
        return bid1, ask1
    return None, None


def _ou_indices(raw: dict[str, Any]) -> tuple[int | None, int | None]:
    outcomes = [str(x).strip().lower() for x in _json_list(raw.get("outcomes"))]
    n = max(len(outcomes), len(_json_list(raw.get("outcomePrices"))))
    yes_idx = None
    no_idx = None
    for i, label in enumerate(outcomes):
        if label in {"over", "yes"}:
            yes_idx = i
        elif label in {"under", "no"}:
            no_idx = i
    if yes_idx is None and n:
        yes_idx = 0
    if no_idx is None and n > 1:
        no_idx = 1
    return yes_idx, no_idx


def _liquidity(raw: dict[str, Any]) -> float | None:
    for key in ("liquidityNum", "liquidity"):
        val = raw.get(key)
        if val is None or val == "":
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        if num > 0:
            return round(num, 2)
    return None


def _volume_24hr(raw: dict[str, Any]) -> float:
    for key in ("volume24hrClob", "volume24hr"):
        val = raw.get(key)
        if val is None or val == "":
            continue
        try:
            return round(float(val), 2)
        except (TypeError, ValueError):
            continue
    return 0.0


def implied_prob_pct(share: float) -> float:
    return round(share * 100.0, 4)


def candidate_event_dates(
    game: dict[str, Any],
    slate_day: date | None = None,
) -> list[date]:
    dates: list[date] = []
    if slate_day is not None:
        dates.append(slate_day)
    raw_date = game.get("date") or game.get("eva_date") or game.get("covers_date")
    if isinstance(raw_date, str) and raw_date:
        try:
            dates.append(date.fromisoformat(raw_date[:10]))
        except ValueError:
            pass
    ts = game.get("game_time_utc")
    if isinstance(ts, str) and ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)
            et = dt.astimezone(PAGE_TZ).date()
            dates.extend(
                [
                    et,
                    dt.astimezone(ZoneInfo("America/Los_Angeles")).date(),
                    dt.date(),
                    et - timedelta(days=1),
                    et + timedelta(days=1),
                ]
            )
        except ValueError:
            pass
    seen: set[date] = set()
    out: list[date] = []
    for d in dates:
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _outcome_index(outcomes: list[Any], team_names: list[str], poly_code: str) -> int | None:
    keys = [n.strip().lower() for n in team_names if n]
    nick = keys[0].rsplit(" ", 1)[-1] if keys else ""
    for i, raw in enumerate(outcomes):
        label = str(raw or "").strip().lower()
        if not label:
            continue
        if label in keys or (nick and (label == nick or nick in label.split())):
            return i
        if any(k in label or label in k for k in keys):
            return i
        if poly_code and label == poly_code:
            return i
    return None


class _NameRef:
    """Minimal stand-in for TeamRef so UFC can reuse build_poly_sides."""

    def __init__(self, name: str, code: str = "") -> None:
        self.full_name = name
        self.poly_code = code or name


def _moneyline_outcomes(event: dict[str, Any]) -> list[str]:
    event_slug = str(event.get("slug") or "")
    for raw in event.get("markets") or []:
        if not isinstance(raw, dict) or raw.get("closed"):
            continue
        if str(raw.get("slug") or "") == event_slug:
            return [str(x) for x in _json_list(raw.get("outcomes")) if str(x).strip()]
    title = str(event.get("title") or "")
    m = re.search(r":\s*(.+?)\s+vs\.?\s+(.+?)\s*\(", title, re.IGNORECASE)
    if m:
        return [m.group(1).strip(), m.group(2).strip()]
    vs = re.search(r"^(.+?)\s+vs\.?\s+(.+)$", title, re.IGNORECASE)
    if vs:
        return [vs.group(1).strip(), vs.group(2).strip()]
    return []


def _ufc_moneyline_outcomes(event: dict[str, Any]) -> list[str]:
    return _moneyline_outcomes(event)


def _norm_cfb_label(text: str) -> str:
    return " ".join((text or "").strip().lower().replace(".", " ").split())


def _cfb_side_match(query: str, labels: list[str], slug_code: str = "") -> bool:
    q = _norm_cfb_label(query)
    if not q:
        return False
    code = _norm_cfb_label(slug_code).replace(" ", "")
    compact = q.replace(" ", "")
    if code and compact == code:
        return True
    for label in labels:
        lab = _norm_cfb_label(label)
        if not lab:
            continue
        if q == lab or compact == lab.replace(" ", ""):
            return True
        if q in lab or lab in q:
            return True
        q_last, lab_last = q.split()[-1], lab.split()[-1]
        if (
            q_last == lab_last
            and q_last not in _CFB_GENERIC_NICKS
            and len(q_last) > 3
        ):
            return True
        if code and (lab.replace(" ", "").startswith(code) or code.startswith(lab.replace(" ", ""))):
            if len(code) >= 3 and len(lab.replace(" ", "")) >= 3:
                return True
    return False


def _match_named_event(
    events: list[dict[str, Any]],
    away: str,
    home: str,
    dates: list[date],
    *,
    fighter_mode: bool = False,
) -> dict[str, Any] | None:
    from ufc_fighter_map import names_match as ufc_names_match

    date_set = {d.isoformat() for d in dates}
    fallback: dict[str, Any] | None = None
    for event in events:
        names = _moneyline_outcomes(event)
        if len(names) < 2:
            continue
        slug_m = _EVENT_SLUG_RE.match(str(event.get("slug") or ""))
        away_code = slug_m.group("away") if slug_m else ""
        home_code = slug_m.group("home") if slug_m else ""
        if fighter_mode:
            a_hit = any(ufc_names_match(away, n) for n in names)
            h_hit = any(ufc_names_match(home, n) for n in names)
        else:
            a_hit = _cfb_side_match(away, names, away_code)
            h_hit = _cfb_side_match(home, names, home_code)
        if not (a_hit and h_hit):
            continue
        event_day = str(event.get("eventDate") or "")[:10]
        if event_day and event_day in date_set:
            return event
        if fallback is None:
            fallback = event
    return fallback


def _match_ufc_event(
    events: list[dict[str, Any]],
    away: str,
    home: str,
    dates: list[date],
) -> dict[str, Any] | None:
    return _match_named_event(events, away, home, dates, fighter_mode=True)


def _match_cfb_event(
    events: list[dict[str, Any]],
    away: str,
    home: str,
    dates: list[date],
) -> dict[str, Any] | None:
    return _match_named_event(events, away, home, dates, fighter_mode=False)


def _cbb_side_match(query: str, labels: list[str], slug_code: str = "") -> bool:
    """School-name match. Slug tokens are equal only, so `fl` is not `nfl`."""
    from cbb_team_map import names_match, poly_code

    code = (slug_code or "").strip().lower()
    query_code = (poly_code(query) or "").lower()
    if code and query_code and code == query_code:
        return True
    return any(names_match(query, label) for label in labels)


def _match_cbb_event(
    events: list[dict[str, Any]],
    away: str,
    home: str,
    dates: list[date],
) -> dict[str, Any] | None:
    date_set = {d.isoformat() for d in dates}
    fallback: dict[str, Any] | None = None
    for event in events:
        names = _moneyline_outcomes(event)
        if len(names) < 2:
            continue
        slug_m = _EVENT_SLUG_RE.match(str(event.get("slug") or ""))
        away_code = slug_m.group("away") if slug_m else ""
        home_code = slug_m.group("home") if slug_m else ""
        if not (
            _cbb_side_match(away, names, away_code) and _cbb_side_match(home, names, home_code)
        ):
            continue
        event_day = str(event.get("eventDate") or "")[:10]
        if event_day and event_day in date_set:
            return event
        if fallback is None:
            fallback = event
    return fallback


def _total_index(outcomes: list[Any], side: str) -> int | None:
    want = "over" if side == "over" else "under"
    for i, raw in enumerate(outcomes):
        if str(raw or "").strip().lower() == want:
            return i
    return 0 if side == "over" and outcomes else (1 if side == "under" and len(outcomes) > 1 else None)


def _snapshot(
    share: float,
    liquidity: float,
    volume_24hr: float,
    ts: str,
    market_id: str,
) -> dict[str, Any] | None:
    line = share_to_american(share)
    if line is None:
        return None
    return {
        "line": line,
        "implied_prob_pct": implied_prob_pct(share),
        "liquidity": liquidity,
        "volume_24hr": volume_24hr,
        "last_updated": ts,
        "market_id": market_id,
    }


def _history_point(snap: dict[str, Any]) -> dict[str, Any]:
    return {
        "ts": snap["last_updated"],
        "line": snap["line"],
        "implied_prob_pct": snap["implied_prob_pct"],
    }


def history_from_clob_points(points: list[Any] | None) -> list[dict[str, Any]]:
    """Convert CLOB {t, p} buckets into EVA-style line-change rows."""
    out: list[dict[str, Any]] = []
    last_line: int | None = None
    last_prob: float | None = None
    if not isinstance(points, list):
        return out
    for pt in points:
        if not isinstance(pt, dict):
            continue
        share = _parse_share(pt.get("p"))
        ts_raw = pt.get("t")
        if share is None or ts_raw is None:
            continue
        line = share_to_american(share)
        if line is None:
            continue
        try:
            unix = int(float(ts_raw))
        except (TypeError, ValueError):
            continue
        ts = datetime.fromtimestamp(unix, tz=UTC).astimezone(PAGE_TZ).isoformat(timespec="seconds")
        prob = implied_prob_pct(share)
        if out and last_line == line and last_prob == prob:
            continue
        out.append({"ts": ts, "line": line, "implied_prob_pct": prob})
        last_line = line
        last_prob = prob
    return out


def fetch_price_history(
    session: requests.Session,
    token_id: str,
    cache: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    if not token_id:
        return []
    if token_id in cache:
        return cache[token_id]
    try:
        resp = session.get(
            f"{CLOB_HOST}/prices-history",
            params={
                "market": token_id,
                "interval": HISTORY_INTERVAL,
                "fidelity": HISTORY_FIDELITY_MIN,
            },
            headers=HEADERS,
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        raw = payload.get("history") if isinstance(payload, dict) else payload
        hist = history_from_clob_points(raw if isinstance(raw, list) else None)
    except (requests.RequestException, ValueError, TypeError):
        hist = []
    cache[token_id] = hist
    return hist


def _market_id(raw: dict[str, Any]) -> str:
    if raw.get("id") is not None:
        return str(raw["id"])
    if raw.get("conditionId"):
        return str(raw["conditionId"])
    return str(raw.get("slug") or "")


def _price_snap(
    raw: dict[str, Any],
    idx: int | None,
    ts: str,
) -> dict[str, Any] | None:
    """American-odds snapshot without CLOB history."""
    liq = _liquidity(raw)
    if liq is None:
        return None
    prices = _json_list(raw.get("outcomePrices"))
    if idx is None or idx < 0 or idx >= len(prices):
        return None
    share = _parse_share(prices[idx])
    if share is None:
        return None
    market_id = _market_id(raw)
    if not market_id:
        return None
    snap = _snapshot(share, liq, _volume_24hr(raw), ts, market_id)
    if snap is None:
        return None
    bid, ask = _token_book(raw, idx)
    if bid is not None:
        snap["bid"] = bid
    if ask is not None:
        snap["ask"] = ask
    return snap


def _poly_for_outcome(
    raw: dict[str, Any],
    idx: int | None,
    ts: str,
    *,
    session: requests.Session | None = None,
    history_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    snap = _price_snap(raw, idx, ts)
    if snap is None:
        return None
    tokens = _json_list(raw.get("clobTokenIds"))
    token_id = str(tokens[idx]) if idx is not None and idx < len(tokens) else ""
    hist: list[dict[str, Any]] = []
    if session is not None:
        hist = fetch_price_history(session, token_id, history_cache if history_cache is not None else {})
    if not hist:
        hist = [_history_point(snap)]
    snap["history"] = hist
    return snap


def _spread_alt_row(
    row: dict[str, Any],
    *,
    away_names: list[str],
    home_names: list[str],
    away_ref: Any,
    home_ref: Any,
    ts: str,
) -> dict[str, Any] | None:
    raw = row.get("raw")
    if not isinstance(raw, dict):
        return None
    outcomes = _json_list(raw.get("outcomes"))
    away_snap = _price_snap(raw, _outcome_index(outcomes, away_names, away_ref.poly_code), ts)
    home_snap = _price_snap(raw, _outcome_index(outcomes, home_names, home_ref.poly_code), ts)
    if not away_snap and not home_snap:
        return None
    points = float(row["points"])
    alt: dict[str, Any] = {
        "home_line": implied_home_spread(str(row["favored"]), points),
        "points": points,
        "favored": row["favored"],
        "market_id": _market_id(raw),
        "liquidity": float(row.get("liquidity") or 0.0),
    }
    if away_snap:
        alt["away"] = away_snap
    if home_snap:
        alt["home"] = home_snap
    return alt


def _total_alt_row(row: dict[str, Any], ts: str) -> dict[str, Any] | None:
    raw = row.get("raw")
    if not isinstance(raw, dict):
        return None
    outcomes = _json_list(raw.get("outcomes"))
    over_snap = _price_snap(raw, _total_index(outcomes, "over"), ts)
    under_snap = _price_snap(raw, _total_index(outcomes, "under"), ts)
    if not over_snap and not under_snap:
        return None
    alt: dict[str, Any] = {
        "points": float(row["points"]),
        "market_id": _market_id(raw),
        "liquidity": float(row.get("liquidity") or 0.0),
    }
    if over_snap:
        alt["over"] = over_snap
    if under_snap:
        alt["under"] = under_snap
    return alt


def build_poly_sides(
    event: dict[str, Any],
    dest_game: dict[str, Any],
    *,
    away_ref: Any,
    home_ref: Any,
    ts: str,
    session: requests.Session | None = None,
    history_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    classified = _classify_markets(event)
    away_names = [away_ref.full_name, dest_game.get("away") or "", dest_game.get("away_abbr") or ""]
    home_names = [home_ref.full_name, dest_game.get("home") or "", dest_game.get("home_abbr") or ""]

    hist_kw = {"session": session, "history_cache": history_cache}

    moneyline: dict[str, Any] = {}
    ml = classified["moneyline"]
    if isinstance(ml, dict):
        outcomes = _json_list(ml.get("outcomes"))
        away_idx = _outcome_index(outcomes, away_names, away_ref.poly_code)
        home_idx = _outcome_index(outcomes, home_names, home_ref.poly_code)
        away_snap = _poly_for_outcome(ml, away_idx, ts, **hist_kw)
        home_snap = _poly_for_outcome(ml, home_idx, ts, **hist_kw)
        if away_snap:
            moneyline["away"] = away_snap
        if home_snap:
            moneyline["home"] = home_snap

    spread: dict[str, Any] = {}
    picked_sp = pick_spread_market(classified["spreads"], dest_game.get("spread"))
    if picked_sp:
        raw = picked_sp["raw"]
        outcomes = _json_list(raw.get("outcomes"))
        away_idx = _outcome_index(outcomes, away_names, away_ref.poly_code)
        home_idx = _outcome_index(outcomes, home_names, home_ref.poly_code)
        away_snap = _poly_for_outcome(raw, away_idx, ts, **hist_kw)
        home_snap = _poly_for_outcome(raw, home_idx, ts, **hist_kw)
        if away_snap:
            spread["away"] = away_snap
        if home_snap:
            spread["home"] = home_snap
        if spread:
            points = float(picked_sp["points"])
            spread["points"] = points
            spread["home_line"] = implied_home_spread(str(picked_sp["favored"]), points)

    total: dict[str, Any] = {}
    picked_tot = pick_total_market(classified["totals"], dest_game.get("total"))
    if picked_tot:
        raw = picked_tot["raw"]
        outcomes = _json_list(raw.get("outcomes"))
        over_snap = _poly_for_outcome(raw, _total_index(outcomes, "over"), ts, **hist_kw)
        under_snap = _poly_for_outcome(raw, _total_index(outcomes, "under"), ts, **hist_kw)
        if over_snap:
            total["over"] = over_snap
        if under_snap:
            total["under"] = under_snap
        if total:
            total["points"] = float(picked_tot["points"])

    spread_alts: list[dict[str, Any]] = []
    for row in classified["spreads"]:
        alt = _spread_alt_row(
            row,
            away_names=away_names,
            home_names=home_names,
            away_ref=away_ref,
            home_ref=home_ref,
            ts=ts,
        )
        if alt is not None:
            spread_alts.append(alt)
    spread_alts.sort(key=lambda r: float(r["home_line"]))

    total_alts: list[dict[str, Any]] = []
    for row in classified["totals"]:
        alt = _total_alt_row(row, ts)
        if alt is not None:
            total_alts.append(alt)
    total_alts.sort(key=lambda r: float(r["points"]))

    return {
        "moneyline": moneyline,
        "spread": spread,
        "total": total,
        "spread_alts": spread_alts,
        "total_alts": total_alts,
    }


def _prop_side_prices(raw: dict[str, Any]) -> tuple[float | None, float | None]:
    """Return (over/yes, under/no) mid prices from Gamma outcomePrices."""
    prices = _json_list(raw.get("outcomePrices"))
    yes_idx, no_idx = _ou_indices(raw)
    yes = _parse_share(prices[yes_idx]) if yes_idx is not None and yes_idx < len(prices) else None
    no = _parse_share(prices[no_idx]) if no_idx is not None and no_idx < len(prices) else None
    return yes, no


def build_player_props(event: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Snapshot yardage/TD props from a `*-player-props` Gamma event (no CLOB history)."""
    if not event:
        return []
    out: list[dict[str, Any]] = []
    for row in classify_player_prop_markets(event):
        raw = row.get("raw")
        if not isinstance(raw, dict):
            continue
        over, under = _prop_side_prices(raw)
        yes_idx, no_idx = _ou_indices(raw)
        over_bid, over_ask = _token_book(raw, yes_idx)
        under_bid, under_ask = _token_book(raw, no_idx)
        if over is None and under is None and over_ask is None and under_ask is None:
            continue
        prop: dict[str, Any] = {
            "slug": raw.get("slug"),
            "type": row.get("type"),
            "player": row.get("player") or "",
            "line": row.get("line"),
            "yes_sub_title": raw.get("groupItemTitle") or raw.get("question") or "",
            "over": over,
            "under": under,
            "volume": _volume_24hr(raw),
            "liquidity": _liquidity(raw) or 0.0,
            "market_id": _market_id(raw),
        }
        if over_bid is not None:
            prop["over_bid"] = over_bid
        if over_ask is not None:
            prop["over_ask"] = over_ask
        if under_bid is not None:
            prop["under_bid"] = under_bid
        if under_ask is not None:
            prop["under_ask"] = under_ask
        out.append(prop)
    return out


def fetch_event(session: requests.Session, slug: str) -> dict[str, Any] | None:
    try:
        resp = session.get(
            f"{GAMMA_HOST}/events",
            params={"slug": slug, "limit": 1, "active": "true", "closed": "false"},
            headers=HEADERS,
            timeout=20,
        )
        resp.raise_for_status()
        batch = resp.json()
        if isinstance(batch, list) and batch and isinstance(batch[0], dict):
            return batch[0]
    except (requests.RequestException, ValueError, IndexError):
        return None
    return None


def iter_series_events(
    session: requests.Session,
    league: str,
    *,
    day: date | None = None,
    limit: int = 50,
    max_pages: int = 20,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for series_slug in poly_series_slugs(league, day):
        offset = 0
        got_any = False
        for _ in range(max_pages):
            try:
                resp = session.get(
                    f"{GAMMA_HOST}/events",
                    params={
                        "series_slug": series_slug,
                        "active": "true",
                        "closed": "false",
                        "limit": limit,
                        "offset": offset,
                    },
                    headers=HEADERS,
                    timeout=30,
                )
                if resp.status_code in (400, 422):
                    break
                resp.raise_for_status()
                batch = resp.json()
            except (requests.RequestException, ValueError):
                break
            if not isinstance(batch, list) or not batch:
                break
            got_any = True
            for event in batch:
                if not isinstance(event, dict):
                    continue
                key = str(event.get("id") or event.get("slug") or "")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                events.append(event)
            if len(batch) < limit:
                break
            offset += limit
        if got_any:
            break
    return events


def _match_event_for_game(
    session: requests.Session,
    league: str,
    away_code: str,
    home_code: str,
    dates: list[date],
    cache: dict[str, dict[str, Any] | None],
    series_index: dict[tuple[str, str, str], dict[str, Any]] | None,
) -> dict[str, Any] | None:
    prefix = poly_event_prefix(league)
    for d in dates:
        slug = f"{prefix}-{away_code}-{home_code}-{d.isoformat()}"
        if slug not in cache:
            cache[slug] = fetch_event(session, slug)
        event = cache[slug]
        if event:
            return event
        if series_index is not None:
            found = series_index.get((away_code, home_code, d.isoformat()))
            if found:
                return found
    return None


def _index_series_events(events: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    indexed: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        slug = str(event.get("slug") or "")
        m = _EVENT_SLUG_RE.match(slug)
        if not m:
            continue
        keys = {
            (m.group("away"), m.group("home"), m.group("ymd")),
            (m.group("away"), m.group("home"), str(event.get("eventDate") or "")[:10]),
        }
        for key in keys:
            if key[2]:
                indexed[key] = event
    return indexed


def _index_player_prop_events(events: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    indexed: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        slug = str(event.get("slug") or "")
        m = _PLAYER_PROPS_EVENT_RE.match(slug)
        if not m:
            continue
        keys = {
            (m.group("away"), m.group("home"), m.group("ymd")),
            (m.group("away"), m.group("home"), str(event.get("eventDate") or "")[:10]),
        }
        for key in keys:
            if key[2]:
                indexed[key] = event
    return indexed


def _lookup_player_props_event(
    session: requests.Session,
    moneyline_event: dict[str, Any] | None,
    *,
    away_code: str,
    home_code: str,
    dates: list[date],
    props_index: dict[tuple[str, str, str], dict[str, Any]] | None,
    cache: dict[str, dict[str, Any] | None],
) -> dict[str, Any] | None:
    if props_index:
        for d in dates:
            found = props_index.get((away_code, home_code, d.isoformat()))
            if found:
                return found
        event_day = str((moneyline_event or {}).get("eventDate") or "")[:10]
        if event_day:
            found = props_index.get((away_code, home_code, event_day))
            if found:
                return found
    slug = player_props_slug_for_event(str((moneyline_event or {}).get("slug") or ""))
    if not slug:
        return None
    if slug not in cache:
        cache[slug] = fetch_event(session, slug)
    return cache[slug]


def _attach_player_props(
    session: requests.Session,
    dest: dict[str, Any],
    moneyline_event: dict[str, Any] | None,
    *,
    league: str,
    away_code: str,
    home_code: str,
    event_day: str,
    props_index: dict[tuple[str, str, str], dict[str, Any]] | None,
    cache: dict[str, dict[str, Any] | None],
) -> None:
    if league == "NBA":
        dest["player_props"] = build_player_props(moneyline_event)
        return
    if league != "NFL":
        return
    dates: list[date] = []
    if event_day:
        try:
            dates.append(date.fromisoformat(event_day[:10]))
        except ValueError:
            pass
    props_event = _lookup_player_props_event(
        session,
        moneyline_event,
        away_code=away_code,
        home_code=home_code,
        dates=dates,
        props_index=props_index,
        cache=cache,
    )
    dest["player_props"] = build_player_props(props_event)
    if props_event and props_event.get("slug"):
        dest["polymarket_player_props_slug"] = props_event["slug"]


def scrape(
    league: str = "MLB",
    games: list[dict[str, Any]] | None = None,
    day: date | None = None,
) -> dict[str, Any]:
    league = normalize_league(league)
    prefix = poly_event_prefix(league)
    ts = datetime.now(PAGE_TZ).isoformat(timespec="seconds")
    dest_games = list(games or [])
    built: list[dict[str, Any]] = []

    with requests.Session() as session:
        session.trust_env = False
        cache: dict[str, dict[str, Any] | None] = {}
        history_cache: dict[str, list[dict[str, Any]]] = {}
        series_index: dict[tuple[str, str, str], dict[str, Any]] | None = None
        props_index: dict[tuple[str, str, str], dict[str, Any]] | None = None

        if not dest_games:
            events = iter_series_events(session, league, day=day)
            series_index = _index_series_events(events)
            props_index = _index_player_prop_events(events)
            # Standalone: one row per event in the date window.
            window = day or datetime.now(PAGE_TZ).date()
            max_delta = _event_date_max_delta(league)
            for event in events:
                slug = str(event.get("slug") or "")
                m = _EVENT_SLUG_RE.match(slug)
                if not m or m.group("league") != prefix:
                    continue
                event_day = str(event.get("eventDate") or m.group("ymd"))[:10]
                if event_day and abs(
                    (date.fromisoformat(event_day) - window).days
                ) > max_delta:
                    continue
                if league in {"UFC", "NCAAF", "NCAAB"}:
                    names = _moneyline_outcomes(event)
                    if len(names) < 2:
                        continue
                    joiner = " vs " if league == "UFC" else " @ "
                    dest = {
                        "matchup": f"{names[0]}{joiner}{names[1]}",
                        "away_abbr": names[0],
                        "home_abbr": names[1],
                        "away": names[0],
                        "home": names[1],
                        "date": event_day,
                    }
                    dest.update(
                        build_poly_sides(
                            event,
                            dest,
                            away_ref=_NameRef(names[0], m.group("away")),
                            home_ref=_NameRef(names[1], m.group("home")),
                            ts=ts,
                            session=session,
                            history_cache=history_cache,
                        )
                    )
                    dest["polymarket_event_slug"] = slug
                    _attach_player_props(
                        session,
                        dest,
                        event,
                        league=league,
                        away_code=m.group("away"),
                        home_code=m.group("home"),
                        event_day=event_day,
                        props_index=props_index,
                        cache=cache,
                    )
                    built.append(dest)
                    continue
                dest = {
                    "matchup": f"{m.group('away').upper()} @ {m.group('home').upper()}",
                    "away_abbr": m.group("away").upper(),
                    "home_abbr": m.group("home").upper(),
                    "away": None,
                    "home": None,
                    "date": event_day,
                }
                away_ref = resolve_team(league, dest["away_abbr"])
                home_ref = resolve_team(league, dest["home_abbr"])
                if away_ref is None or home_ref is None:
                    continue
                dest["away"] = away_ref.full_name
                dest["home"] = home_ref.full_name
                dest["matchup"] = f"{away_ref.betting_abbr} @ {home_ref.betting_abbr}"
                dest["away_abbr"] = away_ref.betting_abbr
                dest["home_abbr"] = home_ref.betting_abbr
                dest.update(
                    build_poly_sides(
                        event,
                        dest,
                        away_ref=away_ref,
                        home_ref=home_ref,
                        ts=ts,
                        session=session,
                        history_cache=history_cache,
                    )
                )
                dest["polymarket_event_slug"] = slug
                _attach_player_props(
                    session,
                    dest,
                    event,
                    league=league,
                    away_code=away_ref.poly_code,
                    home_code=home_ref.poly_code,
                    event_day=event_day,
                    props_index=props_index,
                    cache=cache,
                )
                built.append(dest)
        else:
            named_events: list[dict[str, Any]] | None = None
            if league in {"UFC", "NCAAF", "NCAAB", "NFL"}:
                named_events = iter_series_events(session, league, day=day)
                if league == "NFL":
                    series_index = _index_series_events(named_events or [])
                    props_index = _index_player_prop_events(named_events or [])
            for game in dest_games:
                if league in {"UFC", "NCAAF", "NCAAB"}:
                    away_name = str(game.get("away") or game.get("away_abbr") or "")
                    home_name = str(game.get("home") or game.get("home_abbr") or "")
                    if not away_name or not home_name:
                        continue
                    away_ref = _NameRef(away_name)
                    home_ref = _NameRef(home_name)
                    dates = candidate_event_dates(game, day)
                    if league == "UFC":
                        matcher = _match_ufc_event
                    elif league == "NCAAB":
                        matcher = _match_cbb_event
                    else:
                        matcher = _match_cfb_event
                    event = matcher(named_events or [], away_name, home_name, dates)
                    if event is None:
                        continue
                    row = {
                        "matchup": game.get("matchup") or f"{away_name} vs {home_name}",
                        "away_abbr": game.get("away_abbr") or away_name,
                        "home_abbr": game.get("home_abbr") or home_name,
                        "away": away_name,
                        "home": home_name,
                        "date": game.get("date"),
                        "polymarket_event_slug": event.get("slug"),
                    }
                    row.update(
                        build_poly_sides(
                            event,
                            game,
                            away_ref=away_ref,
                            home_ref=home_ref,
                            ts=ts,
                            session=session,
                            history_cache=history_cache,
                        )
                    )
                    built.append(row)
                    continue
                away_raw = str(game.get("away_abbr") or game.get("away") or "")
                home_raw = str(game.get("home_abbr") or game.get("home") or "")
                away_ref = resolve_team(league, away_raw)
                home_ref = resolve_team(league, home_raw)
                if away_ref is None or home_ref is None:
                    continue
                dates = candidate_event_dates(game, day)
                event = _match_event_for_game(
                    session,
                    league,
                    away_ref.poly_code,
                    home_ref.poly_code,
                    dates,
                    cache,
                    series_index,
                )
                if event is None:
                    if series_index is None:
                        series_index = _index_series_events(
                            iter_series_events(session, league, day=day)
                        )
                    event = _match_event_for_game(
                        session,
                        league,
                        away_ref.poly_code,
                        home_ref.poly_code,
                        dates,
                        cache,
                        series_index,
                    )
                if event is None:
                    continue
                row = {
                    "matchup": game.get("matchup") or f"{game.get('away_abbr')} @ {game.get('home_abbr')}",
                    "away_abbr": game.get("away_abbr"),
                    "home_abbr": game.get("home_abbr"),
                    "away": game.get("away"),
                    "home": game.get("home"),
                    "date": game.get("date"),
                    "start_time": event.get("startTime") or event.get("start_time"),
                    "polymarket_event_slug": event.get("slug"),
                }
                row.update(
                    build_poly_sides(
                        event,
                        game,
                        away_ref=away_ref,
                        home_ref=home_ref,
                        ts=ts,
                        session=session,
                        history_cache=history_cache,
                    )
                )
                _attach_player_props(
                    session,
                    row,
                    event,
                    league=league,
                    away_code=away_ref.poly_code,
                    home_code=home_ref.poly_code,
                    event_day=str(event.get("eventDate") or game.get("date") or ""),
                    props_index=props_index,
                    cache=cache,
                )
                built.append(row)

    return {
        "source": "gamma-api.polymarket.com",
        "api": f"{GAMMA_HOST}/events",
        "date": (day or datetime.now(PAGE_TZ).date()).isoformat(),
        "league": league,
        "scraped_at": datetime.now(UTC).isoformat(),
        "game_count": len(built),
        "games": built,
    }


def load_previous_games(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    games = raw.get("games") if isinstance(raw, dict) else None
    if not isinstance(games, list):
        return {}
    by_matchup: dict[str, dict[str, Any]] = {}
    for game in games:
        if isinstance(game, dict) and game.get("matchup"):
            by_matchup[str(game["matchup"])] = game
    return by_matchup


def merge_polymarket_into_game(
    game: dict[str, Any],
    poly_game: dict[str, Any],
    prev_game: dict[str, Any] | None = None,
) -> None:
    """Copy polymarket snapshots (including 24h CLOB history) onto matching sides."""
    _ = prev_game
    if poly_game.get("polymarket_event_slug"):
        game["polymarket_event_slug"] = poly_game["polymarket_event_slug"]
    for market in ("moneyline", "spread", "total"):
        src_market = poly_game.get(market)
        if not isinstance(src_market, dict):
            continue
        dst_market = game.get(market)
        if not isinstance(dst_market, dict):
            dst_market = {}
            game[market] = dst_market
        for side, snap in src_market.items():
            if not isinstance(snap, dict) or "line" not in snap:
                continue
            dst_side = dst_market.get(side)
            if not isinstance(dst_side, dict):
                dst_side = {"selection": side}
                dst_market[side] = dst_side
            dst_side["polymarket"] = dict(snap)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scrape Polymarket moneyline/spread/total prices (NFL also pulls player props)"
    )
    parser.add_argument(
        "--league",
        default="MLB",
        choices=["MLB", "WNBA", "NBA", "NHL", "UFC", "NCAAF", "CFB", "NCAAB", "CBB", "NFL"],
    )
    parser.add_argument("--date", default=None, help="Slate date YYYY-MM-DD")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    day = date.fromisoformat(args.date) if args.date else None
    league = normalize_league(args.league)
    result = scrape(league=league, day=day)
    out = args.out or DEFAULT_OUT[league]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {result['game_count']} {league} Polymarket games → {out}")
    if league == "NFL":
        n_props = sum(len(g.get("player_props") or []) for g in result.get("games") or [])
        print(f"  player props: {n_props}")


if __name__ == "__main__":
    main()
