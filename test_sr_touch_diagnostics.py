#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit & Contract Tests for sr_touch_diagnostics.py & #观察大盘 Touch Quality Integration."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    from datetime import timezone, timedelta
    ET_TZ = timezone(timedelta(hours=-5))

PROJECT_DIR = os.path.abspath(os.path.dirname(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import corridor_band_sentinel as cbs
import shared_alert_state
import sr_touch_diagnostics as srtd


class _DummyResp:
    def __init__(self, status=204):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestSrTouchDiagnostics(unittest.TestCase):
    def test_cmf_6_zero_division_and_zero_vol_index_hiding(self):
        # 1) High == Low (flat doji / halted bar) -> CLV = 0.0, no ZeroDivisionError
        flat_bars = [{"High": 100.0, "Low": 100.0, "Close": 100.0, "Volume": 5000.0}] * 6
        self.assertEqual(srtd.compute_cmf_6(flat_bars, ticker="NVDA"), 0.0)

        # 2) sum(Vol) == 0 -> returns None (never fake 0%)
        zero_vol_bars = [{"High": 102.0, "Low": 98.0, "Close": 101.0, "Volume": 0.0}] * 6
        self.assertIsNone(srtd.compute_cmf_6(zero_vol_bars, ticker="NVDA"))

        # 3) Zero-volume indices (KOSPI, ^HSI, HSTECH) -> always None & is_zero_vol_index=True
        buy_bars = [{"High": 5410.0, "Low": 5390.0, "Close": 5408.0, "Volume": 1000.0}] * 6
        self.assertIsNone(srtd.compute_cmf_6(buy_bars, ticker="KOSPI"))
        self.assertIsNone(srtd.compute_cmf_6(buy_bars, ticker="^HSI"))
        d_k = srtd.diagnose_sr_touch("KOSPI", price=5400.0, s1=5166.0, cmf_6=50.0, price_unit="pts")
        self.assertIsNone(d_k["cmf_6"])
        self.assertTrue(d_k["is_zero_vol_index"])

        # 4) Normal strong buying bars -> positive CMF_6 (+80%)
        strong_buy = [{"High": 100.0, "Low": 90.0, "Close": 99.0, "Volume": 1000.0}] * 6
        self.assertEqual(srtd.compute_cmf_6(strong_buy, ticker="NVDA"), 80.0)

    def test_touch_states_sweep_reclaim_short_covering_absorption_breakdown_and_idle(self):
        # IDLE when far from S1/R1
        d_idle = srtd.diagnose_sr_touch("NVDA", price=140.0, s1=130.0, r1=150.0, vwap=139.0, rvol_5m=1.0, cmf_6=10.0)
        self.assertEqual(d_idle["touch_state"], "IDLE")
        self.assertEqual(d_idle["touch_label"], "")

        # ⚡ SWEEP_RECLAIM: 3-bar low pierced below S1=$42.00 into sweep zone ($41.64~$42.00), closed back at $42.10 with volume
        d_swp = srtd.diagnose_sr_touch(
            "SOXL", price=42.10, s1=42.00, r1=46.00, vwap=42.05,
            rvol_5m=1.45, is_5m_green=True, min_low_3bars_5m=41.78, cmf_6=35.0,
        )
        self.assertEqual(d_swp["touch_state"], "SWEEP_RECLAIM")
        self.assertIn("扫损放量收回", d_swp["touch_label"])
        self.assertEqual(d_swp["sweep_zone_high"], 42.00)
        self.assertAlmostEqual(d_swp["sweep_zone_low"], round(42.00 * (1 - 0.0085), 2))

        # 🟡 SHORT_COVERING: hovering near S1=$42.00 on weak volume (<1.1) below EMA9/VWAP
        d_sc = srtd.diagnose_sr_touch(
            "SOXL", price=42.15, s1=42.00, r1=46.00, vwap=42.50, ema9_5m=42.30,
            rvol_5m=0.85, is_5m_green=True, min_low_3bars_5m=42.02, cmf_6=-5.0,
        )
        self.assertEqual(d_sc["touch_state"], "SHORT_COVERING")
        self.assertIn("疑似空头回补", d_sc["touch_label"])

        # 🔥 TRUE_ABSORPTION: strong volume + green candle in upper half + positive CMF above S1 & VWAP
        d_abs = srtd.diagnose_sr_touch(
            "NVDA", price=135.30, s1=135.00, r1=145.00, vwap=135.10,
            rvol_5m=1.55, is_5m_green=True, close_pos_5m=0.80, min_low_3bars_5m=135.05, cmf_6=42.0,
        )
        self.assertEqual(d_abs["touch_state"], "TRUE_ABSORPTION")
        self.assertIn("真买盘承接", d_abs["touch_label"])

        # 🔴 BREAKDOWN_ACCEL: breaks below S1 on heavy volume & negative CMF
        d_brk = srtd.diagnose_sr_touch(
            "NVDA", price=134.50, s1=135.00, r1=145.00, vwap=136.00,
            rvol_5m=1.60, is_5m_green=False, close_pos_5m=0.15, cmf_6=-45.0,
        )
        self.assertEqual(d_brk["touch_state"], "BREAKDOWN_ACCEL")
        self.assertIn("放量破位加速", d_brk["touch_label"])

    def test_bull_and_inverse_3x_parent_index_mirror_sync(self):
        # SOXX is WEAK (CMF_6 = -35%):
        # - SOXL (bullish +1) claiming absorption -> MUST warn ⚠️ 母指数 SOXX 未同步
        # - SOXS (inverse -1) claiming sweep reclaim -> MUST confirm ✅ 母指数 SOXX 同步走弱
        diag_map = {
            "SOXX": srtd.diagnose_sr_touch("SOXX", price=140.0, s1=130.0, r1=140.2, rvol_5m=1.3, is_5m_green=False, cmf_6=-35.0),
            "SOXL": srtd.diagnose_sr_touch("SOXL", price=42.10, s1=42.00, vwap=42.0, rvol_5m=1.4, is_5m_green=True, close_pos_5m=0.8, cmf_6=30.0),
            "SOXS": srtd.diagnose_sr_touch("SOXS", price=44.10, s1=44.00, vwap=44.0, rvol_5m=1.4, is_5m_green=True, min_low_3bars_5m=43.80, cmf_6=32.0),
            "QQQ": srtd.diagnose_sr_touch("QQQ", price=665.0, s1=641.0, r1=676.0, cmf_6=28.0),
            "TQQQ": srtd.diagnose_sr_touch("TQQQ", price=52.10, s1=52.00, vwap=52.0, rvol_5m=1.4, is_5m_green=True, close_pos_5m=0.75, cmf_6=25.0),
            "SQQQ": srtd.diagnose_sr_touch("SQQQ", price=40.10, s1=40.00, vwap=40.0, rvol_5m=1.4, is_5m_green=True, close_pos_5m=0.75, cmf_6=25.0),
        }
        srtd.enrich_parent_index_sync(diag_map)

        self.assertFalse(diag_map["SOXL"]["parent_sync_ok"])
        self.assertIn("母指数 SOXX 未同步", diag_map["SOXL"]["parent_sync_text"])
        self.assertTrue(diag_map["SOXS"]["parent_sync_ok"])
        self.assertIn("母指数 SOXX 同步走弱 ✅", diag_map["SOXS"]["parent_sync_text"])

        self.assertTrue(diag_map["TQQQ"]["parent_sync_ok"])
        self.assertIn("母指数 QQQ 同步承接 ✅", diag_map["TQQQ"]["parent_sync_text"])
        self.assertFalse(diag_map["SQQQ"]["parent_sync_ok"])
        self.assertIn("母指数 QQQ 未同步走弱", diag_map["SQQQ"]["parent_sync_text"])

    def test_after_hours_thin_session_label(self):
        d_pm = srtd.diagnose_sr_touch(
            "SOXL", price=42.10, s1=42.00, session_code="POST_MARKET",
            ext_price=42.18, spread_bps=4.2,
        )
        self.assertIn("盘后参考(薄盘)", d_pm["after_hours_note"])
        self.assertIn("站稳S1", d_pm["after_hours_note"])
        self.assertIn("4bps", d_pm["after_hours_note"])

        d_on = srtd.diagnose_sr_touch(
            "NVDA", price=134.80, s1=135.00, session_code="OVERNIGHT",
            ext_price=134.60, spread_bps=35.0,
        )
        self.assertIn("夜盘参考(薄盘)", d_on["after_hours_note"])
        self.assertIn("暂破S1", d_on["after_hours_note"])
        self.assertIn("偏宽", d_on["after_hours_note"])

    def test_sentinel_core_stocks_touch_title_injection_and_60m_cooldown(self):
        self.assertEqual(cbs.SR_EVENT_COOLDOWN_SEC, 3600.0)
        for keep_tk in ("SPY", "QQQ", "SOXX", "SMH", "SOXL", "SOXS", "TQQQ", "SQQQ", "KOSPI", "SKHYNIX", "SAMSUNG", "XAUUSD", "BTC-USD"):
            self.assertIn(keep_tk, cbs.SR_WATCH_TICKERS)
        for removed_us_stock in ("NVDA", "TSM", "AVGO", "MU", "AMD", "TSLA", "COHR", "LITE", "APLD"):
            self.assertNotIn(removed_us_stock, cbs.SR_WATCH_TICKERS)
            self.assertNotIn(removed_us_stock, cbs.EXT_SR_WATCH_TICKERS)

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_shared = shared_alert_state.SHARED_FILE
            shared_alert_state.SHARED_FILE = os.path.join(tmpdir, "shared.json")
            state_file = os.path.join(tmpdir, "state.json")
            captured = []

            def _fake_open(req, timeout=10):
                captured.append(json.loads(req.data.decode("utf-8")))
                return _DummyResp(204)

            try:
                dt = datetime(2026, 12, 2, 11, 15, tzinfo=ET_TZ)
                sr = {"date_et": "2026-12-02", "anchors": {"SOXX": {"anchor_s1": 135.00, "anchor_r1": 145.00}}}
                diag = {
                    "SOXX": srtd.diagnose_sr_touch(
                        "SOXX", price=135.30, s1=135.00, r1=145.00, vwap=135.60, ema9_5m=135.50,
                        rvol_5m=0.80, is_5m_green=True, cmf_6=-8.0,
                    )
                }
                quotes = {
                    "SOXX": {"active_price": 135.30, "pct_change": -1.20, "vwap": 135.60},
                    "SOXL": {"active_price": 40.00, "pct_change": -3.60},
                    "SOXS": {"active_price": 44.00, "pct_change": 3.60},
                    "QQQ": {"active_price": 665.00, "pct_change": -0.60},
                }

                with patch.dict(
                    os.environ,
                    {"DISCORD_CORRIDOR_BAND_WEBHOOK_URL": "https://example.invalid/wh", "RADAR_DISABLE_EXTERNAL_ALERTS": ""},
                    clear=False,
                ), patch("urllib.request.urlopen", side_effect=_fake_open):
                    # 1st poll: SOXX approaches S1 with SHORT_COVERING -> title embeds · 疑似空头回补
                    r1 = cbs.dispatch_qqq_soxx_band_alerts(
                        None, macro_data=quotes, now_et=dt, session_code="REGULAR",
                        state_path=state_file, sr_anchors=sr, sr_touch_diag=diag,
                    )
                    self.assertEqual(len(r1["sr_sent"]), 1)
                    self.assertEqual(r1["sr_sent"][0]["ticker"], "SOXX")
                    self.assertIn("疑似空头回补", captured[0]["embeds"][0]["title"])
                    self.assertLessEqual(len(captured[0]["embeds"][0]["description"].splitlines()), 2)

                    # Move far away to re-arm near_armed, then return within 60 min -> MUST be blocked by 60-min cooldown!
                    quotes_far = dict(quotes, SOXX={"active_price": 138.00, "pct_change": 0.50, "vwap": 135.60})
                    cbs.dispatch_qqq_soxx_band_alerts(
                        None, macro_data=quotes_far, now_et=dt, session_code="REGULAR",
                        state_path=state_file, sr_anchors=sr, sr_touch_diag={},
                    )
                    r2 = cbs.dispatch_qqq_soxx_band_alerts(
                        None, macro_data=quotes, now_et=dt, session_code="REGULAR",
                        state_path=state_file, sr_anchors=sr, sr_touch_diag=diag,
                    )
                    self.assertEqual(len(r2["sr_sent"]), 0)

                    # Late after-hours (>18:30 ET) & OVERNIGHT -> MUST NOT fire any US popup!
                    r_ah_late = cbs.dispatch_qqq_soxx_band_alerts(
                        None, macro_data=quotes, now_et=datetime(2026, 12, 2, 19, 0, tzinfo=ET_TZ),
                        session_code="POST_MARKET", state_path=state_file, sr_anchors=sr, sr_touch_diag=diag,
                    )
                    self.assertEqual(len(r_ah_late["sr_sent"]), 0)
                    r_ov = cbs.dispatch_qqq_soxx_band_alerts(
                        None, macro_data=quotes, now_et=datetime(2026, 12, 2, 21, 0, tzinfo=ET_TZ),
                        session_code="OVERNIGHT", state_path=state_file, sr_anchors=sr, sr_touch_diag=diag,
                    )
                    self.assertEqual(len(r_ov["sr_sent"]), 0)
            finally:
                shared_alert_state.SHARED_FILE = orig_shared

    def test_inverse_etf_buy_tile_shows_support_entry_on_dip_and_take_profit_on_climax(self):
        import create_futu_terminal as cft
        html = cft.build_futu_terminal_html(
            stocks_data=[{
                "ticker": "NVDA", "name": "英伟达", "last": 150.0, "pct_change": 1.0,
                "ma50": 145.0, "bias": 3.4, "atr": 4.0, "rsi": 55.0, "vol_ratio": 1.0,
                "signal": "观望", "category": "芯片与半导体",
            }],
            macro_data={
                "SOXS": {
                    "ticker": "SOXS", "name": "3倍做空半导体", "last": 41.16, "pct_change": -7.81,
                    "ma50": 47.25, "bias": -12.9, "atr": 2.1, "rsi": 38.0, "vol_ratio": 1.2,
                    "signal": "⚪ 跌破EMA5(清仓对冲盘)", "is_inverse_hedge": True, "is_take_profit": True,
                    "optimal_limit": 41.00, "entry_stop_loss": 38.55, "s1": 42.31, "s2": 38.93,
                },
                "SQQQ": {
                    "ticker": "SQQQ", "name": "3倍做空纳指", "last": 42.08, "pct_change": -1.13,
                    "ma50": 40.10, "bias": 4.9, "atr": 1.4, "rsi": 49.0, "vol_ratio": 1.0,
                    "signal": "⚪ 跌破EMA5(清仓对冲盘)", "is_inverse_hedge": True, "is_take_profit": True,
                    "optimal_limit": 42.01, "entry_stop_loss": 39.50, "s1": 42.00, "s2": 39.94,
                },
            },
            weather_info={"weather": "阴天", "tactics": "防守为主"},
            update_time_str="2026-12-03 10:47:00",
            sync_side_effects=False,
        )
        # 确保不再在大跌/回踩时笼统显示“逢高减仓”，而是明确分出 S2/S1 对冲低吸参考价 vs 冲高极值止盈
        self.assertNotIn('buyShown = isTakeProfit ? "逢高减仓"', html)
        self.assertIn("S2对冲低吸", html)
        self.assertIn("S1对冲低吸", html)
        self.assertIn('buyShown = "逢高止盈"', html)
        self.assertIn("isClimaxUp", html)

    def test_krx_and_24h_sr_anchors_roll_by_local_trading_date_not_et(self):
        import sr_anchor_engine as sre
        from datetime import timezone
        # 2026-12-04 09:15 KST == 2026-12-04 00:15 UTC == 2026-12-03 19:15 ET
        now_utc = datetime(2026, 12, 4, 0, 15, tzinfo=timezone.utc)
        self.assertEqual(sre.resolve_ticker_trading_date("KOSPI", "2026-12-03", now_utc=now_utc), "2026-12-04")
        self.assertEqual(sre.resolve_ticker_trading_date("SKHYNIX", "2026-12-03", now_utc=now_utc), "2026-12-04")
        self.assertEqual(sre.resolve_ticker_trading_date("SAMSUNG", "2026-12-03", now_utc=now_utc), "2026-12-04")
        self.assertEqual(sre.resolve_ticker_trading_date("BTC-USD", "2026-12-03", now_utc=now_utc), "2026-12-04")
        self.assertEqual(sre.resolve_ticker_trading_date("NVDA", "2026-12-03", now_utc=now_utc), "2026-12-03")

        with tempfile.TemporaryDirectory() as tmpdir:
            ap = os.path.join(tmpdir, "daily_sr_anchors.json")
            # 1) 先写入 2026-12-03 旧锚点（2026-12-03 10:00 UTC == 19:00 KST，美东/韩国同属 12-03）
            day1_utc = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
            res1 = sre.update_daily_sr_anchors_batch(
                [
                    {"ticker": "KOSPI", "prev_close": 5284.58, "atr_pct": 2.2},
                    {"ticker": "NVDA", "prev_close": 150.0, "atr_pct": 3.0},
                ],
                date_et="2026-12-03",
                anchors_path=ap,
                use_market_local_date=True,
                now_utc=day1_utc,
            )
            old_kospi_r2 = res1["KOSPI"]["anchor_r2"]
            old_nvda_r1 = res1["NVDA"]["anchor_r1"]

            # 2) 次日韩国开盘 2026-12-04 09:15 KST（美东仍是 2026-12-03）：
            #    KOSPI 必须自动跨日重算（锚定新昨收 5518.27），而 NVDA 仍锁定 2026-12-03 原锚点不漂移！
            res2 = sre.update_daily_sr_anchors_batch(
                [
                    {"ticker": "KOSPI", "prev_close": 5518.27, "atr_pct": 2.2},
                    {"ticker": "NVDA", "prev_close": 155.0, "atr_pct": 3.0},
                ],
                date_et="2026-12-03",
                anchors_path=ap,
                use_market_local_date=True,
                now_utc=now_utc,
            )
            self.assertEqual(res2["KOSPI"]["date_et"], "2026-12-04")
            self.assertAlmostEqual(res2["KOSPI"]["prev_close"], 5518.27, places=2)
            self.assertGreater(res2["KOSPI"]["anchor_r1"], 5518.27)
            self.assertGreater(res2["KOSPI"]["anchor_r2"], old_kospi_r2)
            self.assertEqual(res2["NVDA"]["date_et"], "2026-12-03")
            self.assertEqual(res2["NVDA"]["anchor_r1"], old_nvda_r1)

    def test_rapid_rally_near_5d_support_prevents_overly_low_s1(self):
        import pandas as pd
        import sr_anchor_engine as sre
        # 复现 KOSPI 实盘急涨场景：5 日内从 4711 垂直拉升至 5518.27，EMA20 滞后在 ~5183 (-6.1%)
        bars = [
            ("2026-11-16", 5305.40, 5327.99, 5069.83, 5100.50),
            ("2026-11-17", 5008.09, 5084.06, 4957.00, 4968.48),
            ("2026-11-18", 5098.82, 5133.14, 4943.17, 5067.44),
            ("2026-11-19", 5090.04, 5137.89, 4963.61, 5137.89),
            ("2026-11-20", 4928.51, 4971.31, 4831.69, 4869.96),
            ("2026-11-23", 4734.90, 4759.88, 4586.80, 4708.54),
            ("2026-11-24", 4880.16, 5065.74, 4880.16, 5006.03),
            ("2026-11-25", 4809.00, 4823.36, 4672.55, 4697.51),
            ("2026-11-26", 4745.10, 4817.77, 4704.65, 4711.21),
            ("2026-11-27", 4728.80, 4922.94, 4682.43, 4915.68),
            ("2026-11-30", 5012.87, 5221.17, 5012.87, 5221.17),
            ("2026-12-01", 5275.40, 5393.06, 5220.55, 5284.58),
            ("2026-12-02", 5383.17, 5461.10, 5307.91, 5348.86),
            ("2026-12-03", 5355.54, 5548.02, 5351.82, 5518.27),
        ]
        df = pd.DataFrame(
            [{"Open": o, "High": h, "Low": l, "Close": c, "Volume": 1e6} for _, o, h, l, c in bars],
            index=pd.to_datetime([d for d, *_ in bars]),
        )
        calc = sre.compute_static_sr_levels_with_sources(
            ticker="KOSPI",
            ref_price=5518.27,
            atr_pct=2.5,
            df_history=df,
        )
        # S1 必须补位至近端真实支撑（如昨日低点 5351.82 / EMA5 ~5350），不再落后 >5% 掉在 5183
        self.assertGreaterEqual(calc["anchor_s1"], 5300.0)
        self.assertLess(calc["anchor_s1"], 5518.27)
        self.assertEqual(calc["s1_source"], sre.SOURCE_REAL_CHIPS)
        self.assertLess(calc["anchor_s2"], calc["anchor_s1"])

    def test_sweep_zone_auto_switch_s1_to_s2_and_never_floats_with_price(self):
        # 复现 COHR 夜盘场景：夜盘跌穿 S1=$265.00 到 $257.70，必须自动切档到 S2=$245.90，绝不滞留失效旧 S1
        d1 = srtd.diagnose_sr_touch(
            "COHR", price=257.70, s1=265.00, s2=245.90, r1=272.42,
            session_code="OVERNIGHT", ext_price=257.70,
        )
        self.assertEqual(d1["sweep_anchor_key"], "S2")
        self.assertEqual(d1["sweep_anchor_px"], 245.90)
        self.assertEqual(d1["sweep_zone_high"], 245.90)
        self.assertEqual(d1["sweep_zone_low"], round(245.90 * (1.0 - 0.0055), 2))
        self.assertEqual(d1["sweep_width_mode"], "FIXED")
        self.assertFalse(d1["in_sweep_zone"])

        # 红线检验：现价从 $257.70 波动到 $251.00 时，猎杀区绝对不能跟着现价浮动
        d2 = srtd.diagnose_sr_touch(
            "COHR", price=251.00, s1=265.00, s2=245.90, r1=272.42,
            session_code="OVERNIGHT", ext_price=251.00,
        )
        self.assertEqual(d2["sweep_anchor_key"], "S2")
        self.assertEqual(d2["sweep_zone_low"], d1["sweep_zone_low"])
        self.assertEqual(d2["sweep_zone_high"], d1["sweep_zone_high"])

        # 现价扎进 S2 猎杀区 [$244.55, $245.90] 时，标记 in_sweep_zone=True
        d3 = srtd.diagnose_sr_touch(
            "COHR", price=245.10, s1=265.00, s2=245.90, r1=272.42,
            session_code="OVERNIGHT", ext_price=245.10,
        )
        self.assertEqual(d3["sweep_anchor_key"], "S2")
        self.assertTrue(d3["in_sweep_zone"])

    def test_sweep_zone_v58_microstructure_levels_orl_pml_pdl(self):
        # 常规盘中：现价 $264.00，下方依次有 ORL=$262.00, PML=$260.00, S1=$258.00, PDL=$255.00, S2=$245.90
        d_orl = srtd.diagnose_sr_touch(
            "COHR", price=264.00, s1=258.00, s2=245.90,
            orl=262.00, pml=260.00, pdl=255.00, session_code="REGULAR",
        )
        self.assertEqual(d_orl["sweep_anchor_key"], "ORL")
        self.assertEqual(d_orl["sweep_zone_high"], 262.00)
        self.assertFalse(d_orl["in_sweep_zone"])

        # 跌进 ORL 猎杀区 ($260.56~$262.00) -> 保持 ORL 且 in_sweep_zone=True
        d_orl_in = srtd.diagnose_sr_touch(
            "COHR", price=261.20, s1=258.00, s2=245.90,
            orl=262.00, pml=260.00, pdl=255.00, session_code="REGULAR",
        )
        self.assertEqual(d_orl_in["sweep_anchor_key"], "ORL")
        self.assertTrue(d_orl_in["in_sweep_zone"])

        # 彻底跌穿 ORL 猎杀区并进入 PML 猎杀区 ($258.57~$260.00) -> 自动切档到 PML
        d_pml_in = srtd.diagnose_sr_touch(
            "COHR", price=259.20, s1=258.00, s2=245.90,
            orl=262.00, pml=260.00, pdl=255.00, session_code="REGULAR",
        )
        self.assertEqual(d_pml_in["sweep_anchor_key"], "PML")
        self.assertTrue(d_pml_in["in_sweep_zone"])

        # 盘前阶段不纳入 ORL，但自动纳入 PML
        d_pre = srtd.diagnose_sr_touch(
            "COHR", price=264.00, s1=258.00, s2=245.90,
            orl=262.00, pml=260.00, pdl=255.00, session_code="PRE_MARKET",
        )
        self.assertEqual(d_pre["sweep_anchor_key"], "PML")
        self.assertEqual(d_pre["sweep_width_mode"], "FIXED")

    def test_sweep_zone_adaptive_5m_atr_width_and_guardrails(self):
        # 1) compute_atr_5m_pct 计算及零量指数护栏（返回小数比例，如 0.02 表示 2.0%）
        bars = [{"High": 101.0, "Low": 99.0, "Close": 100.0}] * 15
        atr_pct = srtd.compute_atr_5m_pct(bars, lookback=14, ticker="NVDA")
        self.assertAlmostEqual(atr_pct, 0.02, places=4)
        self.assertIsNone(srtd.compute_atr_5m_pct(bars, lookback=14, ticker="KOSPI"))

        # 2) REGULAR 盘中按 0.8 * atr_5m_pct 动态缩放（NVDA: 0.8 * 0.010 = 0.0080）
        d_atr = srtd.diagnose_sr_touch(
            "NVDA", price=102.0, s1=100.0, session_code="REGULAR", atr_5m_pct=0.010,
        )
        self.assertEqual(d_atr["sweep_width_mode"], "ATR5M")
        self.assertAlmostEqual(d_atr["sweep_zone_low"], 99.20, places=2)

        # 3) 上下限钳位：高波动上限 (SPY 0.65% / NVDA 1.10% / SOXL 1.60%)，低波动下限 (0.25% / 0.35% / 0.60%)
        self.assertAlmostEqual(srtd.compute_sweep_zone(100.0, "SPY", atr_5m_pct=0.05, session_code="REGULAR")[0], 99.35, places=2)
        self.assertAlmostEqual(srtd.compute_sweep_zone(100.0, "NVDA", atr_5m_pct=0.05, session_code="REGULAR")[0], 98.90, places=2)
        self.assertAlmostEqual(srtd.compute_sweep_zone(100.0, "SOXL", atr_5m_pct=0.05, session_code="REGULAR")[0], 98.40, places=2)
        self.assertAlmostEqual(srtd.compute_sweep_zone(100.0, "SPY", atr_5m_pct=0.0005, session_code="REGULAR")[0], 99.75, places=2)
        self.assertAlmostEqual(srtd.compute_sweep_zone(100.0, "NVDA", atr_5m_pct=0.0005, session_code="REGULAR")[0], 99.65, places=2)
        self.assertAlmostEqual(srtd.compute_sweep_zone(100.0, "SOXL", atr_5m_pct=0.0005, session_code="REGULAR")[0], 99.40, places=2)

        # 4) 护栏一：盘前/盘后/夜盘薄盘强制退回 FIXED 静态档
        for thin_sess in ("PRE_MARKET", "POST_MARKET", "OVERNIGHT"):
            d_thin = srtd.diagnose_sr_touch(
                "NVDA", price=102.0, s1=100.0, session_code=thin_sess, atr_5m_pct=0.010,
            )
            self.assertEqual(d_thin["sweep_width_mode"], "FIXED")
            self.assertAlmostEqual(d_thin["sweep_zone_low"], 99.45, places=2)

        # 5) 护栏二：零量指数（KOSPI）即便 REGULAR 传入 atr_5m_pct 也强制退回 FIXED 固定档（0.55%）
        d_kospi = srtd.diagnose_sr_touch(
            "KOSPI", price=5500.0, s1=5371.80, session_code="REGULAR", atr_5m_pct=0.012, price_unit="pts",
        )
        self.assertEqual(d_kospi["sweep_width_mode"], "FIXED")
        self.assertAlmostEqual(d_kospi["sweep_zone_low"], round(5371.80 * (1.0 - 0.0055), 2), places=2)

    def test_frontend_html_contains_live_10s_sweep_zone_highlight(self):
        import create_futu_terminal as cft
        cohr_diag = srtd.diagnose_sr_touch(
            "COHR", price=257.70, s1=265.00, s2=245.90, session_code="OVERNIGHT", ext_price=257.70
        )
        html = cft.build_futu_terminal_html(
            stocks_data=[{
                "ticker": "COHR", "name": "Coherent", "last": 270.04, "ext_price": 257.70,
                "ext_label": "夜盘", "pct_change": 3.61, "ma50": 235.0, "bias": 14.9,
                "atr": 12.0, "rsi": 60.0, "vol_ratio": 0.9, "signal": "观望", "category": "光通信",
                "sr_touch_diag": cohr_diag,
            }],
            macro_data={},
            weather_info={"weather": "暴雨空仓", "tactics": "防守"},
            update_time_str="2026-12-04 12:15:00",
            sync_side_effects=False,
        )
        self.assertIn("function renderSrTouchMicroLine(", html)
        self.assertIn("正在猎杀区内", html)
        self.assertIn('"sweep_anchor_key": "S2"', html)
        self.assertIn('"sweep_width_mode": "FIXED"', html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
