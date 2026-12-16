# -*- coding: utf-8 -*-
import json
import os
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from zenoview_ai_chart_copilot import AiChartCopilotEngine
from zenoview_resonance_monitor import (
    DEFAULT_ALWAYS_ON_SYMBOLS,
    DEFAULT_RTH_SYMBOLS,
    DEFAULT_TARGET_CHANNEL_IDS,
    ResonanceMonitorEngine,
    format_resonance_discord_embed_dict,
    is_us_rth_or_premarket,
)
from zenoview_v2_engine import compute_sr_confluence, compute_sr_ladder


def _make_sample_df(n: int = 80, base: float = 100.0) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    closes = base + np.cumsum(rng.normal(0.05, 0.8, size=n))
    opens = closes + rng.normal(0.0, 0.3, size=n)
    highs = np.maximum(opens, closes) + rng.uniform(0.3, 1.2, size=n)
    lows = np.minimum(opens, closes) - rng.uniform(0.3, 1.2, size=n)
    vols = rng.uniform(500_000, 2_000_000, size=n)
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}
    )


def test_short_hunt_zone_and_short_sl_across_timeframes():
    df = _make_sample_df(90, base=120.0)
    for tf in ("1m", "5m", "15m", "65m", "1d"):
        sr = compute_sr_ladder(df, symbol="MU", tf=tf)
        assert sr is not None
        assert "short_hunt_zone" in sr and "short_sl" in sr
        hz_lo, hz_hi = sr["hunt_zone"]
        shz_lo, shz_hi = sr["short_hunt_zone"]
        assert sr["sl"] < hz_lo < hz_hi == sr["s1"]
        assert sr["r1"] == shz_lo < shz_hi < sr["short_sl"]
        assert sr["r1"] > sr["anchor_close"] > sr["s1"]


def test_compute_sr_confluence_detects_support_and_resistance():
    daily_sr = {"tf": "1d", "s1": 100.0, "sl": 97.0, "s2": 94.0, "r1": 110.0, "r2": 116.0}
    intra_sr = {"tf": "15m", "s1": 100.3, "r1": 109.8, "anchor_close": 100.4}
    confs = compute_sr_confluence(intra_sr, daily_sr, current_price=100.4, tol_pct=0.50, near_price_pct=0.35)
    sides = {c["side"]: c for c in confs}
    assert "support" in sides and "resistance" in sides
    assert sides["support"]["price_in_or_near"] is True
    assert sides["resistance"]["price_in_or_near"] is False

    # 1d vs 1d should not self-match
    assert compute_sr_confluence(daily_sr, daily_sr, current_price=100.0) == []


def test_resonance_5_layer_antispam_and_merge(tmp_path):
    cfg_p = str(tmp_path / "res_cfg.json")
    st_p = str(tmp_path / "res_state.json")
    eng = ResonanceMonitorEngine(config_path=cfg_p, state_path=st_p)
    cfg = eng.get_config()
    assert set(cfg["rth_symbols"]) == set(DEFAULT_RTH_SYMBOLS)
    assert set(cfg["always_on_symbols"]) == set(DEFAULT_ALWAYS_ON_SYMBOLS)
    assert cfg["target_channel_ids"] == DEFAULT_TARGET_CHANNEL_IDS

    # Session window check: Wed 10:00 ET (RTH) vs Wed 22:00 ET (Overnight)
    rth_dt = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
    night_dt = datetime(2026, 12, 17, 3, 0, tzinfo=timezone.utc)  # 22:00 ET
    assert is_us_rth_or_premarket(rth_dt) is True
    assert is_us_rth_or_premarket(night_dt) is False
    rth_syms = [s for s, _ in eng.active_symbols_now(cfg=cfg, now_utc=rth_dt)]
    night_syms = [s for s, _ in eng.active_symbols_now(cfg=cfg, now_utc=night_dt)]
    assert len(rth_syms) == 9
    assert set(night_syms) == {"SOXL", "SOXS", "SKHYNIX"}

    # Burst hit: MU + NVDA simultaneously -> merged into 1 batch card
    evals_burst = [
        {
            "symbol": "MU",
            "ok": True,
            "confluences": [{
                "symbol": "MU", "side": "support", "tf": "15m", "price": 100.1,
                "daily_key": "日K S1", "daily_level": 100.0, "intraday_key": "S1", "intraday_level": 100.2,
                "zone": [100.0, 100.2], "diff_pct": 0.2, "price_dist_pct": 0.0, "price_in_or_near": True, "sl": 97.5,
            }],
        },
        {
            "symbol": "NVDA",
            "ok": True,
            "confluences": [{
                "symbol": "NVDA", "side": "support", "tf": "15m", "price": 140.1,
                "daily_key": "日K S1", "daily_level": 140.0, "intraday_key": "S1", "intraday_level": 140.3,
                "zone": [140.0, 140.3], "diff_pct": 0.21, "price_dist_pct": 0.0, "price_in_or_near": True, "sl": 136.0,
            }],
        },
    ]
    t0 = 1_797_400_000.0
    sent1 = eng.process_evaluations(evals_burst, now_ts=t0, now_utc=rth_dt, cfg=cfg)
    assert len(sent1) == 2
    merged_embed = format_resonance_discord_embed_dict(sent1)
    assert "汇总" in merged_embed["title"]

    # Immediate repeat while still hovering -> blocked by hysteresis lock
    sent2 = eng.process_evaluations(evals_burst, now_ts=t0 + 120, now_utc=rth_dt, cfg=cfg)
    assert sent2 == []

    # Another symbol (QQQ) arrives within 15-min global throttle window -> queued, NOT sent immediately
    evals_qqq = [{
        "symbol": "QQQ",
        "ok": True,
        "confluences": [{
            "symbol": "QQQ", "side": "resistance", "tf": "5m", "price": 635.0,
            "daily_key": "日K R1", "daily_level": 635.2, "intraday_key": "R1", "intraday_level": 634.9,
            "zone": [634.9, 635.2], "diff_pct": 0.05, "price_dist_pct": 0.0, "price_in_or_near": True, "sl": 640.0,
        }],
    }]
    sent3 = eng.process_evaluations(evals_qqq, now_ts=t0 + 300, now_utc=rth_dt, cfg=cfg)
    assert sent3 == []

    # After 15-min window elapses -> queued QQQ flushes cleanly
    sent4 = eng.process_evaluations([], now_ts=t0 + 960, now_utc=rth_dt, cfg=cfg)
    assert len(sent4) == 1 and sent4[0]["symbol"] == "QQQ"
    single_embed = format_resonance_discord_embed_dict(sent4)
    assert "QQQ" in single_embed["title"]


def test_ai_chart_copilot_retries_transient_502(tmp_path):
    calls = {"n": 0}

    def fake_post(url, headers, payload, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return 502, "Bad Gateway"
        return 200, json.dumps({
            "choices": [{
                "message": {
                    "content": json.dumps({"headline": "测试成功", "bias": "bullish"})
                }
            }]
        })

    eng = AiChartCopilotEngine(cache_dir=str(tmp_path), http_post_fn=fake_post, timeout_sec=5.0)
    ok, parsed, tag, err = eng._call_deepseek_json(
        api_key="sk-test",
        model="deepseek-flash",
        system_prompt="sys",
        user_prompt="usr",
    )
    assert ok is True
    assert calls["n"] == 2
    assert parsed["headline"] == "测试成功"
    assert err == ""
