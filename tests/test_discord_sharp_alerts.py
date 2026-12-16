"""Discord A/A+ sharp-money alerts (no network)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_AGG = Path(__file__).resolve().parents[1] / "data-aggregation"
if str(_AGG) not in sys.path:
    sys.path.insert(0, str(_AGG))

from discord_sharp_alerts import (  # noqa: E402
    alert_plays,
    build_embed,
    league_play_key,
    league_webhook_url_from_env,
    pct_bar,
    play_key,
    post_sharp_alerts,
    resolve_play_label,
)
from find_sharp_money import compute_model_confidence, format_play_label  # noqa: E402


def _purdue_play(**overrides) -> dict:
    play = {
        "matchup": "WAKE @ PUR",
        "matchup_display": "Wake Forest @ Purdue",
        "away_team": "Wake Forest",
        "home_team": "Purdue",
        "game_time_utc": "2099-09-12T16:00:00.000Z",
        "game_time_local": "9/12, 12:00PM",
        "date": "2099-09-12",
        "event_id": "34603628",
        "market": "spread",
        "side": "PUR",
        "home_away": "home",
        "play_label": "Purdue +3",
        "play_line": 3.0,
        "play_odds": -108.0,
        "line_move": -1.5,
        "public_bet_pct": 45,
        "handle_bet_pct": 93,
        "public_favors_bet_pct": 55,
        "vsin_public_bet_pct": 62,
        "vsin_handle_bet_pct": 92,
        "sbd_public_bet_pct": 45,
        "sbd_handle_bet_pct": 56,
        "tier": "A",
        "composite_gap": 101.25,
        "n_sources_agreeing": 3,
        "agreeing_sources": ["primary", "vsin", "sbd"],
        "rlm_confirmed": True,
        "rlm_source_used": "eva",
        "rlm_source_conflict": False,
        "public_favors": "away",
        "public_favors_name": "Wake Forest",
        "open": 4.5,
        "live": 3.0,
        "open_odds": -115.0,
        "live_odds": -108.0,
        "implied_fair_prob": 0.49567,
        "low_volume_dog_flag": None,
        "ml_spread_divergence": None,
        "polymarket_low_liquidity": False,
        "model_confidence": 90,
        "exchange_confirmation": {
            "exchange_fair_prob": 0.555,
            "exchange_edge_pct": 5.933,
            "exchange_rlm_confirmed": None,
            "polymarket_liquidity": 45850.78,
            "low_liquidity": False,
            "books_used": ["Polymarket"],
        },
    }
    play.update(overrides)
    return play


class _Resp:
    status_code = 204
    text = ""


def test_format_play_labels() -> None:
    assert format_play_label(name="Purdue", market="spread", line=3.0, odds=-108) == "Purdue +3"
    assert format_play_label(name="APP", market="moneyline", line=210) == "APP +210"
    assert format_play_label(name="Under", market="total", line=49.5, odds=-105) == "Under 49.5"


def test_purdue_embed_highlights_play_and_steam() -> None:
    embed = build_embed(_purdue_play(), league="NCAAF", config={"primary_source": "draftkings"})
    assert embed["title"].startswith("A")
    assert "Wake Forest @ Purdue" in embed["description"]
    play_field = next(f for f in embed["fields"] if f["name"] == "PLAY")
    assert "**Purdue +3**" in play_field["value"]
    assert play_field["value"].startswith(">>>")
    assert "(-108)" in play_field["value"]
    steam = next(f for f in embed["fields"] if f["name"] == "Steam")
    assert pct_bar(55) in steam["value"]
    assert pct_bar(93) in steam["value"]
    assert "55%" in steam["value"]
    assert "93%" in steam["value"]
    assert "Wake Forest" in steam["value"]
    assert "Purdue" in steam["value"]
    conf = next(f for f in embed["fields"] if f["name"] == "Confidence")
    assert "**90**" in conf["value"]
    assert "Fair 49.6%" in conf["value"]
    starts = next(f for f in embed["fields"] if f["name"] == "Starts")
    assert "12:00 PM ET" in starts["value"]
    assert "Sep 12" in starts["value"]
    assert "Starts" in embed["description"]


def test_resolve_play_label_moneyline_and_total() -> None:
    ml = {
        "market": "moneyline",
        "home_away": "away",
        "away_team": "APP",
        "side": "APP",
        "play_label": "APP +210",
        "live": 210,
    }
    tot = {
        "market": "total",
        "home_away": "under",
        "side": "Under",
        "play_label": "Under 49.5",
        "live": 49.5,
    }
    assert resolve_play_label(ml) == "APP +210"
    assert resolve_play_label(tot) == "Under 49.5"
    rebuilt = dict(ml)
    rebuilt.pop("play_label")
    assert resolve_play_label(rebuilt) == "APP +210"


def test_model_confidence_range_and_penalties() -> None:
    base = _purdue_play()
    score = compute_model_confidence(base)
    assert 70 <= score <= 100
    assert compute_model_confidence(base) == score
    plus = compute_model_confidence({**base, "tier": "A+"})
    assert plus >= score
    dog = compute_model_confidence({**base, "low_volume_dog_flag": True})
    assert dog < score
    assert 70 <= dog <= 100


def test_alert_plays_filters_b() -> None:
    plays = [
        _purdue_play(tier="A"),
        _purdue_play(tier="A+", event_id="1"),
        _purdue_play(tier="B", event_id="2"),
    ]
    alerts = alert_plays(plays)
    assert [p["tier"] for p in alerts] == ["A", "A+"]


def test_dedupe_and_a_plus_upgrade(tmp_path: Path) -> None:
    cache = tmp_path / ".discord_sent.json"
    posted: list[dict] = []

    def capture(_url: str, payload: dict) -> _Resp:
        posted.append(payload)
        return _Resp()

    output = {
        "league": "NCAAF",
        "config": {"primary_source": "draftkings"},
        "plays": [_purdue_play(), _purdue_play(tier="B", event_id="b-only")],
    }
    first = post_sharp_alerts(
        output,
        webhook_url="https://discord.com/api/webhooks/1/token",
        cache_path=cache,
        post_fn=capture,
    )
    assert first["posted"] == 1
    assert first["skipped"] == 0
    assert posted and len(posted[0]["embeds"]) == 1
    assert play_key(_purdue_play(), "NCAAF") in cache.read_text(encoding="utf-8")

    posted.clear()
    second = post_sharp_alerts(
        output,
        webhook_url="https://discord.com/api/webhooks/1/token",
        cache_path=cache,
        post_fn=capture,
    )
    assert second["posted"] == 0
    assert second["skipped"] == 1
    assert posted == []

    posted.clear()
    upgraded = {
        "league": "NCAAF",
        "config": {"primary_source": "draftkings"},
        "plays": [_purdue_play(tier="A+")],
    }
    third = post_sharp_alerts(
        upgraded,
        webhook_url="https://discord.com/api/webhooks/1/token",
        cache_path=cache,
        post_fn=capture,
    )
    assert third["posted"] == 1
    assert "A+" in posted[0]["embeds"][0]["title"]


def test_skips_plays_after_kickoff(tmp_path: Path) -> None:
    posted: list[dict] = []

    def capture(_url: str, payload: dict) -> _Resp:
        posted.append(payload)
        return _Resp()

    started = _purdue_play(game_time_utc="2020-01-01T00:00:00.000Z", play_label="Started +3")
    live = _purdue_play(event_id="later", side="LATER", play_label="Later +3")
    output = {
        "league": "NCAAF",
        "config": {"primary_source": "draftkings"},
        "plays": [started, live],
    }
    result = post_sharp_alerts(
        output,
        webhook_url="https://discord.com/api/webhooks/1/token",
        cache_path=tmp_path / ".discord_sent.json",
        post_fn=capture,
    )
    assert result["posted"] == 1
    assert result["skipped"] == 1
    assert len(posted[0]["embeds"]) == 1
    blob = json.dumps(posted[0]["embeds"])
    assert "Later +3" in blob
    assert "Started +3" not in blob


_MAIN = "https://discord.com/api/webhooks/1/main"
_NBA = "https://discord.com/api/webhooks/2/nba"


def _no_delay(monkeypatch) -> None:
    import discord_sharp_alerts

    monkeypatch.setattr(discord_sharp_alerts, "LEAGUE_POST_DELAY", 0)


def test_league_channel_gets_each_play_alongside_main(tmp_path: Path, monkeypatch) -> None:
    _no_delay(monkeypatch)
    sent: list[tuple[str, dict]] = []

    def capture(url: str, payload: dict) -> _Resp:
        sent.append((url, payload))
        return _Resp()

    output = {
        "league": "NBA",
        "config": {"primary_source": "draftkings"},
        "plays": [_purdue_play(event_id="1"), _purdue_play(event_id="2", side="OTHER")],
    }
    result = post_sharp_alerts(
        output,
        webhook_url=_MAIN,
        league_url=_NBA,
        cache_path=tmp_path / ".discord_sent.json",
        post_fn=capture,
    )
    main = [p for u, p in sent if u == _MAIN]
    league = [p for u, p in sent if u == _NBA]
    assert result["posted"] == 2 and result["league_posted"] == 2
    assert len(main) == 1 and len(main[0]["embeds"]) == 2  # batched, as before
    assert len(league) == 2 and all(len(p["embeds"]) == 1 for p in league)  # one per play


def test_league_channel_dedupes_apart_from_main(tmp_path: Path, monkeypatch) -> None:
    _no_delay(monkeypatch)
    cache = tmp_path / ".discord_sent.json"
    sent: list[str] = []

    def capture(url: str, _payload: dict) -> _Resp:
        sent.append(url)
        return _Resp()

    output = {"league": "NFL", "config": {}, "plays": [_purdue_play()]}
    # The league channel is added after the main one already posted.
    post_sharp_alerts(output, webhook_url=_MAIN, league_url=None, cache_path=cache, post_fn=capture)
    sent.clear()
    again = post_sharp_alerts(output, webhook_url=_MAIN, league_url=_NBA, cache_path=cache, post_fn=capture)
    assert sent == [_NBA]
    assert again["posted"] == 0 and again["league_posted"] == 1
    sent.clear()
    post_sharp_alerts(output, webhook_url=_MAIN, league_url=_NBA, cache_path=cache, post_fn=capture)
    assert sent == []


def test_league_channel_failure_does_not_block_main(tmp_path: Path, monkeypatch) -> None:
    _no_delay(monkeypatch)

    class _Bad:
        status_code = 404
        text = "Unknown Webhook"

    def sender(url: str, _payload: dict):
        return _Bad() if url == _NBA else _Resp()

    cache = tmp_path / ".discord_sent.json"
    output = {"league": "NBA", "config": {}, "plays": [_purdue_play()]}
    result = post_sharp_alerts(output, webhook_url=_MAIN, league_url=_NBA, cache_path=cache, post_fn=sender)
    assert result["posted"] == 1 and result["league_posted"] == 0
    # The league play stays unsent, so the next run retries it.
    assert league_play_key(play_key(_purdue_play(), "NBA")) not in cache.read_text(encoding="utf-8")


def test_league_webhook_env_lookup(monkeypatch) -> None:
    monkeypatch.setenv("DISCORD_SHARP_NBA_WEBHOOK_URL", _NBA)
    monkeypatch.setenv("DISCORD_SHARP_NHL_WEBHOOK_URL", "not-a-webhook")
    assert league_webhook_url_from_env("nba") == _NBA
    assert league_webhook_url_from_env("NHL") is None
    assert league_webhook_url_from_env("NCAAF") is None
    assert league_webhook_url_from_env("") is None
