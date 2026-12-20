"""Daily top-10 +EV table for X, built from the Convex `evOpportunities` log.

Rows are cards logged today (Pacific) for games that have not started, one per
player/stat/side, ranked by edge. With no rows there is no post.

  uv run python scripts/post_daily_ev_table.py --league nba --dry-run
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw

from ev_trading.fair_value.alert_card import (
    ACCENT,
    BG,
    CHIP,
    HEADER,
    LIME,
    MUTED,
    PANEL,
    PANEL_ALT,
    WHITE,
    _draw_text,
    _fetch_team_logo,
    _fit_font,
    _http_get,
    _load_font,
    _logo_chip,
    _paste,
    _text_size,
)
from ev_trading.fair_value.alert_card import DEFAULT_CACHE as LOGO_CACHE
from ev_trading.fair_value.devig import prob_to_american
from ev_trading.fair_value.ev_alerts import (
    _BOT_ROOT,
    PAGE_TZ,
    PUBLIC_DIR,
    _signed_line,
    _stat_short,
    book_label,
    book_logo_path,
    format_american,
    load_env,
    parse_matchup_abbrs,
    team_full_name,
    x_ev_posts_enabled,
)
from ev_trading.leagues import get_league

TOP_N = 10
DISCLAIMER = (
    "Lines frequently move, +EV opportunities may still not be available. "
    "Subscribe to Breton Discord on bretonanalytics.com to find these in real time."
)
HASHTAGS = "#SportsBettingX and #GamblingX"
POSTED_LOG = _BOT_ROOT / "output" / "ev" / ".daily_table_posted.json"
TABLE_DIR = _BOT_ROOT / "output" / "ev" / "daily_tables"
HEADSHOT_CACHE = _BOT_ROOT / "output" / "ev" / ".logo-cache" / "headshots"
HEADSHOT_URL = "https://a.espncdn.com/i/headshots/{league}/players/full/{id}.png"

_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


def player_key(name: str) -> str:
    """Accent/punctuation/suffix-insensitive name key shared with the headshot id maps."""
    text = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    tokens = re.sub(r"[^a-z0-9 ]+", " ", text.lower().replace("'", "").replace(".", "")).split()
    return " ".join(t for t in tokens if t not in _SUFFIXES)


def convex_query_url() -> str | None:
    """Deployment URL for public queries (`.convex.cloud`), derived from CONVEX_HTTP_URL if needed."""
    for name in ("CONVEX_URL", "VITE_CONVEX_URL"):
        value = (os.environ.get(name) or "").strip().rstrip("/")
        if value:
            return value
    site = (os.environ.get("CONVEX_HTTP_URL") or "").strip().rstrip("/")
    if site.endswith(".convex.site"):
        return site[: -len(".convex.site")] + ".convex.cloud"
    return None


def fetch_active_opportunities(url: str | None = None, *, timeout: float = 20.0) -> list[dict[str, Any]]:
    base = url or convex_query_url()
    if not base:
        raise RuntimeError("CONVEX_URL (or CONVEX_HTTP_URL) is not set")
    resp = requests.post(
        f"{base}/api/query",
        json={"path": "evOpportunities:listActive", "args": {}, "format": "json"},
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Convex listActive HTTP {resp.status_code}: {resp.text[:300]}")
    body = resp.json()
    if not isinstance(body, dict) or body.get("status") != "success":
        raise RuntimeError(f"Convex listActive failed: {str(body)[:300]}")
    value = body.get("value")
    return value if isinstance(value, list) else []


@dataclass(frozen=True, slots=True)
class TablePlay:
    league: str
    player: str | None
    matchup: str
    stat: str
    side: str
    line: float | None
    book: str
    book_odds: float
    fair_prob: float
    edge_pct: float
    posted_at: int
    start_time: int

    @classmethod
    def from_convex(cls, row: dict[str, Any]) -> TablePlay | None:
        try:
            return cls(
                league=str(row.get("league") or "nfl").lower(),
                player=(str(row["player"]).strip() or None) if row.get("player") else None,
                matchup=str(row.get("matchup") or ""),
                stat=str(row.get("stat") or ""),
                side=str(row.get("side") or ""),
                line=float(row["evLine"]) if row.get("evLine") is not None else None,
                book=str(row.get("evBook") or ""),
                book_odds=float(row["evOdds"]),
                fair_prob=float(row["fairProb"]),
                edge_pct=float(row["edgePct"]),
                posted_at=int(row["postedAt"]),
                start_time=int(row["startTime"]),
            )
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def dedupe_key(self) -> tuple[str, str, str]:
        who = player_key(self.player) if self.player else self.matchup.lower()
        return (who, self.stat.lower(), self.side.lower())

    @property
    def fair_american(self) -> int:
        return prob_to_american(self.fair_prob)

    @property
    def found_at(self) -> str:
        stamp = datetime.fromtimestamp(self.posted_at / 1000, tz=PAGE_TZ)
        return f"Found at {stamp.strftime('%I:%M %p').lstrip('0')} PT"

    def _team(self) -> tuple[str, str] | None:
        abbrs = parse_matchup_abbrs(self.matchup, self.league)
        if not abbrs:
            return None
        away, home = abbrs
        return (home, away) if self.side.lower() == "home" else (away, home)

    @property
    def name(self) -> str:
        if self.player:
            return self.player
        stat = self.stat.lower()
        if stat in {"moneyline", "spread"} and (team := self._team()):
            return team_full_name(team[0], self.league)
        return self.matchup

    @property
    def prop_text(self) -> str:
        """`OVER 10.5 Points`, `NO Anytime TD`, `SPREAD +3.5`, `UNDER 221.5 Total`."""
        stat = self.stat.lower()
        side = self.side.lower()
        if stat == "moneyline":
            return "MONEYLINE"
        if stat == "spread":
            if self.line is None:
                return "SPREAD"
            shown = -self.line if side == "away" else self.line
            return f"SPREAD {_signed_line(shown)}"
        short = _stat_short(stat)
        if side in {"yes", "no"} or self.line is None:
            return f"NO {short}" if side in {"no", "under"} else short
        return f"{side.upper()} {self.line:g} {short}"


def select_top_plays(
    rows: list[dict[str, Any]],
    league: str,
    *,
    day: str,
    now_ms: int,
    top_n: int = TOP_N,
) -> list[TablePlay]:
    """Today's (Pacific) pregame cards for one league, best edge per player/stat/side."""
    key = get_league(league).key
    best: dict[tuple[str, str, str], TablePlay] = {}
    for raw in rows:
        play = TablePlay.from_convex(raw)
        if play is None or play.league != key or play.start_time <= now_ms:
            continue
        posted_day = datetime.fromtimestamp(play.posted_at / 1000, tz=PAGE_TZ).date().isoformat()
        if posted_day != day:
            continue
        current = best.get(play.dedupe_key)
        if current is None or (play.edge_pct, -play.posted_at) > (current.edge_pct, -current.posted_at):
            best[play.dedupe_key] = play
    ranked = sorted(best.values(), key=lambda p: (-p.edge_pct, p.posted_at))
    return ranked[:top_n]


def tweet_text(league: str, day: str) -> str:
    d = datetime.fromisoformat(day)
    return f"{get_league(league).label} {d.month}/{d.day} Best +EV Plays\n{HASHTAGS}"


# --- rendering ---------------------------------------------------------------

def _headshot_ids(league: str) -> dict[str, str]:
    path = PUBLIC_DIR / f"{league}-player-espn-ids.json"
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _fetch_headshot(play: TablePlay, ids: dict[str, str]) -> Image.Image | None:
    espn_id = ids.get(player_key(play.player or ""))
    if not espn_id:
        return None
    cache = HEADSHOT_CACHE / play.league / f"{espn_id}.png"
    if not cache.is_file():
        try:
            data = _http_get(HEADSHOT_URL.format(league=play.league, id=espn_id))
        except Exception:  # noqa: BLE001
            return None
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(data)
    try:
        return Image.open(cache).convert("RGBA")
    except Exception:  # noqa: BLE001
        return None


def _circle(img: Image.Image | None, size: int, fill: tuple[int, int, int], initials: str) -> Image.Image:
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    disc = Image.new("RGBA", (size, size), (*fill, 255))
    if img is not None:
        src = img.copy()
        src.thumbnail((int(size * 1.35), int(size * 1.35)), Image.Resampling.LANCZOS)
        disc.alpha_composite(src, ((size - src.width) // 2, max(0, size - src.height)))
    else:
        _draw_text(ImageDraw.Draw(disc), (size / 2, size / 2), initials, font=_load_font(size // 3), fill=MUTED, anchor="mm")
    out.paste(disc, (0, 0), mask)
    return out


def _wrap(text: str, font: Any, max_width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if current and _text_size(font, trial)[0] > max_width:
            lines.append(current)
            current = word
        else:
            current = trial
    if current:
        lines.append(current)
    return lines


def render_table(
    plays: list[TablePlay],
    out_path: str | Path,
    *,
    league: str,
    day: str,
    fetch_headshots: bool = True,
) -> Path:
    W, margin = 1080, 36
    row_h, gap = 116, 10
    found_gray = (122, 128, 138)
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    small = _load_font(22, bold=False)
    disclaimer_lines = _wrap(DISCLAIMER, small, W - margin * 2 - 48)
    header_h, cols_h = 128, 44
    footer_h = 32 + len(disclaimer_lines) * 30
    H = margin + header_h + 16 + cols_h + len(plays) * (row_h + gap) + footer_h + margin
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    title = tweet_text(league, day).split("\n", 1)[0]
    draw.rounded_rectangle((margin, margin, W - margin, margin + header_h), radius=28, fill=HEADER)
    draw.rounded_rectangle((margin, margin, margin + 10, margin + header_h), radius=8, fill=ACCENT)
    title_font = _fit_font(title, W - margin * 2 - 80, 58, min_size=36)
    _draw_text(draw, (W / 2, margin + header_h / 2), title, font=title_font, fill=WHITE, anchor="mm")

    x_shot, shot = margin + 22, 84
    x_text = x_shot + shot + 22
    x_fair = 690
    x_logo, logo_w, logo_h = 790, 128, 60
    x_odds = W - margin - 22

    y = margin + header_h + 16
    col_font = _load_font(18, bold=True)
    for label, x, anchor in (
        ("PLAY", x_text, "lm"),
        ("FAIR", x_fair, "mm"),
        ("BOOK", x_logo + logo_w / 2, "mm"),
        ("ODDS", x_odds, "rm"),
    ):
        _draw_text(draw, (x, y + cols_h / 2), label, font=col_font, fill=MUTED, anchor=anchor)
    y += cols_h

    ids = _headshot_ids(league) if fetch_headshots else {}
    prop_font = _load_font(24, bold=True)
    found_font = _load_font(17, bold=False)
    fair_font = _load_font(32, bold=True)
    odds_font = _load_font(36, bold=True)
    for i, play in enumerate(plays):
        top = y + i * (row_h + gap)
        draw.rounded_rectangle((margin, top, W - margin, top + row_h), radius=20, fill=PANEL if i % 2 else PANEL_ALT)

        photo: Image.Image | None = None
        if fetch_headshots and play.player:
            photo = _fetch_headshot(play, ids)
        elif fetch_headshots and (team := play._team()):
            photo = _fetch_team_logo(team[0], cache_dir=LOGO_CACHE, league=league)
        initials = "".join(part[0] for part in play.name.split()[:2]).upper()
        _paste(img, _circle(photo, shot, CHIP, initials), (x_shot, top + (row_h - shot) // 2))
        draw = ImageDraw.Draw(img)

        name_font = _fit_font(play.name, x_fair - 70 - x_text, 32, min_size=22)
        _draw_text(draw, (x_text, top + 16), play.name, font=name_font, fill=WHITE)
        _draw_text(draw, (x_text, top + 56), play.prop_text, font=prop_font, fill=LIME)
        _draw_text(draw, (x_text, top + 88), play.found_at, font=found_font, fill=found_gray)

        mid = top + row_h / 2
        _draw_text(draw, (x_fair, mid), format_american(play.fair_american), font=fair_font, fill=MUTED, anchor="mm")
        logo_path = book_logo_path(play.book)
        if logo_path is not None:
            _paste(img, _logo_chip(Image.open(logo_path), logo_w, logo_h, pad=8), (x_logo, int(mid - logo_h / 2)))
            draw = ImageDraw.Draw(img)
        else:
            _draw_text(draw, (x_logo + logo_w / 2, mid), book_label(play.book), font=col_font, fill=WHITE, anchor="mm")
        _draw_text(draw, (x_odds, mid), format_american(play.book_odds), font=odds_font, fill=WHITE, anchor="rm")

    fy = y + len(plays) * (row_h + gap) + 14
    for j, line in enumerate(disclaimer_lines):
        _draw_text(draw, (W / 2, fy + j * 30), line, font=small, fill=found_gray, anchor="mt")

    img.save(dest, format="PNG", optimize=True)
    return dest


# --- posting -----------------------------------------------------------------

def _load_posted(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def post_daily_ev_table(
    league: str,
    *,
    dry_run: bool = False,
    force: bool = False,
    rows: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
    out_dir: Path | None = None,
    posted_log: Path | None = None,
    fetch_headshots: bool = True,
) -> dict[str, Any]:
    """Render and post one league's table. Returns a summary; never raises on Convex/X errors."""
    load_env()
    key = get_league(league).key
    now = now or datetime.now(tz=PAGE_TZ)
    day = now.astimezone(PAGE_TZ).date().isoformat()
    log_path = posted_log or POSTED_LOG
    posted = _load_posted(log_path)
    if not dry_run and not force and posted.get(key) == day:
        print(f"{key.upper()} +EV table: already posted for {day}.")
        return {"posted": 0, "reason": "already_posted", "day": day}

    if rows is None:
        try:
            rows = fetch_active_opportunities()
        except Exception as exc:  # noqa: BLE001
            print(f"{key.upper()} +EV table: Convex query failed: {exc}", flush=True)
            return {"posted": 0, "reason": "convex_error", "error": str(exc), "day": day}

    plays = select_top_plays(rows, key, day=day, now_ms=int(now.timestamp() * 1000))
    if not plays:
        print(f"{key.upper()} +EV table: no +EV plays logged today ({day}); skipping.")
        return {"posted": 0, "reason": "none", "day": day}

    png = (out_dir or TABLE_DIR) / f"{key}_{day}.png"
    render_table(plays, png, league=key, day=day, fetch_headshots=fetch_headshots)
    text = tweet_text(key, day)
    if not dry_run and not x_ev_posts_enabled():
        print(f"{key.upper()} +EV table: X skipped (X_EV_POSTS off or missing credentials). {png}")
        return {"posted": 0, "reason": "x_disabled", "plays": len(plays), "png": str(png), "day": day}

    from polymaker.x_client import post_tweet

    try:
        result = post_tweet(text, media_paths=[png], dry_run=dry_run, allow_text_fallback=False)
    except Exception as exc:  # noqa: BLE001
        print(f"{key.upper()} +EV table: tweet failed: {exc}", flush=True)
        return {"posted": 0, "reason": "x_error", "error": str(exc), "png": str(png), "day": day}

    if not dry_run:
        posted[key] = day
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(json.dumps(posted, indent=2) + "\n", encoding="utf-8")
    print(f"{key.upper()} +EV table: {len(plays)} plays → {result.url}")
    return {"posted": 1, "reason": "ok", "plays": len(plays), "png": str(png), "url": result.url, "day": day}
