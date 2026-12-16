# -*- coding: utf-8 -*-
"""Unit tests for Phase 02 (Binance 24H overnight stitching) and Phase 04A (Pre-market Battle Map)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import zenoview_ondemand_cache as zoc
import zenoview_premarket_brief as zpb


def test_binance_us_tradfi_perps_contains_core_symbols():
    for sym in ("MU", "NVDA", "AMD", "QQQ", "MRVL", "SNDK", "SOXL", "SOXS"):
        assert sym in zoc.BINANCE_US_TRADFI_PERPS


def test_is_us_rth_and_overnight_et_all_sessions():
    # Wednesday 2026-06-10 08:45 UTC == 04:45 EDT (Pre-market) -> RTH False, Overnight False!
    assert zoc._is_us_rth_now_et(datetime(2026, 6, 10, 8, 45, tzinfo=timezone.utc).timestamp()) is False
    assert zoc._is_us_overnight_now_et(datetime(2026, 6, 10, 8, 45, tzinfo=timezone.utc).timestamp()) is False
    # Wednesday 2026-06-10 14:30 UTC == 10:30 EDT (RTH) -> RTH True, Overnight False
    assert zoc._is_us_rth_now_et(datetime(2026, 6, 10, 14, 30, tzinfo=timezone.utc).timestamp()) is True
    assert zoc._is_us_overnight_now_et(datetime(2026, 6, 10, 14, 30, tzinfo=timezone.utc).timestamp()) is False
    # Wednesday 2026-06-10 21:30 UTC == 17:30 EDT (After-hours) -> RTH False, Overnight False!
    assert zoc._is_us_overnight_now_et(datetime(2026, 6, 10, 21, 30, tzinfo=timezone.utc).timestamp()) is False
    # Wednesday 2026-06-10 02:30 UTC == Tuesday 22:30 EDT (Overnight) -> Overnight True
    assert zoc._is_us_overnight_now_et(datetime(2026, 6, 10, 2, 30, tzinfo=timezone.utc).timestamp()) is True
    # Saturday 2026-06-13 15:00 UTC (Weekend) -> Overnight True
    assert zoc._is_us_overnight_now_et(datetime(2026, 6, 13, 15, 0, tzinfo=timezone.utc).timestamp()) is True


def test_stitch_binance_overnight_bars_merges_and_deduplicates(monkeypatch):
    import io

    # 2026-06-10 19:45:00 EDT == 2026-06-10 23:45:00 UTC (ms=1781135100000)
    # 2026-06-10 20:00:00 EDT == 2026-06-11 00:00:00 UTC (ms=1781136000000)
    t1_ms = int(datetime(2026, 6, 10, 23, 45, tzinfo=timezone.utc).timestamp() * 1000)
    t2_ms = int(datetime(2026, 6, 11, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    fake_rows = [
        [t1_ms, "100.5", "101.5", "100.2", "101.4", "500"],
        [t2_ms, "101.4", "102.0", "101.1", "101.8", "800"],
    ]

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(zoc, "_is_us_overnight_now_et", lambda *a, **kw: True)
    import urllib.request

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *a, **kw: _FakeResp(json.dumps(fake_rows).encode("utf-8")),
    )
    payload = {
        "bars": [
            {"time": "2026-06-10T19:30:00", "open": 100.0, "high": 101.0, "low": 99.5, "close": 100.5, "volume": 1000},
            {"time": "2026-06-10T19:45:00", "open": 100.5, "high": 101.2, "low": 100.0, "close": 101.0, "volume": 1200},
        ],
    }
    out = zoc._stitch_binance_overnight_bars(payload, "MU", "15m")
    assert len(out["bars"]) == 3
    assert out["bars"][-1]["time"] == "2026-06-10T20:00:00"
    assert out["bars"][-1]["close"] == 101.8
    assert out["bars"][1]["close"] == 101.4
    assert out["live_feed"]["realtime"] is True
    assert out["live_feed"]["source"] == "binance_24h_perp"


def test_premarket_brief_builds_9_symbols_and_formats_embed(tmp_path):
    dash = {
        "stance": {
            "light": "green",
            "banner_text": "多头占优，回踩做多猎杀区择机承接",
            "action_advice": "分批低吸，严守止损",
        },
        "macro": {"vix": 16.4},
    }
    (tmp_path / "zenoview_dashboard.json").write_text(json.dumps(dash), encoding="utf-8")

    def fake_fetcher(sym: str, tf: str, extended: bool):
        if tf == "1d":
            bars = [{"close": 100.0 + i * 0.5} for i in range(30)]
            return {
                "bars": bars,
                "sr_ladder": {"s1": 110.0, "r1": 120.0, "sl": 108.0, "short_sl": 122.0},
                "meta": {"source": "yahoo_1d"},
            }
        return {
            "bars": [{"close": 111.0}],
            "sr_ladder": {
                "s1": 110.5,
                "r1": 118.0,
                "sl": 109.0,
                "short_sl": 119.5,
                "hunt_zone": [110.5, 111.5],
                "short_hunt_zone": [118.0, 119.0],
            },
            "sr_confluence": [
                {
                    "side": "support",
                    "daily_key": "S1",
                    "intraday_key": "S1",
                    "daily_level": 110.0,
                    "zone": [110.0, 110.5],
                    "diff_pct": 0.45,
                }
            ]
            if sym == "MU"
            else [],
            "meta": {"source": "yahoo+binance_24h", "overnight_live": sym in ("SOXL", "SOXS")},
        }

    brief = zpb.build_premarket_brief(
        chart_fetcher=fake_fetcher,
        cache_dir=str(tmp_path),
    )
    assert brief["ok"] is True
    assert len(brief["items"]) == 9
    assert brief["macro"]["light"] == "green"
    assert brief["macro"]["vix"] == 16.4
    assert "MU" in brief["summary"]["long_hunt_hits"]
    assert brief["summary"]["resonance_count"] == 1

    emb = zpb.format_premarket_brief_discord_embed(brief)
    assert emb["title"].startswith("🗺️")
    assert len(emb["fields"]) == 9
    assert "MU" in emb["description"]


def test_should_send_scheduled_brief_et_window_and_dedupe(tmp_path):
    state_file = str(tmp_path / "brief_state.json")
    # Wednesday 2026-06-10 12:35 UTC == 08:35 EDT (within 08:30-08:55 ET window)
    ok1, et_day1 = zpb.should_send_scheduled_brief(
        datetime(2026, 6, 10, 12, 35, tzinfo=timezone.utc),
        state_path=state_file,
    )
    assert ok1 is True
    assert et_day1 == "2026-06-10"

    zpb.mark_scheduled_brief_sent(et_day1, state_path=state_file)
    # Same day later in window -> deduped False
    ok2, _ = zpb.should_send_scheduled_brief(
        datetime(2026, 6, 10, 12, 45, tzinfo=timezone.utc),
        state_path=state_file,
    )
    assert ok2 is False

    # Next trading day 08:35 EDT -> True again
    ok3, et_day3 = zpb.should_send_scheduled_brief(
        datetime(2026, 6, 11, 12, 35, tzinfo=timezone.utc),
        state_path=state_file,
    )
    assert ok3 is True
    assert et_day3 == "2026-06-11"

    # Weekend Saturday 08:35 EDT -> False
    ok_wknd, _ = zpb.should_send_scheduled_brief(
        datetime(2026, 6, 13, 12, 35, tzinfo=timezone.utc),
        state_path=state_file,
    )
    assert ok_wknd is False
