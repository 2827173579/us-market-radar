#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline Unit Tests for US 23/5 Session Clock, Anti-Contamination Isolation, Silent Shield & RTH Reset."""

import json
import os
import re
import subprocess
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
import create_futu_terminal as cft
import mark_distill_logger as mdl
import mark_t_sentinel as mts
import shared_alert_state
import us_session_23x5 as u235


def _et(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ET_TZ)


class _DummyResp:
    def __init__(self, status=204):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestUsSession23x5(unittest.TestCase):
    def test_01_sunday_2059_vs_2100_et_open_and_trade_date_rollover(self):
        # 2026-12-06 周日 20:59 ET：尚未开盘，仍属 WEEKEND_CLOSED，归属上一交易日周五 2026-12-04
        info_2059 = u235.get_us_session_23x5_info(_et(2026, 12, 6, 20, 59))
        self.assertEqual(info_2059["state"], u235.STATE_WEEKEND_CLOSED)
        self.assertEqual(info_2059["trade_date_et"], "2026-12-04")
        self.assertFalse(info_2059["is_handover_buffer"])
        self.assertEqual(info_2059["next_state"], u235.STATE_OVERNIGHT_23X5)
        self.assertEqual(info_2059["seconds_to_next"], 60)

        # 2026-12-06 周日 21:00 ET：23/5 正式开盘，切入 OVERNIGHT_23X5 并归属周一 2026-12-07
        info_2100 = u235.get_us_session_23x5_info(_et(2026, 12, 6, 21, 0))
        self.assertEqual(info_2100["state"], u235.STATE_OVERNIGHT_23X5)
        self.assertEqual(info_2100["trade_date_et"], "2026-12-07")
        self.assertIn("官方夜盘 23/5", info_2100["badge_cn"])
        self.assertFalse(info_2100["is_handover_buffer"])
        self.assertFalse(info_2100["is_us_alert_muted"])
        self.assertEqual(info_2100["next_state"], u235.STATE_PRE_MARKET)

        # 校验 mark_distill_logger 已统一对齐 resolve_us_trade_date_et
        self.assertEqual(mdl.resolve_trade_date_et(_et(2026, 12, 6, 20, 59).timestamp()), "2026-12-04")
        self.assertEqual(mdl.resolve_trade_date_et(_et(2026, 12, 6, 21, 0).timestamp()), "2026-12-07")

    def test_02_weekday_maintenance_pause_and_handover_buffer_silent_shield(self):
        # 周一 20:00-20:59 ET：维护停盘 MAINTENANCE_PAUSE，交易日仍归属周一，美股告警静默
        m_2000 = u235.get_us_session_23x5_info(_et(2026, 12, 7, 20, 0))
        m_2059 = u235.get_us_session_23x5_info(_et(2026, 12, 7, 20, 59))
        self.assertEqual(m_2000["state"], u235.STATE_MAINTENANCE_PAUSE)
        self.assertEqual(m_2059["state"], u235.STATE_MAINTENANCE_PAUSE)
        self.assertEqual(m_2000["trade_date_et"], "2026-12-07")
        self.assertTrue(m_2000["is_us_alert_muted"])
        self.assertIn("维护休市", m_2000["badge_cn"])
        self.assertEqual(u235.is_us_alert_muted_now(_et(2026, 12, 7, 20, 30)), (True, "MAINTENANCE_PAUSE"))

        # 周一 21:00 ET：维护结束，切入周二官方夜盘
        on_2100 = u235.get_us_session_23x5_info(_et(2026, 12, 7, 21, 0))
        self.assertEqual(on_2100["state"], u235.STATE_OVERNIGHT_23X5)
        self.assertEqual(on_2100["trade_date_et"], "2026-12-08")
        self.assertFalse(on_2100["is_us_alert_muted"])

        # 周二 03:54 vs 03:55-03:59 vs 04:00 ET 交接缓冲校验
        b_0354 = u235.get_us_session_23x5_info(_et(2026, 12, 8, 3, 54))
        b_0355 = u235.get_us_session_23x5_info(_et(2026, 12, 8, 3, 55))
        b_0359 = u235.get_us_session_23x5_info(_et(2026, 12, 8, 3, 59))
        b_0400 = u235.get_us_session_23x5_info(_et(2026, 12, 8, 4, 0))
        self.assertFalse(b_0354["is_handover_buffer"])
        self.assertFalse(b_0354["is_us_alert_muted"])
        self.assertEqual(b_0355["state"], u235.STATE_OVERNIGHT_23X5)
        self.assertTrue(b_0355["is_handover_buffer"])
        self.assertTrue(b_0355["is_us_alert_muted"])
        self.assertTrue(b_0359["is_handover_buffer"])
        self.assertEqual(b_0400["state"], u235.STATE_PRE_MARKET)
        self.assertFalse(b_0400["is_handover_buffer"])
        self.assertFalse(b_0400["is_us_alert_muted"])

        # 维护窗内 mark_t_sentinel 必须静默美股 COHR，但纯加密 BTC-USD 照常触发！
        st = {
            "items": {
                "COHR": {"ticker": "COHR", "buy": 246.3, "sell": 259.1, "stop": 242.2, "buy_triggered": False, "sell_triggered": False, "stop_triggered": False, "sell_armed": False},
                "BTC-USD": {"ticker": "BTC-USD", "buy": 95000.0, "sell": 99000.0, "stop": 93000.0, "buy_triggered": False, "sell_triggered": False, "stop_triggered": False, "sell_armed": False},
            }
        }
        lq = {"session": "MAINTENANCE_PAUSE", "q": {"COHR": {"p": 240.0, "ep": 240.0}, "BTC-USD": {"p": 94500.0, "ep": 94500.0}}}
        al_maint = mts.evaluate_watch_triggers(st, lq, {}, now_ts=_et(2026, 12, 7, 20, 30).timestamp())
        self.assertEqual([a["ticker"] for a in al_maint], ["BTC-USD"])
        self.assertFalse(st["items"]["COHR"]["buy_triggered"])
        self.assertFalse(st["items"]["COHR"]["stop_triggered"])

        # 交接缓冲 03:57 ET 同样静默美股 COHR（离线 ext_fetcher 避免外网请求）
        lq_buf = {"session": "OVERNIGHT_23X5", "q": {"COHR": {"p": 240.0, "ep": 240.0}}}
        al_buf = mts.evaluate_watch_triggers(
            st, lq_buf, {}, now_ts=_et(2026, 12, 8, 3, 57).timestamp(), ext_fetcher=lambda tk: None
        )
        self.assertEqual(al_buf, [])

        # corridor_band_sentinel 在维护窗 20:30 ET 静默美股，但不拦截 BTC-USD
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_shared = shared_alert_state.SHARED_FILE
            shared_alert_state.SHARED_FILE = os.path.join(tmpdir, "shared.json")
            try:
                res_us = cbs.dispatch_qqq_soxx_band_alerts(
                    None,
                    macro_data={"SPY": {"active_price": 600.0}},
                    now_et=_et(2026, 12, 7, 20, 30),
                    session_code="MAINTENANCE_PAUSE",
                    tickers=("SPY", "QQQ", "SOXX"),
                    sr_tickers=("SPY", "QQQ", "SOXX"),
                    state_path=os.path.join(tmpdir, "s1.json"),
                    sr_anchors={"date_et": "2026-12-07", "anchors": {"SPY": {"anchor_s1": 600.0}}},
                )
                self.assertEqual(res_us["blocked_reason"], "MAINTENANCE_PAUSE")
                self.assertEqual(res_us["sr_sent"], [])

                with patch.dict(os.environ, {"DISCORD_CORRIDOR_BAND_WEBHOOK_URL": "https://example.invalid/wh", "RADAR_DISABLE_EXTERNAL_ALERTS": ""}, clear=False), \
                     patch("urllib.request.urlopen", return_value=_DummyResp(204)):
                    res_btc = cbs.dispatch_qqq_soxx_band_alerts(
                        None,
                        macro_data={"BTC-USD": {"active_price": 95050.0, "pct_change": -1.2}},
                        now_et=_et(2026, 12, 7, 20, 30),
                        session_code="MAINTENANCE_PAUSE",
                        state_path=os.path.join(tmpdir, "s2.json"),
                        sr_anchors={"date_et": "2026-12-07", "anchors": {"BTC-USD": {"anchor_s1": 95000.0, "anchor_r1": 100000.0}}},
                    )
                self.assertEqual(len(res_btc["sr_sent"]), 1)
                self.assertEqual(res_btc["sr_sent"][0]["ticker"], "BTC-USD")
            finally:
                shared_alert_state.SHARED_FILE = orig_shared

    def test_03_onh_onl_vs_pmh_pml_and_rth_zero_contamination_isolation(self):
        # 构造混合 5m bar：周日 22:30 ET 夜盘极端插针 (999/10) + 周一 02:15 ET 夜盘 + 周一 05:30 ET 盘前 (260/255) + 09:35 ET 常规盘 + 16:05 ET 盘后
        bars = [
            {"dt_et": _et(2026, 12, 6, 22, 30), "high": 999.0, "low": 10.0, "close": 258.0, "volume": 1000},
            {"dt_et": _et(2026, 12, 7, 2, 15), "high": 265.0, "low": 250.0, "close": 257.0, "volume": 2500},
            {"dt_et": _et(2026, 12, 7, 5, 30), "high": 260.0, "low": 255.0, "close": 258.0, "volume": 5000},
            {"dt_et": _et(2026, 12, 7, 9, 35), "high": 262.0, "low": 256.0, "close": 261.0, "volume": 30000},
            {"dt_et": _et(2026, 12, 7, 16, 5), "high": 270.0, "low": 240.0, "close": 245.0, "volume": 4000},
        ]
        iso = u235.extract_us_session_5m_ranges(bars, "2026-12-07")
        self.assertEqual(iso["onh"], 999.0)
        self.assertEqual(iso["onl"], 10.0)
        self.assertEqual(iso["overnight_vol"], 3500.0)
        # 关键红线：盘前 PMH/PML 绝不被夜盘 999/10 插针污染！
        self.assertEqual(iso["pmh"], 260.0)
        self.assertEqual(iso["pml"], 255.0)
        # 常规盘仅含 09:35 ET，不含盘前 05:30 与盘后 16:05
        self.assertEqual(iso["rth_bar_count"], 1)

        # 免费数据源无夜盘 bar 时优雅降级为空、严禁报错
        no_on = u235.extract_us_session_5m_ranges(bars[2:], "2026-12-07")
        self.assertIsNone(no_on["onh"])
        self.assertIsNone(no_on["onl"])
        self.assertEqual(no_on["overnight_vol"], 0.0)
        self.assertEqual(no_on["pmh"], 260.0)

        # mark_distill_logger 收盘判卷强制剔除盘前/盘后插针，仅用 09:30-16:00 ET 判卷
        sample = {"sample_id": "2026-12-07:COHR:v1", "trade_date_et": "2026-12-07", "ticker": "COHR", "buy_px": 246.3, "sell_px": 259.1, "stop_px": 242.2}
        mixed_bars = [
            {"ts": 1, "time_et": "08:15", "open": 247.0, "high": 247.0, "low": 240.0, "close": 246.0},  # 盘前砸穿买点+止损，必须忽略！
            {"ts": 2, "time_et": "09:35", "open": 252.0, "high": 255.0, "low": 250.0, "close": 254.0},
            {"ts": 3, "time_et": "16:05", "open": 254.0, "high": 254.0, "low": 241.0, "close": 242.0},  # 盘后砸穿，必须忽略！
        ]
        graded = mdl.grade_sample_on_5m_bars(sample, mixed_bars)
        self.assertEqual(graded["outcome"], "MISSED")

    def test_04_rth_0930_et_resets_extended_buy_lock_once(self):
        st = {
            "items": {
                "COHR": {"ticker": "COHR", "buy": 246.3, "sell": 259.1, "stop": 242.2, "buy_triggered": False, "sell_triggered": False, "stop_triggered": False, "sell_armed": False},
            }
        }
        # 1) 02:30 ET 官方夜盘 23/5 触及买点 -> 触发一次夜盘买点提醒并记录 buy_triggered_session
        lq_on = {"session": "OVERNIGHT_23X5", "q": {"COHR": {"p": 270.0, "ep": 246.0}}}
        al_on = mts.evaluate_watch_triggers(st, lq_on, {}, now_ts=_et(2026, 12, 7, 2, 30).timestamp())
        self.assertEqual(len(al_on), 1)
        self.assertEqual(al_on[0]["type"], "BUY")
        self.assertIn("官方夜盘 23/5", mts.build_trigger_embed(al_on[0])["title"])
        self.assertTrue(st["items"]["COHR"]["buy_triggered"])
        self.assertEqual(st["items"]["COHR"]["buy_triggered_session"], "OVERNIGHT_23X5")

        # 2) 09:30 ET 进入常规盘 REGULAR -> 自动重置夜盘买入锁，允许常规盘正式买点重新触发一次！
        lq_rth = {"session": "REGULAR", "q": {"COHR": {"p": 246.10, "ep": 246.10}}}
        al_rth = mts.evaluate_watch_triggers(st, lq_rth, {}, now_ts=_et(2026, 12, 7, 9, 30).timestamp())
        self.assertEqual(len(al_rth), 1)
        self.assertEqual(al_rth[0]["type"], "BUY")
        self.assertIn("常规盘", mts.build_trigger_embed(al_rth[0])["title"])
        self.assertEqual(st["items"]["COHR"]["rth_buy_reset_date"], "2026-12-07")
        self.assertEqual(st["items"]["COHR"]["buy_triggered_session"], "REGULAR")

        # 3) 09:35 ET 常规盘下一轮：已重置过且现为 REGULAR 触发锁 -> 严格去重，不再重复弹！
        al_rth2 = mts.evaluate_watch_triggers(st, lq_rth, {}, now_ts=_et(2026, 12, 7, 9, 35).timestamp())
        self.assertEqual(al_rth2, [])

    def test_05_christmas_eve_2026_12_24_early_close_and_12_25_holiday_and_dst(self):
        # 2026-12-24 平安夜半日市：12:59 REGULAR -> 13:00 AFTER_HOURS -> 16:59 AFTER_HOURS -> 17:00 WEEKEND_CLOSED (次日圣诞休市)
        c_1259 = u235.get_us_session_23x5_info(_et(2026, 12, 24, 12, 59))
        c_1300 = u235.get_us_session_23x5_info(_et(2026, 12, 24, 13, 0))
        c_1659 = u235.get_us_session_23x5_info(_et(2026, 12, 24, 16, 59))
        c_1700 = u235.get_us_session_23x5_info(_et(2026, 12, 24, 17, 0))
        self.assertTrue(c_1259["is_early_close"])
        self.assertEqual(c_1259["close_et"], "13:00")
        self.assertEqual(c_1259["after_hours_end_et"], "17:00")
        self.assertEqual(c_1259["state"], u235.STATE_REGULAR)
        self.assertEqual(c_1300["state"], u235.STATE_AFTER_HOURS)
        self.assertEqual(c_1659["state"], u235.STATE_AFTER_HOURS)
        self.assertEqual(c_1700["state"], u235.STATE_WEEKEND_CLOSED)

        # 2026-12-25 圣诞节全天休市（周五）
        xmas = u235.get_us_session_23x5_info(_et(2026, 12, 25, 11, 0))
        self.assertEqual(xmas["state"], u235.STATE_WEEKEND_CLOSED)
        self.assertTrue(xmas["is_holiday"])
        self.assertEqual(xmas["trade_date_et"], "2026-12-24")

        # 2026-12-24 半日市判卷严格截止于 13:00 ET（13:05 盘后 K 线被剔除）
        s_eve = {"sample_id": "2026-12-24:COHR:v1", "trade_date_et": "2026-12-24", "ticker": "COHR", "buy_px": 246.3, "sell_px": 259.1, "stop_px": 242.2}
        eve_bars = [
            {"ts": 1, "time_et": "12:55", "open": 250.0, "high": 251.0, "low": 249.0, "close": 250.5},
            {"ts": 2, "time_et": "13:05", "open": 250.0, "high": 250.0, "low": 240.0, "close": 241.0},  # 半日市盘后，必须剔除
        ]
        self.assertEqual(mdl.grade_sample_on_5m_bars(s_eve, eve_bars)["outcome"], "MISSED")

        # 夏令时 DST 自动兼容验证（2026-07-07 EDT UTC-4）
        dst_info = u235.get_us_session_23x5_info(_et(2026, 7, 7, 20, 30))
        self.assertEqual(dst_info["state"], u235.STATE_MAINTENANCE_PAUSE)
        self.assertEqual(dst_info["trade_date_et"], "2026-07-07")

    def test_06_frontend_23x5_badges_onh_onl_and_node_js_syntax(self):
        base_stock = {
            "ticker": "COHR", "name": "Coherent", "last": 270.04, "ext_price": 257.70,
            "pct_change": 3.61, "ma50": 235.0, "bias": 14.9, "atr": 12.0, "rsi": 60.0,
            "vol_ratio": 0.9, "signal": "观望", "category": "光通信", "onh": 261.50, "onl": 254.20,
        }
        html_maint = cft.build_futu_terminal_html(
            stocks_data=[base_stock], macro_data={}, weather_info={"weather": "多云", "tactics": "防守"},
            update_time_str="2026-12-07 20:30:00", session_code="MAINTENANCE_PAUSE", sync_side_effects=False,
        )
        self.assertIn("🛠️ 维护休市", html_maint)
        self.assertIn("ONH ${fmt(onh)}", html_maint)
        self.assertIn("ONL ${fmt(onl)}", html_maint)

        html_on = cft.build_futu_terminal_html(
            stocks_data=[base_stock], macro_data={}, weather_info={"weather": "多云", "tactics": "防守"},
            update_time_str="2026-12-06 21:05:00", session_code="OVERNIGHT_23X5", sync_side_effects=False,
        )
        self.assertIn("🌙 官方夜盘 23/5", html_on)

        # node --check 严格校验生成的前端主脚本语法（若运行环境未装 node 则跳过子进程校验）
        import shutil
        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html_on, flags=re.S)
            main_js = max(scripts, key=len)
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(main_js)
                js_path = tf.name
            try:
                res = subprocess.run([node_bin, "--check", js_path], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
            finally:
                os.unlink(js_path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
