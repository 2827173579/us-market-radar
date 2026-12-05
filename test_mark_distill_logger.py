#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit & Contract Tests for mark_distill_logger.py (T0 Freeze, Geometry, 5m Conservative EOD Grading & Stats)."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    from datetime import timezone
    ET_TZ = timezone(timedelta(hours=-5))

PROJECT_DIR = os.path.abspath(os.path.dirname(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import mark_distill_logger as mdl
import mark_t_sentinel as mts


def _make_daily_bars(n_days: int = 65, base_px: float = 240.0, include_future_date: str = ""):
    start = datetime(2026, 9, 1, tzinfo=ET_TZ)
    bars = []
    cur = start
    idx = 0
    while len(bars) < n_days:
        if cur.weekday() < 5:
            c = base_px + (idx % 10) * 1.5
            bars.append({
                "date": cur.strftime("%Y-%m-%d"),
                "open": round(c - 1.0, 2),
                "high": round(c + 4.0, 2),
                "low": round(c - 4.0, 2),
                "close": round(c, 2),
                "volume": 2_000_000.0 if (idx % 10 == 4) else 500_000.0,
            })
            idx += 1
        cur += timedelta(days=1)
    if include_future_date:
        # 注入一条极端未来 K 线，验证严格零未来函数过滤器会将其剔除！
        bars.append({
            "date": include_future_date,
            "open": 900.0,
            "high": 999.0,
            "low": 10.0,
            "close": 950.0,
            "volume": 999_999_999.0,
        })
    return bars


class TestMarkDistillLogger(unittest.TestCase):
    def test_trade_date_resolution_overnight_rth_and_weekend(self):
        # 周四美东 22:35 ET (韩国周五 12:35 KST) 发“周五的正t” -> 归属周五 2026-12-04
        thu_night = datetime(2026, 12, 3, 22, 35, tzinfo=ET_TZ).timestamp()
        self.assertEqual(mdl.resolve_trade_date_et(thu_night), "2026-12-04")
        # 周五美东 10:15 ET -> 归属周五 2026-12-04
        fri_rth = datetime(2026, 12, 4, 10, 15, tzinfo=ET_TZ).timestamp()
        self.assertEqual(mdl.resolve_trade_date_et(fri_rth), "2026-12-04")
        # 周五美东 16:30 ET 盘后（未到周日 21:00 ET 开盘前）-> 仍归属周五 2026-12-04；周日 21:00 ET 正式切入周一 2026-12-07
        fri_post = datetime(2026, 12, 4, 16, 30, tzinfo=ET_TZ).timestamp()
        self.assertEqual(mdl.resolve_trade_date_et(fri_post), "2026-12-04")
        sun_open = datetime(2026, 12, 6, 21, 0, tzinfo=ET_TZ).timestamp()
        self.assertEqual(mdl.resolve_trade_date_et(sun_open), "2026-12-07")

    def test_t0_feature_freeze_zero_future_leakage_and_anchor_geometry(self):
        bars = _make_daily_bars(65, base_px=240.0, include_future_date="2026-12-04")
        # 验证 2026-12-04 未来 K 线被严格剔除，绝不污染 prev_close / atr_14 / ma50 / fib / poc
        tech = mdl.compute_daily_technical_features(bars, trade_date_et="2026-12-04")
        self.assertLess(tech["prev_close"], 300.0)
        self.assertGreater(tech["prev_low"], 200.0)
        self.assertIsNotNone(tech["atr_14"])
        self.assertIsNotNone(tech["atr_pct"])
        self.assertIsNotNone(tech["ma5"])
        self.assertIsNotNone(tech["ma10"])
        self.assertIsNotNone(tech["ma20"])
        self.assertIsNotNone(tech["ma50"])
        self.assertIsNotNone(tech["poc"])
        self.assertIsNotNone(tech["fib_382"])
        self.assertIsNotNone(tech["fib_500"])
        self.assertIsNotNone(tech["fib_618"])
        self.assertIsNotNone(tech["rsi_14"])

        # 锚点撞库误差计算与 ATR 倍数计算
        geom = mdl.compute_anchor_geometry(
            buy_px=246.30,
            sell_px=259.10,
            stop_px=242.20,
            features={
                "s1": 265.00, "s2": 245.90, "prev_low": 255.00, "poc": 240.00,
                "ma5": 258.0, "ma10": 252.0, "ma20": 230.0, "ma50": 246.09,
                "fib_382": 251.0, "fib_500": 241.0, "fib_618": 231.0,
                "atr_14": 10.0,
            },
        )
        # 246.30 距 MA50 (246.09) 误差 +0.09%，比 S2 (245.90, +0.16%) 更近
        self.assertEqual(geom["nearest_buy_anchor"], "MA50")
        self.assertAlmostEqual(geom["nearest_buy_err_pct"], 0.09, places=2)
        self.assertAlmostEqual(geom["sl_in_atr"], 0.41, places=3)
        self.assertAlmostEqual(geom["tp_in_atr"], 1.28, places=3)

    def test_5m_chronological_grading_missed_tp_sl_same_bar_conservative_and_eod(self):
        sample = {
            "sample_id": "2026-12-04:COHR:v1",
            "trade_date_et": "2026-12-04",
            "ticker": "COHR",
            "version": 1,
            "is_revision": False,
            "buy_px": 246.30,
            "sell_px": 259.10,
            "stop_px": 242.20,
        }

        # 1) MISSED：全天最低从未 <= 246.30
        bars_miss = [
            {"ts": 1, "time_et": "09:30", "open": 252.0, "high": 255.0, "low": 248.0, "close": 253.0},
            {"ts": 2, "time_et": "09:35", "open": 253.0, "high": 258.0, "low": 247.0, "close": 256.0},
        ]
        r_miss = mdl.grade_sample_on_5m_bars(sample, bars_miss)
        self.assertEqual(r_miss["outcome"], "MISSED")
        self.assertFalse(r_miss["filled"])
        self.assertGreater(r_miss["miss_gap_pct"], 0.0)

        # 2) TP_WIN：09:35 触及买点，09:40 浮亏至 244.00，09:45 拉升至 260.00 触发止盈
        bars_tp = [
            {"ts": 1, "time_et": "09:30", "open": 250.0, "high": 251.0, "low": 247.0, "close": 247.5},
            {"ts": 2, "time_et": "09:35", "open": 247.5, "high": 248.0, "low": 245.5, "close": 246.8},
            {"ts": 3, "time_et": "09:40", "open": 246.8, "high": 249.0, "low": 244.0, "close": 248.5},
            {"ts": 4, "time_et": "09:45", "open": 248.5, "high": 260.5, "low": 248.0, "close": 259.5},
        ]
        r_tp = mdl.grade_sample_on_5m_bars(sample, bars_tp)
        self.assertEqual(r_tp["outcome"], "TP_WIN")
        self.assertEqual(r_tp["entry_time_et"], "09:35")
        self.assertEqual(r_tp["exit_time_et"], "09:45")
        self.assertAlmostEqual(r_tp["realized_ret_pct"], round((259.10 - 246.30) / 246.30 * 100.0, 2), places=2)
        self.assertGreater(r_tp["mfe_pct"], 5.0)
        self.assertLess(r_tp["mae_pct"], -0.5)

        # 3) SL_LOSS（同根 K 线同时触及止盈与止损 -> 严格按保守原则判 SL_LOSS！）
        bars_same_k = [
            {"ts": 1, "time_et": "09:30", "open": 248.0, "high": 249.0, "low": 246.0, "close": 246.5},
            {"ts": 2, "time_et": "09:35", "open": 246.5, "high": 262.0, "low": 241.0, "close": 260.0},
        ]
        r_same = mdl.grade_sample_on_5m_bars(sample, bars_same_k)
        self.assertEqual(r_same["outcome"], "SL_LOSS")
        self.assertEqual(r_same["exit_px"], 242.20)
        self.assertLess(r_same["realized_ret_pct"], 0.0)

        # 4) EOD_CLOSE：触及买点后全天未触发止盈也未触发止损 -> 按 16:00 收盘价算实得收益
        bars_eod = [
            {"ts": 1, "time_et": "09:30", "open": 248.0, "high": 249.0, "low": 246.0, "close": 246.8},
            {"ts": 2, "time_et": "15:55", "open": 250.0, "high": 253.0, "low": 249.0, "close": 251.5},
        ]
        r_eod = mdl.grade_sample_on_5m_bars(sample, bars_eod)
        self.assertEqual(r_eod["outcome"], "EOD_CLOSE")
        self.assertEqual(r_eod["exit_px"], 251.5)
        self.assertAlmostEqual(r_eod["realized_ret_pct"], round((251.5 - 246.3) / 246.3 * 100.0, 2), places=2)

    def test_revision_versioning_append_only_eod_gate_and_review_command(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            st_p = os.path.join(tmpdir, "state.json")
            lq_p = os.path.join(tmpdir, "lq.json")
            sn_p = os.path.join(tmpdir, "sn.json")
            sp_p = os.path.join(tmpdir, "mark_distill_samples.jsonl")
            oc_p = os.path.join(tmpdir, "mark_distill_outcomes.jsonl")

            with open(lq_p, "w", encoding="utf-8") as f:
                json.dump({"session": "OVERNIGHT", "q": {"MU": {"p": 761.1, "ep": 739.04}, "COHR": {"p": 270.04, "ep": 257.33}}}, f)
            with open(sn_p, "w", encoding="utf-8") as f:
                json.dump({
                    "session_code": "OVERNIGHT",
                    "vix_regime": {"vix_spot": 18.46},
                    "market_regime": "BEAR_DEFENSE",
                    "market_regime_cn": "🔴 空头防守体制",
                    "tickers": {
                        "MU": {"s1": 750.0, "s2": 699.72, "r1": 800.0, "r2": 862.31, "rsi_14": 54.0},
                        "COHR": {"s1": 265.0, "s2": 245.90, "r1": 272.42, "r2": 300.0, "rsi_14": 60.5},
                    },
                }, f)

            daily_map = {
                "MU": _make_daily_bars(65, base_px=710.0),
                "COHR": _make_daily_bars(65, base_px=240.0),
            }
            ts_t0 = datetime(2026, 12, 3, 22, 40, tzinfo=ET_TZ).timestamp()  # -> trade_date_et = 2026-12-04
            sent = []

            # 1) 首次粘贴（v1）
            msg_v1 = [{"id": "2001", "author": {"bot": False}, "content": "mu 买入715.3，卖出758.2，止损692.4\ncohr 买入246.3，卖出259.1，止损242.2"}]
            with patch.dict(os.environ, {"RADAR_DISABLE_EXTERNAL_ALERTS": ""}, clear=False), \
                 patch.object(mts, "fetch_new_channel_messages", return_value=msg_v1), \
                 patch.object(mts, "send_channel_embed", side_effect=lambda cid, tok, emb, content="": sent.append(emb) or True):
                r1 = mts.run_mark_sentinel_once(
                    state_path=st_p, live_quotes_path=lq_p, snapshot_path=sn_p,
                    channel_id="1578249500366213303", bot_token="tok",
                    now_ts=ts_t0, samples_path=sp_p, outcomes_path=oc_p,
                    daily_bars_fetcher=lambda tk: daily_map.get(tk, []),
                    bars_5m_fetcher=lambda tk, td: [],
                )
            self.assertEqual(r1["distill_logged"], 2)

            # 2) 盘中只改 MU 止损（v2）-> 严禁覆盖 v1，追加 v2 且自动继承 buy/sell 并标记 is_revision=True
            msg_v2 = [{"id": "2002", "author": {"bot": False}, "content": "mu 止损改 688.0"}]
            with patch.dict(os.environ, {"RADAR_DISABLE_EXTERNAL_ALERTS": ""}, clear=False), \
                 patch.object(mts, "fetch_new_channel_messages", return_value=msg_v2), \
                 patch.object(mts, "send_channel_embed", side_effect=lambda cid, tok, emb, content="": sent.append(emb) or True):
                r2 = mts.run_mark_sentinel_once(
                    state_path=st_p, live_quotes_path=lq_p, snapshot_path=sn_p,
                    channel_id="1578249500366213303", bot_token="tok",
                    now_ts=ts_t0 + 600, samples_path=sp_p, outcomes_path=oc_p,
                    daily_bars_fetcher=lambda tk: daily_map.get(tk, []),
                    bars_5m_fetcher=lambda tk, td: [],
                )
            self.assertEqual(r2["distill_logged"], 1)

            rows = mdl.load_jsonl_records(sp_p)
            self.assertEqual(len(rows), 3)  # MU v1 + COHR v1 + MU v2，历史零覆盖
            mu_v1 = [x for x in rows if x["sample_id"] == "2026-12-04:MU:v1"][0]
            mu_v2 = [x for x in rows if x["sample_id"] == "2026-12-04:MU:v2"][0]
            self.assertFalse(mu_v1["is_revision"])
            self.assertEqual(mu_v1["stop_px"], 692.4)
            self.assertTrue(mu_v2["is_revision"])
            self.assertEqual(mu_v2["version"], 2)
            self.assertEqual(mu_v2["buy_px"], 715.3)
            self.assertEqual(mu_v2["sell_px"], 758.2)
            self.assertEqual(mu_v2["stop_px"], 688.0)

            # 3) 16:10 ET 尚未到 16:15 判卷闸门 -> 不判卷；16:15 ET 后自动判卷且幂等不重复
            bars_5m_map = {
                ("MU", "2026-12-04"): [
                    {"ts": 1, "time_et": "09:35", "open": 720.0, "high": 721.0, "low": 714.0, "close": 717.0},
                    {"ts": 2, "time_et": "11:00", "open": 717.0, "high": 760.0, "low": 716.0, "close": 759.0},
                ],
                ("COHR", "2026-12-04"): [
                    {"ts": 1, "time_et": "09:35", "open": 250.0, "high": 252.0, "low": 248.0, "close": 251.0},
                ],
            }
            ts_1610 = datetime(2026, 12, 4, 16, 10, tzinfo=ET_TZ).timestamp()
            self.assertEqual(
                mdl.grade_due_samples(sp_p, oc_p, now_ts=ts_1610, bars_5m_fetcher=lambda tk, td: bars_5m_map.get((tk, td), [])),
                [],
            )

            ts_1616 = datetime(2026, 12, 4, 16, 16, tzinfo=ET_TZ).timestamp()
            graded = mdl.grade_due_samples(sp_p, oc_p, now_ts=ts_1616, bars_5m_fetcher=lambda tk, td: bars_5m_map.get((tk, td), []))
            self.assertEqual(len(graded), 3)
            # 再次调用必须幂等返回空
            self.assertEqual(
                mdl.grade_due_samples(sp_p, oc_p, now_ts=ts_1616 + 300, bars_5m_fetcher=lambda tk, td: bars_5m_map.get((tk, td), [])),
                [],
            )

            # 4) 在 #mark提示 发送“复盘”指令 -> 输出完整蒸馏统计面板
            self.assertEqual(mts.parse_channel_command("复盘"), {"cmd": "distill_stats"})
            self.assertEqual(mts.parse_channel_command("蒸馏统计"), {"cmd": "distill_stats"})
            sent_review = []
            with patch.dict(os.environ, {"RADAR_DISABLE_EXTERNAL_ALERTS": ""}, clear=False), \
                 patch.object(mts, "fetch_new_channel_messages", return_value=[{"id": "2003", "author": {"bot": False}, "content": "蒸馏统计"}]), \
                 patch.object(mts, "send_channel_embed", side_effect=lambda cid, tok, emb, content="": sent_review.append(emb) or True):
                mts.run_mark_sentinel_once(
                    state_path=st_p, live_quotes_path=lq_p, snapshot_path=sn_p,
                    channel_id="1578249500366213303", bot_token="tok",
                    now_ts=ts_1616 + 60, samples_path=sp_p, outcomes_path=oc_p,
                    bars_5m_fetcher=lambda tk, td: bars_5m_map.get((tk, td), []),
                )
            self.assertEqual(len(sent_review), 1)
            desc = sent_review[0]["description"]
            self.assertIn("总记录 `3` 条", desc)
            self.assertIn("接单率 `50.0%`", desc)
            self.assertIn("胜率 `100.0%`", desc)
            self.assertIn("Top 3 技术锚点", desc)
            self.assertIn("ATR14", desc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
