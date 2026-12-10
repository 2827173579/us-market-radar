# -*- coding: utf-8 -*-
import json
import os
import tempfile
import threading
import time
import urllib.request
from unittest.mock import MagicMock, patch

import discord

from zenoview_macro_risk import (
    DEF_BASKET_SYMBOLS,
    OFF_BASKET_SYMBOLS,
    TRAD_BREADTH_SYMBOLS,
    TECH_BREADTH_SYMBOLS,
    MacroRiskEngine,
    classify_defensive_state,
    compute_dynamic_defensive_sr,
    evaluate_broad_selloff,
    extract_session_pct,
)
from zenoview_ondemand_cache import OnDemandCacheEngine
from zenoview_readonly_server import create_zenoview_readonly_server


def test_dynamic_sr_monotonic_and_vix_scaling() -> None:
    spreads = [-3.0 + (i % 15) * 0.45 for i in range(60)]
    low_vix = compute_dynamic_defensive_sr(spreads, vix_spot=12.0, vix_med20=20.0)
    high_vix = compute_dynamic_defensive_sr(spreads, vix_spot=32.0, vix_med20=20.0)
    mid_vix = compute_dynamic_defensive_sr(spreads, vix_spot=20.0, vix_med20=20.0)

    for sr in (low_vix, mid_vix, high_vix):
        assert sr["s2"] < sr["s1"] < 0 < sr["r1"] < sr["r2"]
        assert sr["sample_days"] == 60

    assert low_vix["vix_scale"] == 0.80  # clamped floor
    assert high_vix["vix_scale"] == 1.45  # clamped ceiling
    assert high_vix["r2"] > mid_vix["r2"] >= low_vix["r2"]
    assert high_vix["s2"] < mid_vix["s2"] <= low_vix["s2"]

    sparse = compute_dynamic_defensive_sr([0.2, -0.3], vix_spot=None, vix_med20=None)
    assert sparse["s2"] < sparse["s1"] < 0 < sparse["r1"] < sparse["r2"]
    assert sparse["vix_scale"] == 1.0


def test_extended_hours_uses_pure_ext_pct_only() -> None:
    live_q = {
        "NVDA": {"p": 130.0, "c": 4.2, "ep": 128.5, "ec": -1.15},
        "KO": {"p": 95.0, "c": -2.0},  # 无扩展盘 ep/ec
    }
    snap_tickers = {
        "NVDA": {"pct_change": 4.2, "effective_pct": 4.2},
        "KO": {"pct_change": -2.0, "effective_pct": -2.0},
        "TLT": {"pct_change": -1.5, "effective_pct": -1.5, "ext_price": 82.0, "ext_pct": 0.65},
    }
    for sess in ("PRE_MARKET", "POST_MARKET", "OVERNIGHT"):
        assert extract_session_pct("NVDA", live_q, snap_tickers, sess) == -1.15
        assert extract_session_pct("KO", live_q, snap_tickers, sess) is None
        assert extract_session_pct("TLT", live_q, snap_tickers, sess) == 0.65

    assert extract_session_pct("NVDA", live_q, snap_tickers, "REGULAR") == 4.2
    assert extract_session_pct("KO", live_q, snap_tickers, "REGULAR") == -2.0


def test_defensive_reversal_downgrade_and_support_rebound() -> None:
    s2, s1, r1, r2 = -2.4, -1.2, 1.4, 2.6

    # 1. 冲顶 R2 -> danger
    peak = classify_defensive_state(score_pp=2.80, day_high=2.85, day_low=0.5, s2=s2, s1=s1, r1=r1, r2=r2)
    assert peak["severity"] == "danger"
    assert peak["regime"] == "EXTREME_RESISTANCE"
    assert "R2" in peak["action_hint"]

    # 2. R1~R2 加速 -> danger
    accel = classify_defensive_state(score_pp=1.90, day_high=1.95, day_low=0.3, s2=s2, s1=s1, r1=r1, r2=r2)
    assert accel["severity"] == "danger"
    assert accel["regime"] == "RESISTANCE_ACCEL"

    # 3. 高位遇阻回落（核心降级 danger -> warning）
    pullback = classify_defensive_state(score_pp=1.80, day_high=2.50, day_low=0.4, s2=s2, s1=s1, r1=r1, r2=r2)
    assert pullback["severity"] == "warning"
    assert pullback["regime"] == "RESISTANCE_PULLBACK"
    assert pullback["direction"] == "pullback"
    assert "防御遇阻回落" in pullback["action_hint"]
    assert "忌盲目割肉" in pullback["action_hint"]

    # 4. 触撑反弹 -> overheated
    rebound = classify_defensive_state(score_pp=-0.95, day_high=-0.2, day_low=-1.60, s2=s2, s1=s1, r1=r1, r2=r2)
    assert rebound["severity"] == "overheated"
    assert rebound["regime"] == "SUPPORT_REBOUND"
    assert rebound["direction"] == "rebound"
    assert "防御触撑反弹" in rebound["action_hint"]

    # 5. 极值支撑 S2 -> overheated
    ext_sup = classify_defensive_state(score_pp=-2.55, day_high=-0.5, day_low=-2.60, s2=s2, s1=s1, r1=r1, r2=r2)
    assert ext_sup["severity"] == "overheated"
    assert ext_sup["regime"] == "EXTREME_SUPPORT"
    assert "严禁脑热满仓梭哈" in ext_sup["action_hint"]

    # 6. 中枢均衡 -> neutral
    neu = classify_defensive_state(score_pp=0.25, day_high=0.45, day_low=-0.2, s2=s2, s1=s1, r1=r1, r2=r2)
    assert neu["severity"] == "neutral"
    assert neu["regime"] == "NEUTRAL"


def test_broad_selloff_median_tolerance_and_vwap_recovery() -> None:
    # 7只传统龙头里 6 只下跌、1 只财报暴涨 +15.0%（算术平均会被拉成正数，但中位数依然 <= -1.2%）
    trad_pcts = {
        "JPM": -2.1,
        "XOM": -1.4,
        "WMT": -1.5,
        "CAT": -3.2,
        "KO": -1.3,
        "LLY": 15.0,  # 单股财报暴涨噪声
        "DIA": -1.8,
    }
    tech_pcts = {"QQQ": -2.2, "SMH": -3.1, "NVDA": -4.0}

    def _mk_inputs(spy_px: float, spy_vwap: float, qqq_px: float, qqq_vwap: float, trad_override=None, tech_override=None):
        t_src = trad_override if trad_override is not None else trad_pcts
        k_src = tech_override if tech_override is not None else tech_pcts
        lq = {}
        st = {}
        for s, v in t_src.items():
            lq[s] = {"p": 100.0, "c": v}
        for s, v in k_src.items():
            lq[s] = {"p": 100.0, "c": v}
        lq["SPY"] = {"p": spy_px, "c": -1.7}
        lq["QQQ"] = {"p": qqq_px, "c": k_src["QQQ"]}
        st["SPY"] = {"last": spy_px, "vwap": spy_vwap}
        st["QQQ"] = {"last": qqq_px, "vwap": qqq_vwap}
        return lq, st

    # 1) 低于 VWAP -> SEVERE
    lq1, st1 = _mk_inputs(spy_px=690.0, spy_vwap=695.0, qqq_px=610.0, qqq_vwap=615.0)
    res_sev = evaluate_broad_selloff(lq1, st1, "REGULAR")
    assert res_sev["level"] == "SEVERE"
    assert res_sev["trad_down_count"] == 6
    assert res_sev["trad_median_pct"] == -1.5
    assert res_sev["tech_median_pct"] == -3.1
    assert "系统性普跌" in res_sev["banner_text"]

    # 2) 同等较昨收重跌，但 SPY & QQQ 双双站回 VWAP -> RECOVERING（自动降级）
    lq2, st2 = _mk_inputs(spy_px=696.2, spy_vwap=695.0, qqq_px=616.0, qqq_vwap=615.0)
    res_rec = evaluate_broad_selloff(lq2, st2, "REGULAR")
    assert res_rec["level"] == "RECOVERING"
    assert res_rec["spy_above_vwap"] is True and res_rec["qqq_above_vwap"] is True
    assert "低开修复中" in res_rec["banner_text"]

    # 3) 1 级温和普跌 -> MODERATE
    mod_trad = {"JPM": -0.8, "XOM": -0.6, "WMT": -0.55, "CAT": -1.1, "KO": -0.7, "LLY": 0.4, "DIA": 0.2}
    mod_tech = {"QQQ": -1.1, "SMH": -1.5, "NVDA": -1.3}
    lq3, st3 = _mk_inputs(spy_px=694.0, spy_vwap=695.0, qqq_px=614.0, qqq_vwap=615.0, trad_override=mod_trad, tech_override=mod_tech)
    res_mod = evaluate_broad_selloff(lq3, st3, "REGULAR")
    assert res_mod["level"] == "MODERATE"
    assert res_mod["banner_text"] == ""
    assert "市场偏弱" in res_mod["pill_text"]

    # 4) 正常行情 -> NONE
    ok_trad = {s: 0.4 for s in TRAD_BREADTH_SYMBOLS}
    ok_tech = {s: 0.8 for s in TECH_BREADTH_SYMBOLS}
    lq4, st4 = _mk_inputs(spy_px=700.0, spy_vwap=695.0, qqq_px=620.0, qqq_vwap=615.0, trad_override=ok_trad, tech_override=ok_tech)
    res_none = evaluate_broad_selloff(lq4, st4, "REGULAR")
    assert res_none["level"] == "NONE"
    assert res_none["banner_text"] == ""


def test_readonly_server_macro_pulse_includes_risk_objects() -> None:
    with tempfile.TemporaryDirectory() as td:
        charts_dir = os.path.join(td, "zenoview_charts")
        os.makedirs(charts_dir, exist_ok=True)
        for idx, sym in enumerate(DEF_BASKET_SYMBOLS + OFF_BASKET_SYMBOLS):
            bars = []
            base = 100.0
            for d in range(25):
                # 让防御股与进攻股每天有明确分化
                step = 0.008 if sym in DEF_BASKET_SYMBOLS else -0.01
                base = base * (1.0 + step * (1 if (d + idx) % 2 == 0 else -0.5))
                bars.append({"time": f"2026-11-{d+1:02d}", "close": round(base, 2)})
            with open(os.path.join(charts_dir, f"{sym}.json"), "w", encoding="utf-8") as f:
                json.dump({"daily": bars}, f)

        snap_path = os.path.join(td, "latest_radar_snapshot.json")
        live_path = os.path.join(td, "live_quotes.json")
        vix_path = os.path.join(td, "vix_regime_cache.json")

        with open(vix_path, "w", encoding="utf-8") as f:
            json.dump({"vix_spot": 24.5, "vix_20d_median": 19.0}, f)

        with open(snap_path, "w", encoding="utf-8") as f:
            json.dump({
                "updated_at_et": "2026-12-10 10:15:00",
                "session_code": "REGULAR",
                "vix_regime": {"vix_spot": 24.5, "vix_term_ratio": 0.97},
                "market_temperature": {"macro_bubble_score": 5.0},
                "futures": {"NQ=F": {"code": "NQ", "last": 26500.0, "pct_chg": -1.5}},
                "cross_market_liquidity": {"hyg_ief_ratio": 0.835, "stress_level": "calm"},
                "tickers": {
                    "SPY": {"last": 710.0, "vwap": 715.0},
                    "QQQ": {"last": 640.0, "vwap": 646.0},
                    "NVDA": {"secret_kol": "HIDDEN"},
                },
            }, f)

        q_map = {
            "KO": {"p": 95.0, "c": 0.5},
            "PEP": {"p": 134.0, "c": 0.4},
            "MCD": {"p": 281.0, "c": 0.2},
            "LLY": {"p": 1380.0, "c": -0.3},
            "MRNA": {"p": 240.0, "c": 0.1},
            "TLT": {"p": 82.0, "c": 0.8},
            "GLD": {"p": 340.0, "c": -0.2},
            "VIXY": {"p": 21.0, "c": 7.5},
            "SOXL": {"p": 33.0, "c": -6.5},
            "SMH": {"p": 420.0, "c": -2.5},
            "NVDA": {"p": 127.0, "c": -3.2},
            "QQQ": {"p": 640.0, "c": -2.1},
            "SPY": {"p": 710.0, "c": -1.8},
            "JPM": {"p": 305.0, "c": -1.9},
            "XOM": {"p": 160.0, "c": -1.3},
            "WMT": {"p": 124.0, "c": -1.4},
            "CAT": {"p": 540.0, "c": -3.1},
            "DIA": {"p": 496.0, "c": -1.6},
        }
        with open(live_path, "w", encoding="utf-8") as f:
            json.dump({"updated_et": "2026-12-10 10:17:00", "session": "REGULAR", "q": q_map}, f)

        eng = OnDemandCacheEngine(cache_dir=td)
        srv = create_zenoview_readonly_server(port=0, cache_dir=td, ondemand_engine=eng)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/macro_pulse", timeout=2.0) as resp:
                raw = resp.read().decode("utf-8")
                assert "secret_kol" not in raw
                doc = json.loads(raw)
                assert doc["available"] is True
                df_blk = doc["defensive_factor"]
                bs_blk = doc["broad_selloff"]
                assert df_blk["available"] is True
                assert df_blk["s2"] < df_blk["s1"] < 0 < df_blk["r1"] < df_blk["r2"]
                assert df_blk["score_pp"] > 3.0
                assert df_blk["severity"] == "danger"
                assert len(df_blk["sparkline"]) == 1
                assert bs_blk["level"] == "SEVERE"
                assert bs_blk["trad_down_count"] == 6
                assert bs_blk["trad_median_pct"] <= -1.2

            # 模拟盘中回撤 >= 0.35%p：live_quotes 更新 mtime 后自动刷新并识别拐头降级 warning
            time.sleep(0.05)
            q_map["VIXY"] = {"p": 20.0, "c": 1.0}
            q_map["SOXL"] = {"p": 34.5, "c": -2.5}
            with open(live_path, "w", encoding="utf-8") as f:
                json.dump({"updated_et": "2026-12-10 10:22:00", "session": "REGULAR", "q": q_map}, f)
            future_ts = time.time() + 2.0
            os.utime(live_path, (future_ts, future_ts))

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/macro_pulse", timeout=2.0) as resp2:
                doc2 = json.loads(resp2.read().decode("utf-8"))
                df2 = doc2["defensive_factor"]
                assert df2["day_high"] >= df_blk["score_pp"]
                assert df2["from_high_pp"] <= -0.35
                assert len(df2["sparkline"]) == 2
        finally:
            srv.shutdown()
            srv.server_close()


def _sample_unified_payload(score_pp: float, severity: str, selloff_level: str) -> dict:
    regime_map = {
        "danger": "RESISTANCE_ACCEL",
        "warning": "RESISTANCE_PULLBACK",
        "overheated": "SUPPORT_REBOUND",
        "neutral": "NEUTRAL",
    }
    return {
        "available": True,
        "source": "mock",
        "updated_at_et": "2026-12-10 11:45:00",
        "session_code": "REGULAR",
        "session_name": "常规盘中",
        "defensive_factor": {
            "available": True,
            "et_date": "2026-12-10",
            "session_code": "REGULAR",
            "score_pp": score_pp,
            "def_mean_pp": -0.3,
            "off_mean_pp": round(-0.3 - score_pp, 2),
            "s2": -5.0,
            "s1": -3.2,
            "r1": 3.2,
            "r2": 5.5,
            "vix_scale": 1.05,
            "day_high": max(score_pp, 4.1),
            "day_low": min(score_pp, 0.5),
            "from_high_pp": round(score_pp - max(score_pp, 4.1), 2),
            "from_low_pp": round(score_pp - min(score_pp, 0.5), 2),
            "regime": regime_map[severity],
            "direction": "pullback" if severity == "warning" else "up",
            "severity": severity,
            "action_hint": "Mock 风控提示",
            "def_components": [{"symbol": "VIXY", "pct": 7.5}, {"symbol": "TLT", "pct": 0.4}],
            "off_components": [{"symbol": "SOXL", "pct": -8.2}, {"symbol": "NVDA", "pct": -3.5}],
        },
        "broad_selloff": {
            "level": selloff_level,
            "trad_down_count": 7 if selloff_level in ("SEVERE", "RECOVERING") else 2,
            "trad_total": 7,
            "trad_median_pct": -1.72 if selloff_level in ("SEVERE", "RECOVERING") else 0.1,
            "tech_median_pct": -3.28 if selloff_level in ("SEVERE", "RECOVERING") else 0.3,
        },
    }


def test_defensive_push_dedupe_cooldown_and_selloff_breakthrough() -> None:
    import integrated_market_radar as radar

    with tempfile.TemporaryDirectory() as td:
        state_file = os.path.join(td, "def_push_state.json")
        df_alert = {"flight_score": 3.8, "def_mean_chg": -0.3, "off_mean_chg": -4.1}
        live_lkp = {
            "KO": {"pct_change": -1.2},
            "VIXY": {"pct_change": 7.5},
            "SOXL": {"pct_change": -8.2},
            "NVDA": {"pct_change": -3.5},
        }
        t0 = 1_796_920_000.0
        with patch.object(radar, "_DEFENSIVE_FLIGHT_PUSH_STATE", state_file), patch.object(
            radar, "_external_alerts_disabled", return_value=True
        ):
            # 1. 首次推送允许
            u1 = _sample_unified_payload(3.80, "danger", "NONE")
            assert radar.should_send_defensive_flight_alert(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0, unified_payload=u1
            ) is True
            radar.record_defensive_flight_sent(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0, unified_payload=u1
            )

            # 2. 同态 5 分钟内、幅度 < 0.50%p -> 被冷却拦截
            u2 = _sample_unified_payload(4.05, "danger", "NONE")
            assert radar.should_send_defensive_flight_alert(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0 + 300.0, unified_payload=u2
            ) is False

            # 3. 同态满 15 分钟且幅度 >= 0.50%p -> 放行
            u3 = _sample_unified_payload(4.35, "danger", "NONE")
            assert radar.should_send_defensive_flight_alert(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0 + 910.0, unified_payload=u3
            ) is True

            # 4. severity 切换（danger -> warning 遇阻降级），即使 60s & |Δ|=0.35 -> 0 冷却穿透
            u4 = _sample_unified_payload(3.45, "warning", "NONE")
            assert radar.should_send_defensive_flight_alert(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0 + 60.0, unified_payload=u4
            ) is True
            radar.record_defensive_flight_sent(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0 + 60.0, unified_payload=u4
            )

            # 5. broad_selloff 切入 SEVERE，即使 60s & |Δ|=0 -> 0 冷却穿透
            u5 = _sample_unified_payload(3.45, "warning", "SEVERE")
            assert radar.should_send_defensive_flight_alert(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0 + 120.0, unified_payload=u5
            ) is True
            radar.record_defensive_flight_sent(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0 + 120.0, unified_payload=u5
            )

            # 6. broad_selloff 从 SEVERE 降级为 RECOVERING -> 0 冷却穿透
            u6 = _sample_unified_payload(3.45, "warning", "RECOVERING")
            assert radar.should_send_defensive_flight_alert(
                df_alert, live_lkp, session_code="REGULAR", date_et="2026-12-10", now_ts=t0 + 180.0, unified_payload=u6
            ) is True

            # 7. 验证极简 Payload Embed 结构合法且 <= 4 行
            payload, ev = radar.build_defensive_flight_discord_payload(
                df_alert, live_lkp, session_code="REGULAR", unified_payload=u5
            )
            emb = payload["embeds"][0]
            parsed = discord.Embed.from_dict(emb)
            assert "防御因子" in parsed.title
            assert len(emb["description"].splitlines()) == 4
            assert ev["selloff_level"] == "SEVERE"


def test_defensive_push_webhook_isolation_mocked() -> None:
    import integrated_market_radar as radar

    df_alert = {"flight_score": 3.8, "def_mean_chg": -0.3, "off_mean_chg": -4.1}
    u_sev = _sample_unified_payload(3.8, "danger", "SEVERE")
    sent_urls = []

    class _FakeResp:
        status = 204
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=10):
        sent_urls.append(req.full_url)
        return _FakeResp()

    with patch.object(radar, "_SHARED_ALERTS", False), patch("urllib.request.urlopen", side_effect=fake_urlopen):
        # 1. 错误频道（买点/Claw 频道 ID）必须严格拦截
        wrong_ok = radar.send_discord_defensive_flight_alert(
            df_alert,
            webhook_url="https://discord.com/api/webhooks/1569762886996197499/fake",
            unified_payload=u_sev,
        )
        assert wrong_ok is False
        assert len(sent_urls) == 0

        # 2. 专属防御 Webhook Mock 发送成功（未发出真实网络请求）
        good_url = "https://discord.com/api/webhooks/999999999999999999/mock_def_token"
        good_ok = radar.send_discord_defensive_flight_alert(
            df_alert,
            webhook_url=good_url,
            unified_payload=u_sev,
        )
        assert good_ok is True
        assert sent_urls == [good_url]
