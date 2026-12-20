"""Daily top-10 +EV X table: selection window, dedupe, copy, render, and post gating."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from PIL import Image

from ev_trading.fair_value import daily_ev_table as table
from ev_trading.fair_value.daily_ev_table import (
    TablePlay,
    convex_query_url,
    player_key,
    post_daily_ev_table,
    select_top_plays,
    tweet_text,
)
from ev_trading.fair_value.ev_alerts import PAGE_TZ

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=PAGE_TZ)
NOW_MS = int(NOW.timestamp() * 1000)
HOUR = 3_600_000


def _row(player: str | None, edge: float, *, league: str = "nba", stat: str = "points",
         side: str = "over", line: float | None = 25.5, posted: int = NOW_MS - HOUR,
         start: int = NOW_MS + 8 * HOUR, book: str = "draftkings") -> dict:
    row = {
        "alertKey": f"{league}|{player}|{stat}|{side}|{edge}",
        "league": league,
        "title": "t",
        "matchup": "GSW @ BOS",
        "awayAbbr": "GSW",
        "homeAbbr": "BOS",
        "evBook": book,
        "evOdds": 120.0,
        "fairProb": 0.5,
        "edgePct": edge,
        "quotes": [],
        "postedAt": posted,
        "startTime": start,
        "stat": stat,
        "side": side,
    }
    if line is not None:
        row["evLine"] = line
    if player:
        row["player"] = player
    return row


def test_select_filters_league_day_and_started_games() -> None:
    yesterday = int(datetime(2026, 12, 19, 22, 0, tzinfo=PAGE_TZ).timestamp() * 1000)
    rows = [
        _row("Keep Me", 9.0),
        _row("NFL Guy", 20.0, league="nfl"),
        _row("Yesterday", 15.0, posted=yesterday),
        _row("Started", 15.0, start=NOW_MS - 1),
    ]
    plays = select_top_plays(rows, "nba", day="2026-12-20", now_ms=NOW_MS)
    assert [p.player for p in plays] == ["Keep Me"]


def test_select_dedupes_player_stat_side_and_caps_at_ten() -> None:
    rows = [_row(f"Player {i}", float(i)) for i in range(15)]
    rows.append(_row("Player 3", 50.0, line=26.5, book="kalshi"))
    rows.append(_row("Player 3", 40.0, side="under"))
    plays = select_top_plays(rows, "nba", day="2026-12-20", now_ms=NOW_MS)
    assert len(plays) == 10
    assert plays[0].player == "Player 3" and plays[0].edge_pct == 50.0 and plays[0].book == "kalshi"
    assert plays[1].player == "Player 3" and plays[1].side == "under"
    assert sum(1 for p in plays if p.player == "Player 3" and p.side == "over") == 1
    assert [p.edge_pct for p in plays] == sorted((p.edge_pct for p in plays), reverse=True)


def test_play_copy() -> None:
    over = TablePlay.from_convex(_row("Stephen Curry", 9.0, posted=NOW_MS - 45 * 60_000))
    assert over is not None
    assert over.prop_text == "OVER 25.5 Points"
    assert over.found_at == "Found at 9:15 AM PT"
    assert over.fair_american == -100

    spread = TablePlay.from_convex(_row(None, 6.0, stat="spread", side="away", line=-4.5))
    assert spread is not None
    assert spread.name == "Golden State Warriors"
    assert spread.prop_text == "SPREAD +4.5"

    td = TablePlay.from_convex(_row("Kaelon Black", 6.0, league="nfl", stat="anytime_td", side="yes", line=None))
    assert td is not None and td.prop_text == "Anytime TD"

    assert tweet_text("nba", "2026-12-15") == "NBA 12/15 Best +EV Plays\n#SportsBettingX and #GamblingX"
    assert tweet_text("nfl", "2026-12-17").startswith("NFL 12/17 ")
    assert player_key("Luka Dončić") == "luka doncic"
    assert player_key("Jaren Jackson Jr.") == "jaren jackson"


def test_convex_query_url_derives_cloud_from_site(monkeypatch) -> None:
    monkeypatch.delenv("CONVEX_URL", raising=False)
    monkeypatch.delenv("VITE_CONVEX_URL", raising=False)
    monkeypatch.setenv("CONVEX_HTTP_URL", "https://happy-otter-123.convex.site/")
    assert convex_query_url() == "https://happy-otter-123.convex.cloud"
    monkeypatch.setenv("CONVEX_URL", "https://explicit.convex.cloud")
    assert convex_query_url() == "https://explicit.convex.cloud"


def test_post_skips_when_no_plays(tmp_path: Path) -> None:
    summary = post_daily_ev_table(
        "nba", rows=[_row("NFL Guy", 9.0, league="nfl")], now=NOW,
        out_dir=tmp_path, posted_log=tmp_path / "posted.json", fetch_headshots=False,
    )
    assert summary["reason"] == "none"
    assert not list(tmp_path.glob("*.png"))


def test_post_renders_tweets_once_per_day(monkeypatch, tmp_path: Path) -> None:
    tweets: list[tuple[str, list]] = []
    monkeypatch.setattr(table, "x_ev_posts_enabled", lambda: True)
    monkeypatch.setattr(
        "polymaker.x_client.post_tweet",
        lambda text, **kw: tweets.append((text, kw["media_paths"])) or type("R", (), {"url": "https://x.test/1"})(),
    )
    rows = [_row(f"Player {i}", float(i + 5)) for i in range(12)]
    log = tmp_path / "posted.json"
    kwargs = {"rows": rows, "now": NOW, "out_dir": tmp_path, "posted_log": log, "fetch_headshots": False}

    first = post_daily_ev_table("nba", **kwargs)
    assert first["posted"] == 1 and first["plays"] == 10
    assert tweets[0][0] == "NBA 12/20 Best +EV Plays\n#SportsBettingX and #GamblingX"
    png = Path(first["png"])
    with Image.open(png) as img:
        assert img.width == 1080 and img.height > 1000
    assert json.loads(log.read_text()) == {"nba": "2026-12-20"}

    second = post_daily_ev_table("nba", **kwargs)
    assert second["reason"] == "already_posted"
    assert len(tweets) == 1


def test_post_respects_x_kill_switch(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(table, "x_ev_posts_enabled", lambda: False)
    summary = post_daily_ev_table(
        "nba", rows=[_row("Player", 9.0)], now=NOW,
        out_dir=tmp_path, posted_log=tmp_path / "posted.json", fetch_headshots=False,
    )
    assert summary["reason"] == "x_disabled"
    assert not (tmp_path / "posted.json").exists()
