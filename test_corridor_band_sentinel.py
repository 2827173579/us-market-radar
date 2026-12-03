#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit & Contract Tests for corridor_band_sentinel.py (QQQ & SOXX Blue Band Bot)."""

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


class _DummyResp:
    def __init__(self, status=204):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestCorridorBandSentinel(unittest.TestCase):
    WH_URL = "https://example.invalid/webhook/band"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_shared = shared_alert_state.SHARED_FILE
        shared_alert_state.SHARED_FILE = os.path.join(self._tmp.name, "shared_alert_dedupe.json")
        self.state_file = os.path.join(self._tmp.name, "band_state.json")
        self.env_patch = patch.dict(
            os.environ,
            {
                "DISCORD_CORRIDOR_BAND_WEBHOOK_URL": self.WH_URL,
                "DISCORD_CLAW_WEBHOOK_URL": self.WH_URL,
                "RADAR_DISABLE_EXTERNAL_ALERTS": "",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        shared_alert_state.SHARED_FILE = self._orig_shared
        self._tmp.cleanup()

    def _capture_posts(self):
        captured = []

        def _fake_open(req, timeout=10):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _DummyResp(204)

        return captured, _fake_open

    def _make_forecasts(self, qqq_px, soxx_px, prev_qqq=664.0, prev_soxx=140.0):
        # slot 3=09:45, slot 4=09:50
        slots = ["09:30", "09:35", "09:40", "09:45", "09:50"]
        return {
            "forecast_date": "2026-12-02",
            "time_slots": slots,
            "by_ticker": {
                "QQQ": {
                    "ticker": "QQQ",
                    "forecast_date": "2026-12-02",
                    "status": "ok",
                    "latest_slot": 4,
                    "p25_prices": [660.0, 660.0, 660.0, 660.0, 660.0],
                    "p50_prices": [664.0, 664.0, 664.0, 664.0, 664.0],
                    "p75_prices": [668.0, 668.0, 668.0, 668.0, 668.0],
                    "actual_prices": [664.0, 664.0, 664.0, prev_qqq, qqq_px],
                    "divergence": {"latest_slot": 4, "latest_time": "09:50", "actual_price": qqq_px},
                },
                "SOXX": {
                    "ticker": "SOXX",
                    "forecast_date": "2026-12-02",
                    "status": "ok",
                    "latest_slot": 4,
                    "p25_prices": [136.0, 136.0, 136.0, 136.0, 136.0],
                    "p50_prices": [140.0, 140.0, 140.0, 140.0, 140.0],
                    "p75_prices": [143.0, 143.0, 143.0, 143.0, 143.0],
                    "actual_prices": [140.0, 140.0, 140.0, prev_soxx, soxx_px],
                    "divergence": {"latest_slot": 4, "latest_time": "09:50", "actual_price": soxx_px},
                },
            },
        }

    def test_four_band_crossings_and_linked_etfs(self):
        captured, fake_open = self._capture_posts()
        quotes = {
            "TQQQ": {"active_price": 53.20, "pct_change": 2.40},
            "SQQQ": {"active_price": 41.10, "pct_change": -2.35},
            "SOXL": {"active_price": 44.50, "pct_change": 3.10},
            "SOXS": {"active_price": 41.80, "pct_change": -3.05},
        }
        dt = datetime(2026, 12, 2, 10, 30, tzinfo=ET_TZ)

        with patch("urllib.request.urlopen", side_effect=fake_open):
            # Step 1: QQQ breaks ABOVE P75 (668 -> 669), SOXX breaks BELOW P25 (136 -> 135)
            f1 = self._make_forecasts(qqq_px=669.0, soxx_px=135.0)
            r1 = cbs.dispatch_qqq_soxx_band_alerts(
                f1, macro_data=quotes, now_et=dt, session_code="REGULAR", state_path=self.state_file
            )
            self.assertEqual(len(r1["sent"]), 2)
            self.assertEqual(r1["sent"][0]["event"], "BREAK_ABOVE_UPPER")
            self.assertEqual(r1["sent"][1]["event"], "BREAK_BELOW_LOWER")

            # Step 2: Tiny edge jitter inside hysteresis (<0.05%) must NOT fire reverse alerts
            f2 = self._make_forecasts(qqq_px=667.90, soxx_px=136.02)
            r2 = cbs.dispatch_qqq_soxx_band_alerts(
                f2, macro_data=quotes, now_et=dt, session_code="REGULAR", state_path=self.state_file
            )
            self.assertEqual(len(r2["sent"]), 0)

            # Step 3: QQQ falls back inside >0.05% (667.0 -> 砸破上沿), SOXX reclaims >0.05% (136.5 -> 突破下沿)
            f3 = self._make_forecasts(qqq_px=667.0, soxx_px=136.5)
            r3 = cbs.dispatch_qqq_soxx_band_alerts(
                f3, macro_data=quotes, now_et=dt, session_code="REGULAR", state_path=self.state_file
            )
            self.assertEqual(len(r3["sent"]), 2)
            self.assertEqual(r3["sent"][0]["event"], "FALL_BELOW_UPPER")
            self.assertEqual(r3["sent"][1]["event"], "RECLAIM_ABOVE_LOWER")

        titles = [p["embeds"][0]["title"] for p in captured]
        descs = [p["embeds"][0]["description"] for p in captured]
        self.assertTrue(any("【QQQ】突破蓝色波动带上沿" in t for t in titles))
        self.assertTrue(any("【SOXX】砸破蓝色波动带下沿" in t for t in titles))
        self.assertTrue(any("【QQQ】砸破蓝色波动带上沿" in t for t in titles))
        self.assertTrue(any("【SOXX】突破蓝色波动带下沿" in t for t in titles))
        self.assertIn("TQQQ", descs[0])
        self.assertIn("SQQQ", descs[0])
        self.assertIn("SOXL", descs[1])
        self.assertIn("SOXS", descs[1])
        self.assertEqual(captured[0]["username"], "小豆泥·蓝色波动带哨兵")

    def test_time_gate_and_dry_run_guard(self):
        captured, fake_open = self._capture_posts()
        f1 = self._make_forecasts(qqq_px=669.0, soxx_px=135.0)
        dt_pre = datetime(2026, 12, 2, 9, 40, tzinfo=ET_TZ)
        dt_wknd = datetime(2026, 12, 5, 11, 0, tzinfo=ET_TZ)
        dt_reg = datetime(2026, 12, 2, 10, 30, tzinfo=ET_TZ)

        with patch("urllib.request.urlopen", side_effect=fake_open):
            r_pre = cbs.dispatch_qqq_soxx_band_alerts(f1, now_et=dt_pre, session_code="REGULAR", state_path=self.state_file)
            r_wknd = cbs.dispatch_qqq_soxx_band_alerts(f1, now_et=dt_wknd, session_code="WEEKEND", state_path=self.state_file)
            self.assertEqual(r_pre["blocked_reason"], "OUTSIDE_0945_1550_ET")
            self.assertEqual(r_wknd["blocked_reason"], "WEEKEND")

            with patch.dict(os.environ, {"RADAR_DISABLE_EXTERNAL_ALERTS": "1"}, clear=False):
                r_dry = cbs.dispatch_qqq_soxx_band_alerts(f1, now_et=dt_reg, session_code="REGULAR", state_path=self.state_file)
                self.assertEqual(len(r_dry["sent"]), 0)
        self.assertEqual(len(captured), 0)

    def test_chatroom_bot_api_routing_default(self):
        captured = []

        def _fake_open(req, timeout=10):
            captured.append({
                "url": req.full_url,
                "auth": req.get_header("Authorization"),
                "payload": json.loads(req.data.decode("utf-8")),
            })
            return _DummyResp(200)

        f1 = self._make_forecasts(qqq_px=669.5, soxx_px=140.0)
        dt = datetime(2026, 12, 2, 10, 30, tzinfo=ET_TZ)
        with patch.dict(
            os.environ,
            {
                "DISCORD_CORRIDOR_BAND_WEBHOOK_URL": "",
                "DISCORD_CORRIDOR_WEBHOOK_URL": "",
                "DISCORD_BOT_TOKEN": "test_bot_tok_123",
                "DISCORD_CORRIDOR_BAND_CHANNEL_ID": "",
                "RADAR_DISABLE_EXTERNAL_ALERTS": "",
            },
            clear=False,
        ), patch("urllib.request.urlopen", side_effect=_fake_open):
            res = cbs.dispatch_qqq_soxx_band_alerts(f1, now_et=dt, session_code="REGULAR", state_path=self.state_file)

        self.assertEqual(len(res["sent"]), 1)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["url"], "https://discord.com/api/v10/channels/1569503977027014749/messages")
        self.assertEqual(captured[0]["auth"], "Bot test_bot_tok_123")
        self.assertIn("【QQQ】突破蓝色波动带上沿", captured[0]["payload"]["embeds"][0]["title"])

    def _make_sr_anchors(self):
        return {
            "date_et": "2026-12-02",
            "anchors": {
                "QQQ": {
                    "anchor_s2": 625.71,
                    "anchor_s1": 641.70,
                    "anchor_r1": 663.52,
                    "anchor_r2": 676.49,
                    "s2_source": "ATR_ESTIMATE",
                    "s1_source": "ATR_ESTIMATE",
                    "r1_source": "REAL_CHIPS",
                    "r2_source": "REAL_CHIPS",
                },
                "SOXX": {
                    "anchor_s2": 122.85,
                    "anchor_s1": 130.00,
                    "anchor_r1": 139.77,
                    "anchor_r2": 146.20,
                    "s2_source": "ATR_ESTIMATE",
                    "s1_source": "REAL_CHIPS",
                    "r1_source": "REAL_CHIPS",
                    "r2_source": "REAL_CHIPS",
                },
            },
        }

    def test_sr_near_and_two_poll_confirmed_breakout_breakdown(self):
        captured, fake_open = self._capture_posts()
        sr = self._make_sr_anchors()
        dt = datetime(2026, 12, 2, 11, 0, tzinfo=ET_TZ)

        def _quotes(qqq_px, soxx_px):
            return {
                "QQQ": {"active_price": qqq_px, "pct_change": 0.85, "vwap": 662.10},
                "SOXX": {"active_price": soxx_px, "pct_change": -1.20, "vwap": 132.50},
                "TQQQ": {"active_price": 54.00, "pct_change": 2.50},
                "SQQQ": {"active_price": 40.50, "pct_change": -2.45},
                "SOXL": {"active_price": 42.10, "pct_change": -3.60},
                "SOXS": {"active_price": 44.80, "pct_change": 3.55},
            }

        with patch("urllib.request.urlopen", side_effect=fake_open):
            # Poll 1 (baseline init): QQQ=655 (between S1=641.70 & R1=663.52), SOXX=133 (between S1=130 & R1=139.77)
            r0 = cbs.dispatch_qqq_soxx_band_alerts(
                None, macro_data=_quotes(655.0, 133.0), now_et=dt, session_code="REGULAR",
                state_path=self.state_file, sr_anchors=sr,
            )
            self.assertEqual(len(r0["sr_sent"]), 0)

            # Poll 2: QQQ approaches R1 (662.0 vs 663.52 = -0.23% <= 0.35%); SOXX approaches S1 (130.50 vs 130.00 = +0.38% <= 0.50%)
            r1 = cbs.dispatch_qqq_soxx_band_alerts(
                None, macro_data=_quotes(662.0, 130.50), now_et=dt, session_code="REGULAR",
                state_path=self.state_file, sr_anchors=sr,
            )
            self.assertEqual(len(r1["sr_sent"]), 2)
            self.assertEqual(r1["sr_sent"][0]["event"], "NEAR_RESISTANCE")
            self.assertEqual(r1["sr_sent"][1]["event"], "NEAR_SUPPORT")

            # Poll 3: Still hovering near R1 / S1 -> must NOT spam again while near_armed is False
            r2 = cbs.dispatch_qqq_soxx_band_alerts(
                None, macro_data=_quotes(662.5, 130.40), now_et=dt, session_code="REGULAR",
                state_path=self.state_file, sr_anchors=sr,
            )
            self.assertEqual(len(r2["sr_sent"]), 0)

            # Poll 4: 1st poll tiny poke beyond R1 (664.0, +0.07% < 0.25%) & below S1 (129.80, -0.15% < 0.35%) -> wait for 2nd poll
            r3 = cbs.dispatch_qqq_soxx_band_alerts(
                None, macro_data=_quotes(664.0, 129.80), now_et=dt, session_code="REGULAR",
                state_path=self.state_file, sr_anchors=sr,
            )
            self.assertEqual(len(r3["sr_sent"]), 0)

            # Poll 5: 2nd consecutive poll holds above R1 (664.20) & below S1 (129.75) -> CONFIRMED!
            r4 = cbs.dispatch_qqq_soxx_band_alerts(
                None, macro_data=_quotes(664.20, 129.75), now_et=dt, session_code="REGULAR",
                state_path=self.state_file, sr_anchors=sr,
            )
            self.assertEqual(len(r4["sr_sent"]), 2)
            self.assertEqual(r4["sr_sent"][0]["event"], "CONFIRMED_BREAK_RESISTANCE")
            self.assertEqual(r4["sr_sent"][1]["event"], "CONFIRMED_BREAK_SUPPORT")

        titles = [p["embeds"][0]["title"] for p in captured]
        descs = [p["embeds"][0]["description"] for p in captured]
        self.assertTrue(any("【QQQ】接近阻力位" in t and "一级阻力 R1" in t for t in titles))
        self.assertTrue(any("【SOXX】接近支撑带" in t and "一级支撑 S1" in t for t in titles))
        self.assertTrue(any("【QQQ】确认冲破阻力位" in t and "一级阻力 R1" in t for t in titles))
        self.assertTrue(any("【SOXX】确认砸破支撑带" in t and "一级支撑 S1" in t for t in titles))
        self.assertIn("VWAP", descs[0])
        self.assertIn("TQQQ", descs[0])
        self.assertIn("SOXL", descs[1])

    def test_sr_gap_over_old_r1_flipped_support_and_strong_breakdown(self):
        captured, fake_open = self._capture_posts()
        sr = self._make_sr_anchors()
        dt = datetime(2026, 12, 2, 11, 5, tzinfo=ET_TZ)

        with patch("urllib.request.urlopen", side_effect=fake_open):
            # Poll 1: QQQ already gapped above R1=663.52 at 668.00 -> must NOT emit bogus CONFIRMED_BREAK_RESISTANCE
            r0 = cbs.dispatch_qqq_soxx_band_alerts(
                None,
                macro_data={"QQQ": {"active_price": 668.00, "pct_change": 1.50, "vwap": 666.00}},
                now_et=dt, session_code="REGULAR", state_path=self.state_file, sr_anchors=sr,
                tickers=("QQQ",),
            )
            self.assertEqual(len(r0["sr_sent"]), 0)

            # Poll 2: Pullback to 665.00 (+0.22% above 旧R1 663.52) -> NEAR_SUPPORT on 旧R1 互换支撑
            r1 = cbs.dispatch_qqq_soxx_band_alerts(
                None,
                macro_data={"QQQ": {"active_price": 665.00, "pct_change": 1.04, "vwap": 666.00}},
                now_et=dt, session_code="REGULAR", state_path=self.state_file, sr_anchors=sr,
                tickers=("QQQ",),
            )
            self.assertEqual(len(r1["sr_sent"]), 1)
            self.assertEqual(r1["sr_sent"][0]["event"], "NEAR_SUPPORT")
            self.assertIn("旧R1", r1["sr_sent"][0]["level_name"])

            # Poll 3: Strong breakdown below 旧R1 by -0.35% (661.20) -> immediate CONFIRMED_BREAK_SUPPORT
            r2 = cbs.dispatch_qqq_soxx_band_alerts(
                None,
                macro_data={"QQQ": {"active_price": 661.20, "pct_change": 0.46, "vwap": 665.00}},
                now_et=dt, session_code="REGULAR", state_path=self.state_file, sr_anchors=sr,
                tickers=("QQQ",),
            )
            self.assertEqual(len(r2["sr_sent"]), 1)
            self.assertEqual(r2["sr_sent"][0]["event"], "CONFIRMED_BREAK_SUPPORT")
            self.assertIn("旧R1", r2["sr_sent"][0]["level_name"])

        self.assertIn("旧R1 互换支撑", captured[0]["embeds"][0]["title"])
        self.assertIn("确认砸破支撑带", captured[1]["embeds"][0]["title"])

    def test_linked_3x_tactical_panel_with_vwap_and_sr_levels(self):
        sr = self._make_sr_anchors()
        sr["anchors"]["TQQQ"] = {"anchor_s2": 48.0, "anchor_s1": 51.20, "anchor_r1": 55.80, "anchor_r2": 60.0}
        sr["anchors"]["SQQQ"] = {"anchor_s2": 36.0, "anchor_s1": 38.50, "anchor_r1": 42.80, "anchor_r2": 46.0}
        quotes = {
            "TQQQ": {"active_price": 54.10, "pct_change": 2.50, "vwap": 53.60},
            "SQQQ": {"active_price": 40.50, "pct_change": -2.45, "vwap": 41.05},
        }
        panel = cbs._build_linked_etf_line("QQQ", quotes, sr_anchors=sr)
        self.assertIn("关联 3X 杠杆战术点位", panel)
        self.assertIn("TQQQ", panel)
        self.assertIn("VWAP `$53.60`(上)", panel)
        self.assertIn("支 `S1 $51.20`", panel)
        self.assertIn("阻 `R1 $55.80`", panel)
        self.assertIn("SQQQ", panel)
        self.assertIn("VWAP `$41.05`(下)", panel)
        self.assertIn("支 `S1 $38.50`", panel)
        self.assertIn("阻 `R1 $42.80`", panel)

    def test_3x_leveraged_etfs_blue_band_and_sr_alerts(self):
        captured, fake_open = self._capture_posts()
        slots = ["09:30", "09:35", "09:40", "09:45", "09:50"]
        forecasts = {
            "forecast_date": "2026-12-02",
            "time_slots": slots,
            "by_ticker": {
                "TQQQ": {
                    "ticker": "TQQQ", "forecast_date": "2026-12-02", "status": "ok", "latest_slot": 4,
                    "p25_prices": [50.0] * 5, "p50_prices": [52.0] * 5, "p75_prices": [54.0] * 5,
                    "actual_prices": [52.0, 52.0, 52.0, 52.0, 54.5],
                    "divergence": {"latest_slot": 4, "latest_time": "09:50", "actual_price": 54.5},
                },
                "SQQQ": {
                    "ticker": "SQQQ", "forecast_date": "2026-12-02", "status": "ok", "latest_slot": 4,
                    "p25_prices": [40.0] * 5, "p50_prices": [42.0] * 5, "p75_prices": [44.0] * 5,
                    "actual_prices": [42.0, 42.0, 42.0, 42.0, 39.5],
                    "divergence": {"latest_slot": 4, "latest_time": "09:50", "actual_price": 39.5},
                },
                "SOXL": {
                    "ticker": "SOXL", "forecast_date": "2026-12-02", "status": "ok", "latest_slot": 4,
                    "p25_prices": [40.0] * 5, "p50_prices": [42.0] * 5, "p75_prices": [44.0] * 5,
                    "actual_prices": [42.0, 42.0, 42.0, 42.0, 44.6],
                    "divergence": {"latest_slot": 4, "latest_time": "09:50", "actual_price": 44.6},
                },
                "SOXS": {
                    "ticker": "SOXS", "forecast_date": "2026-12-02", "status": "ok", "latest_slot": 4,
                    "p25_prices": [40.0] * 5, "p50_prices": [42.0] * 5, "p75_prices": [44.0] * 5,
                    "actual_prices": [42.0, 42.0, 42.0, 42.0, 44.8],
                    "divergence": {"latest_slot": 4, "latest_time": "09:50", "actual_price": 44.8},
                },
            },
        }
        sr = {
            "date_et": "2026-12-02",
            "anchors": {
                "TQQQ": {"anchor_s1": 50.0, "anchor_r1": 54.80},  # 54.5 is -0.55% <= 0.80% -> NEAR_RESISTANCE
                "SOXL": {"anchor_s1": 40.0, "anchor_r1": 44.80},  # 44.6 is -0.45% <= 0.80% -> NEAR_RESISTANCE
            },
        }
        quotes = {
            "QQQ": {"active_price": 665.0, "pct_change": 0.90, "vwap": 664.0},
            "SOXX": {"active_price": 141.0, "pct_change": -1.10, "vwap": 141.5},
            "TQQQ": {"active_price": 54.5, "pct_change": 2.70, "vwap": 53.8},
            "SQQQ": {"active_price": 39.5, "pct_change": -2.70, "vwap": 40.5},
            "SOXL": {"active_price": 44.6, "pct_change": 3.20, "vwap": 43.2},
            "SOXS": {"active_price": 44.8, "pct_change": 3.50, "vwap": 43.1},
        }
        dt = datetime(2026, 12, 2, 10, 45, tzinfo=ET_TZ)

        with patch("urllib.request.urlopen", side_effect=fake_open):
            res = cbs.dispatch_qqq_soxx_band_alerts(
                forecasts, macro_data=quotes, now_et=dt, session_code="REGULAR",
                state_path=self.state_file, sr_anchors=sr,
            )

        # All 4 leveraged ETFs trigger blue-band alerts AND TQQQ/SOXL trigger 3X S/R near-resistance alerts
        self.assertEqual(len(res["sent"]), 4)
        self.assertEqual(len(res["sr_sent"]), 2)
        titles = [p["embeds"][0]["title"] for p in captured]
        descs = [p["embeds"][0]["description"] for p in captured]
        self.assertTrue(any("【TQQQ · 3X】突破蓝色波动带上沿" in t for t in titles))
        self.assertTrue(any("【SQQQ · 3X】砸破蓝色波动带下沿" in t for t in titles))
        self.assertTrue(any("【SOXL · 3X】突破蓝色波动带上沿" in t for t in titles))
        self.assertTrue(any("【SOXS · 3X】突破蓝色波动带上沿" in t for t in titles))
        self.assertTrue(any("【TQQQ · 3X】接近阻力位" in t for t in titles))
        self.assertTrue(any("【SOXL · 3X】接近阻力位" in t for t in titles))
        # Compact 2-line card check & inverse tag
        for d in descs:
            self.assertLessEqual(len(d.splitlines()), 2)
        soxs_idx = next(i for i, t in enumerate(titles) if "SOXS" in t)
        self.assertIn("反向3X防损耗", descs[soxs_idx])
        self.assertIn("SOXX", descs[soxs_idx])

    def test_sr_init_tiny_touch_above_r1_does_not_false_flip_to_old_r1_support(self):
        """Regression for SOXL R1=$42.40: startup at $42.42 (+0.05%) then slip to $42.33 must NOT fire 旧R1 砸破支撑!"""
        captured, fake_open = self._capture_posts()
        sr = {"date_et": "2026-12-02", "anchors": {"SOXL": {"anchor_s1": 37.52, "anchor_r1": 42.40, "anchor_r2": 46.25}}}
        dt = datetime(2026, 12, 2, 11, 55, tzinfo=ET_TZ)

        with patch("urllib.request.urlopen", side_effect=fake_open):
            # Poll 1: startup right at 42.42 (+0.05% < 0.60% strong_break) -> stays RESISTANCE R1, fires NEAR_RESISTANCE
            r1 = cbs.dispatch_qqq_soxx_band_alerts(
                None,
                macro_data={"SOXL": {"active_price": 42.42, "pct_change": -7.1, "vwap": 42.50}},
                now_et=dt, session_code="REGULAR", state_path=self.state_file, sr_anchors=sr,
                tickers=("SOXL",),
            )
            self.assertEqual(len(r1["sr_sent"]), 1)
            self.assertEqual(r1["sr_sent"][0]["event"], "NEAR_RESISTANCE")
            self.assertIn("一级阻力 R1", r1["sr_sent"][0]["level_name"])

            # Poll 2 & 3: slips back to 42.33 -> must NOT fire CONFIRMED_BREAK_SUPPORT on 旧R1!
            for px in (42.33, 42.30):
                r_next = cbs.dispatch_qqq_soxx_band_alerts(
                    None,
                    macro_data={"SOXL": {"active_price": px, "pct_change": -7.3, "vwap": 42.50}},
                    now_et=dt, session_code="REGULAR", state_path=self.state_file, sr_anchors=sr,
                    tickers=("SOXL",),
                )
                self.assertEqual(len(r_next["sr_sent"]), 0)

    def test_kospi_krx_session_points_no_dollar_and_us_overnight_isolation(self):
        """During Seoul KRX hours (US OVERNIGHT), KOSPI runs Blue Band + S/R in `pt` with KST footer while US stays silent."""
        captured, fake_open = self._capture_posts()
        # 2026-12-02 20:05 ET == 2026-12-03 10:05 KST (KRX open, US OVERNIGHT)
        dt_krx = datetime(2026, 12, 2, 20, 5, tzinfo=ET_TZ)
        forecasts = {
            "forecast_date": "2026-12-02",  # US date is 12-02 while KOSPI item date is 12-03 KST
            "time_slots": ["09:30", "09:35", "09:40", "09:45", "09:50"],
            "by_ticker": {
                "QQQ": {
                    "ticker": "QQQ", "forecast_date": "2026-12-02", "status": "ok", "latest_slot": 4,
                    "p25_prices": [660.0] * 5, "p50_prices": [664.0] * 5, "p75_prices": [668.0] * 5,
                    "actual_prices": [664.0, 664.0, 664.0, 664.0, 670.0],
                    "divergence": {"latest_slot": 4, "latest_time": "09:50", "actual_price": 670.0},
                },
                "KOSPI": {
                    "ticker": "KOSPI", "forecast_date": "2026-12-03", "status": "ok", "latest_slot": 4,
                    "time_slots": ["09:00", "09:05", "09:10", "09:15", "10:05"],
                    "p25_prices": [5300.0] * 5, "p50_prices": [5355.0] * 5, "p75_prices": [5404.46] * 5,
                    "actual_prices": [5355.0, 5355.0, 5355.0, 5395.0, 5412.50],
                    "divergence": {"latest_slot": 4, "latest_time": "10:05", "actual_price": 5412.50},
                },
            },
        }
        sr = {
            "date_et": "2026-12-03",
            "anchors": {
                "QQQ": {"anchor_s1": 641.70, "anchor_r1": 663.52},
                "KOSPI": {"anchor_s1": 5166.06, "anchor_r1": 5327.99, "anchor_r2": 5425.00},
            },
        }
        quotes = {
            "QQQ": {"active_price": 670.0, "pct_change": 1.2, "vwap": 665.0},
            "KOSPI": {"active_price": 5412.50, "pct_change": 2.42, "vwap": 5387.37},
            "KORU": {"active_price": 7.93, "pct_change": 0.57},
            "SOXX": {"active_price": 141.09, "pct_change": -2.61},
        }

        with patch("urllib.request.urlopen", side_effect=fake_open):
            res = cbs.dispatch_qqq_soxx_band_alerts(
                forecasts, macro_data=quotes, now_et=dt_krx, session_code="OVERNIGHT",
                state_path=self.state_file, sr_anchors=sr,
            )

        # Only KOSPI fires (1 blue band break above P75 + 1 near R2 5425.00); QQQ is silent during OVERNIGHT
        self.assertEqual([x["ticker"] for x in res["sent"]], ["KOSPI"])
        self.assertEqual([x["ticker"] for x in res["sr_sent"]], ["KOSPI"])
        self.assertEqual(res["sent"][0]["event"], "BREAK_ABOVE_UPPER")
        self.assertEqual(res["sr_sent"][0]["event"], "NEAR_RESISTANCE")

        for p in captured:
            emb = p["embeds"][0]
            self.assertIn("【KOSPI · 韩盘】", emb["title"])
            self.assertNotIn("$", emb["title"])
            self.assertIn("KST", emb["footer"]["text"])
            first_line = emb["description"].splitlines()[0]
            self.assertIn("pt", first_line)
            self.assertNotIn("$", first_line)
            self.assertIn("KORU", emb["description"])

    def test_binance_skhynix_and_samsung_krx_blue_band_and_sr_in_usd(self):
        """SKHYNIX & SAMSUNG trigger KRX-session Blue Band + S/R alerts with USD `$` formatting & KST footer."""
        captured, fake_open = self._capture_posts()
        dt_krx = datetime(2026, 12, 2, 20, 15, tzinfo=ET_TZ)  # 2026-12-03 10:15 KST
        forecasts = {
            "forecast_date": "2026-12-02",
            "time_slots": ["09:30", "09:35", "09:40", "09:45", "09:50"],
            "by_ticker": {
                "SKHYNIX": {
                    "ticker": "SKHYNIX", "forecast_date": "2026-12-03", "status": "ok", "latest_slot": 4,
                    "time_slots": ["09:00", "09:05", "09:10", "09:15", "10:15"],
                    "p25_prices": [960.0] * 5, "p50_prices": [975.0] * 5, "p75_prices": [990.0] * 5,
                    "actual_prices": [975.0, 975.0, 975.0, 985.0, 995.0],
                    "divergence": {"latest_slot": 4, "latest_time": "10:15", "actual_price": 995.0},
                },
                "SAMSUNG": {
                    "ticker": "SAMSUNG", "forecast_date": "2026-12-03", "status": "ok", "latest_slot": 4,
                    "time_slots": ["09:00", "09:05", "09:10", "09:15", "10:15"],
                    "p25_prices": [146.0] * 5, "p50_prices": [148.5] * 5, "p75_prices": [151.0] * 5,
                    "actual_prices": [148.5, 148.5, 148.5, 148.0, 145.2],
                    "divergence": {"latest_slot": 4, "latest_time": "10:15", "actual_price": 145.2},
                },
            },
        }
        sr = {
            "date_et": "2026-12-03",
            "anchors": {
                "SKHYNIX": {"anchor_s1": 950.0, "anchor_r1": 998.0},  # 995 is -0.30% <= 0.50% -> NEAR_RESISTANCE
                "SAMSUNG": {"anchor_s1": 145.0, "anchor_r1": 155.0},  # 145.2 is +0.14% <= 0.50% -> NEAR_SUPPORT
            },
        }
        quotes = {
            "KOSPI": {"active_price": 5400.0, "pct_change": 2.1},
            "SKHYNIX": {"active_price": 995.0, "pct_change": 1.2, "vwap": 980.0},
            "SAMSUNG": {"active_price": 145.2, "pct_change": -1.5, "vwap": 148.0},
        }

        with patch("urllib.request.urlopen", side_effect=fake_open):
            res = cbs.dispatch_qqq_soxx_band_alerts(
                forecasts, macro_data=quotes, now_et=dt_krx, session_code="OVERNIGHT",
                state_path=self.state_file, sr_anchors=sr,
            )

        self.assertEqual(sorted(x["ticker"] for x in res["sent"]), ["SAMSUNG", "SKHYNIX"])
        self.assertEqual(sorted(x["ticker"] for x in res["sr_sent"]), ["SAMSUNG", "SKHYNIX"])
        titles = [p["embeds"][0]["title"] for p in captured]
        descs = [p["embeds"][0]["description"] for p in captured]
        self.assertTrue(any("【SKHYNIX · 韩盘】突破蓝色波动带上沿" in t for t in titles))
        self.assertTrue(any("【SAMSUNG · 韩盘】砸破蓝色波动带下沿" in t for t in titles))
        self.assertTrue(any("【SKHYNIX · 韩盘】接近阻力位" in t and "$998.00" in t for t in titles))
        self.assertTrue(any("【SAMSUNG · 韩盘】接近支撑带" in t and "$145.00" in t for t in titles))
        for p in captured:
            self.assertIn("KST", p["embeds"][0]["footer"]["text"])
            self.assertIn("KOSPI", p["embeds"][0]["description"])
            self.assertIn("5,400.00 pt", p["embeds"][0]["description"])

    def test_pct_change_not_masked_by_zero_effective_pct_and_wallclock_slot(self):
        # Regression: SKHYNIX during US OVERNIGHT had effective_pct=0.0 masking real pct_change=+1.85
        q = {"SKHYNIX": {"active_price": 997.5, "effective_pct": 0.0, "pct_change": 1.85}}
        px, pct = cbs._extract_quote_price_pct("SKHYNIX", q)
        self.assertEqual(px, 997.5)
        self.assertEqual(pct, 1.85)

        # Wall-clock slot check: at 11:42 KST (slot 32), even if forecast latest_slot lagged at 30,
        # use_wallclock_slot=True uses slot 32's P75 and shows exact 11:42 KST in footer.
        captured, fake_open = self._capture_posts()
        dt_1142_kst = datetime(2026, 12, 2, 21, 42, tzinfo=ET_TZ)  # 2026-12-03 11:42 KST
        p25s = [960.0] * 40
        p50s = [980.0] * 40
        p75s = [999.0] * 40
        p75s[32] = 995.0  # slot 32 P75 is 995.0 -> 997.5 breaks ABOVE upper!
        acts = [980.0] * 40
        forecasts = {
            "forecast_date": "2026-12-02",
            "by_ticker": {
                "SKHYNIX": {
                    "ticker": "SKHYNIX", "forecast_date": "2026-12-03", "status": "ok",
                    "latest_slot": 30, "p25_prices": p25s, "p50_prices": p50s, "p75_prices": p75s,
                    "actual_prices": acts, "divergence": {"latest_slot": 30, "latest_time": "11:30"},
                }
            },
        }
        with patch("urllib.request.urlopen", side_effect=fake_open):
            res = cbs.dispatch_qqq_soxx_band_alerts(
                forecasts, macro_data=q, now_et=dt_1142_kst, session_code="OVERNIGHT",
                state_path=self.state_file, tickers=("SKHYNIX",), use_wallclock_slot=True,
            )
        self.assertEqual(len(res["sent"]), 1)
        self.assertEqual(res["sent"][0]["p75"], 995.0)
        emb = captured[0]["embeds"][0]
        self.assertIn("+1.85%", emb["description"])
        self.assertIn("11:42 KST", emb["footer"]["text"])

    def test_xauusd_and_btc_24h_blue_band_sr_and_weekend_gate(self):
        captured, fake_open = self._capture_posts()
        # 美东夜盘 22:30 ET (美股闭市、韩盘 12:30 KST)，24H 黄金与 BTC 仍应正常触发蓝带与 S/R
        dt_overnight = datetime(2026, 12, 2, 22, 30, tzinfo=ET_TZ)
        forecasts = {
            "forecast_date": "2026-12-02",
            "by_ticker": {
                "XAUUSD": {
                    "ticker": "XAUUSD",
                    "forecast_date": "2026-12-02",
                    "status": "continuous_24h",
                    "is_weekend_closed": False,
                    "p25_prices": [3600.0, 3605.0, 3607.15],
                    "p50_prices": [3635.0, 3640.0, 3641.20],
                    "p75_prices": [3670.0, 3672.0, 3675.24],
                    "actual_prices": [3640.0, 3650.0, 3660.0],
                },
                "BTC-USD": {
                    "ticker": "BTC-USD",
                    "forecast_date": "2026-12-02",
                    "status": "continuous_24h",
                    "is_weekend_closed": False,
                    "p25_prices": [58300.0, 58350.0, 58382.57],
                    "p50_prices": [58800.0, 58850.0, 58900.0],
                    "p75_prices": [59300.0, 59350.0, 59400.55],
                    "actual_prices": [58900.0, 58800.0, 58700.0],
                },
            },
        }
        sr_anchors = {
            "XAUUSD": {"anchor_s1": 3602.43, "anchor_r1": 3660.20},
            "BTC-USD": {"anchor_s1": 57735.23, "anchor_r1": 60892.55},
        }
        macro_q = {
            "XAUUSD": {"active_price": 3753.07, "pct_change": 2.52, "vwap": 3674.46},
            "BTC-USD": {"active_price": 52315.55, "pct_change": -11.13, "vwap": 54660.20},
            "GLD": {"active_price": 335.41, "pct_change": 1.45},
            "MSTR": {"active_price": 83.04, "pct_change": -1.70},
        }
        with patch("urllib.request.urlopen", side_effect=fake_open):
            r_ov = cbs.dispatch_qqq_soxx_band_alerts(
                forecasts,
                macro_data=macro_q,
                now_et=dt_overnight,
                session_code="OVERNIGHT",
                state_path=self.state_file,
                sr_anchors=sr_anchors,
                tickers=("XAUUSD", "BTC-USD"),
                sr_tickers=("XAUUSD", "BTC-USD"),
                use_wallclock_slot=True,
            )
        sent_tks = {x["ticker"]: x["event"] for x in r_ov["sent"]}
        self.assertEqual(sent_tks.get("XAUUSD"), "BREAK_ABOVE_UPPER")
        self.assertEqual(sent_tks.get("BTC-USD"), "BREAK_BELOW_LOWER")
        titles = [c["embeds"][0]["title"] for c in captured]
        descs = [c["embeds"][0]["description"] for c in captured]
        footers = [c["embeds"][0]["footer"]["text"] for c in captured]
        self.assertTrue(any("【XAUUSD · 24H】突破蓝色波动带上沿" in t for t in titles))
        self.assertTrue(any("【BTC-USD · 24H】砸破蓝色波动带下沿" in t for t in titles))
        self.assertTrue(any("$3,753.07" in d and "GLD" in d for d in descs))
        self.assertTrue(any("$52,315.55" in d and "MSTR" in d for d in descs))
        self.assertTrue(all("UTC" in f for f in footers))

        # 周六休市门控：BTC-USD 7x24 继续运行，XAUUSD 周末自动静默
        dt_sat = datetime(2026, 12, 5, 11, 0, tzinfo=ET_TZ)
        self.assertTrue(cbs._is_24h_ticker_open("BTC-USD", dt_sat))
        self.assertFalse(cbs._is_24h_ticker_open("XAUUSD", dt_sat))

    def test_pre_post_market_sr_only_whitelist_spread_and_3poll_guardrails(self):
        # 1) 窗口边界校验：盘前 07:00-09:29 / 盘后 16:00-18:30 ET，其余静默
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 6, 59, tzinfo=ET_TZ), "PRE_MARKET"), "")
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 7, 0, tzinfo=ET_TZ), "PRE_MARKET"), "PRE")
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 9, 29, tzinfo=ET_TZ), "PRE_MARKET"), "PRE")
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 9, 35, tzinfo=ET_TZ), "REGULAR"), "")
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 16, 10, tzinfo=ET_TZ), "POST_MARKET"), "POST")
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 18, 30, tzinfo=ET_TZ), "POST_MARKET"), "POST")
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 18, 31, tzinfo=ET_TZ), "POST_MARKET"), "")
        self.assertEqual(cbs._get_us_ext_sr_window(datetime(2026, 12, 3, 21, 0, tzinfo=ET_TZ), "OVERNIGHT"), "")

        # 2) 严格 7 只美股 ETF 白名单（彻底排除 SMH 与全部 9 只美股个股 NVDA/TSM/AVGO/MU/AMD/TSLA/COHR/LITE/APLD）
        self.assertEqual(cbs.EXT_SR_WATCH_TICKERS, frozenset({"SPY", "QQQ", "SOXX", "SOXL", "SOXS", "TQQQ", "SQQQ"}))
        for excluded in ("SMH", "NVDA", "TSM", "AVGO", "MU", "AMD", "TSLA", "COHR", "LITE", "APLD"):
            self.assertNotIn(excluded, cbs.EXT_SR_WATCH_TICKERS)

        # 3) 盘前 09:10 ET：
        #    - 严禁推蓝带 (sent == [])
        #    - SPY 点差 35bps (>25) 被过滤跳过
        #    - NVDA / TSLA 已移出白名单被跳过
        #    - QQQ 点差 6bps，轻微越过 R1 需连续 3 次轮询才确认突破（第 1/2 次不推，第 3 次推且带「盘前」「薄盘参考」）
        captured, fake_open = self._capture_posts()
        dt_pre = datetime(2026, 12, 3, 9, 10, tzinfo=ET_TZ)
        sr_anchors = {
            "QQQ": {"anchor_s1": 590.0, "anchor_r1": 600.0},
            "SPY": {"anchor_s1": 680.0, "anchor_r1": 700.0},
            "NVDA": {"anchor_s1": 140.0, "anchor_r1": 150.0},
            "TSLA": {"anchor_s1": 300.0, "anchor_r1": 320.0},
        }
        q_init = {
            "QQQ": {"active_price": 595.0, "pct_change": 0.2, "spread_bps": 6.0},
            "SPY": {"active_price": 710.0, "pct_change": 2.1, "spread_bps": 35.0},   # 点差过大被过滤
            "NVDA": {"active_price": 155.0, "pct_change": 3.5, "spread_bps": 5.0},   # 已从美股个股移出被过滤
            "TSLA": {"active_price": 330.0, "pct_change": 4.0, "spread_bps": 5.0},   # 已从美股个股移出被过滤
            "TQQQ": {"active_price": 80.0, "pct_change": 0.6},
            "SQQQ": {"active_price": 20.0, "pct_change": -0.6},
        }
        # 先初始化 QQQ 在 R1 下方 (595.0)
        with patch("urllib.request.urlopen", side_effect=fake_open):
            r0 = cbs.dispatch_qqq_soxx_band_alerts(
                {}, macro_data=q_init, now_et=dt_pre, session_code="PRE_MARKET",
                state_path=self.state_file, sr_anchors=sr_anchors,
            )
            self.assertEqual(len(r0["sent"]), 0)
            self.assertEqual(len(r0["sr_sent"]), 0)

            # 第 1 次、第 2 次轻破 R1 (+0.15%，小于 1.5x strong_break 0.375%)：不得提前确认
            q_mild = dict(q_init)
            q_mild["QQQ"] = {"active_price": 600.90, "pct_change": 1.1, "spread_bps": 6.0}
            r1 = cbs.dispatch_qqq_soxx_band_alerts(
                {}, macro_data=q_mild, now_et=dt_pre, session_code="PRE_MARKET",
                state_path=self.state_file, sr_anchors=sr_anchors,
            )
            r2 = cbs.dispatch_qqq_soxx_band_alerts(
                {}, macro_data=q_mild, now_et=dt_pre, session_code="PRE_MARKET",
                state_path=self.state_file, sr_anchors=sr_anchors,
            )
            self.assertEqual(len(r1["sr_sent"]), 0)
            self.assertEqual(len(r2["sr_sent"]), 0)

            # 第 3 次连续站上 R1：正式推送【QQQ · 盘前】+ 薄盘参考
            r3 = cbs.dispatch_qqq_soxx_band_alerts(
                {}, macro_data=q_mild, now_et=dt_pre, session_code="PRE_MARKET",
                state_path=self.state_file, sr_anchors=sr_anchors,
            )
            self.assertEqual(len(r3["sent"]), 0)
            self.assertEqual(len(r3["sr_sent"]), 1)
            self.assertEqual(r3["sr_sent"][0]["ticker"], "QQQ")
            self.assertEqual(r3["sr_sent"][0]["event"], "CONFIRMED_BREAK_RESISTANCE")
            self.assertEqual(r3["sr_sent"][0]["ext_window"], "PRE")
            emb = captured[-1]["embeds"][0]
            self.assertIn("【QQQ · 盘前】", emb["title"])
            self.assertIn("薄盘参考", emb["title"])
            self.assertIn("点差 `6bps`", emb["description"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
