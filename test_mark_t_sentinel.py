#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit & Contract Tests for mark_t_sentinel.py (Mark 正T 24H Discord Sentinel)."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT_DIR = os.path.abspath(os.path.dirname(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import mark_t_sentinel as mts


SAMPLE_MARK_POST = """周五的正t，我也给了止损点，你们看着自己的仓位风险把控止损哈，点我都会给，然后我周三的be正t损了：

cohr 买入246.3， 卖出259.1， 止损的话看个人 242.2

nbis 买入97.9，卖出104.6，止损放95.3

axti 买入 37.05，卖出40.38，止损 35.2

aehr 买入52.22，卖出56.14，止损 50.1

amd 买入451.3，卖出485.7，止损441.1

lite 买入559.4，卖出584.7，止损 548.4

mrvl 买入146.2，卖出155，止损142.2

存储方面可能会修改，先挂这个价格买入：

sndk 买入 94.8，卖出 99.5，止损92.1

mu 买入715.3，卖出758.2，止损692.4

skhy 买入 129.7，卖出135.8，止损126.2
"""


class TestMarkTSentinel(unittest.TestCase):
    def test_parse_real_mark_post_all_10_tickers_and_skip_chatter(self):
        parsed = mts.parse_mark_message(SAMPLE_MARK_POST)
        by_tk = {x["ticker"]: x for x in parsed}
        self.assertEqual(
            list(by_tk.keys()),
            ["COHR", "NBIS", "AXTI", "AEHR", "AMD", "LITE", "MRVL", "SNDK", "MU", "SKHY"],
        )
        # 绝不误解析闲聊里的 BE
        self.assertNotIn("BE", by_tk)
        self.assertEqual({k: by_tk["COHR"][k] for k in ("ticker", "buy", "sell", "stop")}, {"ticker": "COHR", "buy": 246.3, "sell": 259.1, "stop": 242.2})
        self.assertIn("242.2", by_tk["COHR"]["raw_line"])
        self.assertEqual({k: by_tk["NBIS"][k] for k in ("ticker", "buy", "sell", "stop")}, {"ticker": "NBIS", "buy": 97.9, "sell": 104.6, "stop": 95.3})
        self.assertEqual({k: by_tk["AXTI"][k] for k in ("ticker", "buy", "sell", "stop")}, {"ticker": "AXTI", "buy": 37.05, "sell": 40.38, "stop": 35.2})
        self.assertEqual({k: by_tk["AEHR"][k] for k in ("ticker", "buy", "sell", "stop")}, {"ticker": "AEHR", "buy": 52.22, "sell": 56.14, "stop": 50.1})
        self.assertEqual({k: by_tk["MRVL"][k] for k in ("ticker", "buy", "sell", "stop")}, {"ticker": "MRVL", "buy": 146.2, "sell": 155.0, "stop": 142.2})
        self.assertEqual({k: by_tk["SKHY"][k] for k in ("ticker", "buy", "sell", "stop")}, {"ticker": "SKHY", "buy": 129.7, "sell": 135.8, "stop": 126.2})

        # 逗号隔断保护：止损不设，买入246.3 绝不能把 246.3 错当止损价
        edge = mts.parse_mark_message("cohr 止损不设，买入246.3，卖出259.1")
        self.assertEqual(len(edge), 1)
        self.assertEqual(edge[0]["buy"], 246.3)
        self.assertEqual(edge[0]["sell"], 259.1)
        self.assertIsNone(edge[0]["stop"])

        # 盘中只改单个止损价
        partial = mts.parse_mark_message("mu 止损改 690.5")
        self.assertEqual([{k: partial[0][k] for k in ("ticker", "buy", "sell", "stop")}], [{"ticker": "MU", "buy": None, "sell": None, "stop": 690.5}])

    def test_24h_triggers_sell_arming_dedupe_and_quant_resonance(self):
        parsed = mts.parse_mark_message(SAMPLE_MARK_POST)
        live_quotes = {
            "session": "OVERNIGHT",
            "q": {
                "COHR": {"p": 270.04, "ep": 256.83},
                "NBIS": {"p": 114.85, "ep": 109.87},  # 高于卖点 104.60 -> 录入时不能误报卖出!
                "LITE": {"p": 612.64, "ep": 589.36},  # 高于卖点 584.70 -> 录入时不能误报卖出!
                "AXTI": {"p": 41.37, "ep": 39.42},
                "AMD": {"p": 490.43, "ep": 471.25},
                "MRVL": {"p": 161.45, "ep": 154.88},
                "SNDK": {"p": 101.12, "ep": 98.26},
                "MU": {"p": 761.10, "ep": 739.04},
                "SKHY": {"p": 140.42, "ep": 135.22},
            },
        }
        snapshot = {
            "session_code": "OVERNIGHT",
            "weather": "暴雨空仓",
            "tickers": {
                "COHR": {
                    "last": 270.04, "ext_price": 256.83, "s1": 265.0, "s2": 245.9, "r1": 272.42, "r2": 300.0,
                    "is_crash_halt": True,
                    "sr_touch_diag": {
                        "sweep_anchor_key": "S2", "sweep_zone_low": 244.55, "sweep_zone_high": 245.90,
                        "touch_state": "SWEEP_RECLAIM", "touch_label": "⚡ 扫损放量收回",
                    },
                },
            },
        }

        def _fake_ext(tk):
            if tk == "AEHR":
                return {"ticker": "AEHR", "regular_price": 54.0, "ext_price": 53.5}
            return None

        state, meta = mts.merge_watchlist_entries(
            {}, parsed, live_quotes, snapshot, now_ts=1796355000, ext_fetcher=_fake_ext
        )
        self.assertEqual(meta["total_count"], 10)
        # 所有含买点的正T标的，未触发买点前 sell_armed 一律为 False，严禁没接货前误报卖点！
        self.assertFalse(state["items"]["NBIS"]["sell_armed"])
        self.assertFalse(state["items"]["LITE"]["sell_armed"])
        self.assertFalse(state["items"]["COHR"]["sell_armed"])

        # 第 1 轮：NBIS=109.87 / LITE=589.36 均高于卖点，且未触发买点 -> 绝不误报 SELL！
        alerts_0 = mts.evaluate_watch_triggers(state, live_quotes, snapshot, now_ts=1796355015, ext_fetcher=_fake_ext)
        self.assertEqual(alerts_0, [])

        # 第 1.5 轮：复现 LITE 夜盘在卖点附近反复拉扯（582.5 -> 584.86）但从未跌到买点 559.40 -> 绝不误报 SELL！
        live_quotes["q"]["LITE"]["ep"] = 582.50
        self.assertEqual(mts.evaluate_watch_triggers(state, live_quotes, snapshot, now_ts=1796355020, ext_fetcher=_fake_ext), [])
        live_quotes["q"]["LITE"]["ep"] = 584.86
        self.assertEqual(mts.evaluate_watch_triggers(state, live_quotes, snapshot, now_ts=1796355025, ext_fetcher=_fake_ext), [])

        # 第 2 轮：COHR 夜盘跌至 $245.80（触发买点 <= 246.30 且扎进量化 S2 猎杀区）；AEHR 跌至 $52.10（池外触发买点）
        live_quotes["q"]["COHR"]["ep"] = 245.80
        alerts_1 = mts.evaluate_watch_triggers(
            state, live_quotes, snapshot, now_ts=1796355030,
            ext_fetcher=lambda tk: {"ticker": "AEHR", "regular_price": 54.0, "ext_price": 52.10} if tk == "AEHR" else None,
        )
        tks_1 = {(a["ticker"], a["type"]) for a in alerts_1}
        self.assertEqual(tks_1, {("COHR", "BUY"), ("AEHR", "BUY")})
        cohr_alert = [a for a in alerts_1 if a["ticker"] == "COHR"][0]
        self.assertIn("猎杀区(S2", cohr_alert["quant_summary"])
        self.assertIn("暴雨空仓", cohr_alert["quant_summary"])
        self.assertIn("官方夜盘 23/5", cohr_alert["quant_summary"])
        aehr_alert = [a for a in alerts_1 if a["ticker"] == "AEHR"][0]
        self.assertIn("池外标的", aehr_alert["quant_summary"])

        # 第 3 轮：同样价格再轮询 -> 严格去重，不重复弹窗
        alerts_dup = mts.evaluate_watch_triggers(
            state, live_quotes, snapshot, now_ts=1796355045,
            ext_fetcher=lambda tk: {"ticker": "AEHR", "regular_price": 54.0, "ext_price": 52.10} if tk == "AEHR" else None,
        )
        self.assertEqual(alerts_dup, [])

        # 第 4 轮：COHR 买点已触发后反弹至 $259.50 -> 触发正T止盈 SELL（且上方最近压制应提示 S1 $265.00 而非跳过到 R2）；
        # AXTI 直接跳空跌至 $35.00 -> 单发 STOP（合并跌穿买点）
        live_quotes["q"]["COHR"]["ep"] = 259.50
        live_quotes["q"]["AXTI"]["ep"] = 35.00
        # NBIS 未触发买点前即便 104.00 -> 104.80 反复穿越卖点，也绝不误报 SELL！
        live_quotes["q"]["NBIS"]["ep"] = 104.00
        alerts_4 = mts.evaluate_watch_triggers(state, live_quotes, snapshot, now_ts=1796355060, ext_fetcher=_fake_ext)
        by_tk_4 = {a["ticker"]: a for a in alerts_4}
        self.assertEqual(by_tk_4["COHR"]["type"], "SELL")
        self.assertTrue(by_tk_4["COHR"]["had_buy_trigger"])
        self.assertIn("S1 $265.00", by_tk_4["COHR"]["quant_summary"])
        self.assertEqual(by_tk_4["AXTI"]["type"], "STOP")
        self.assertTrue(by_tk_4["AXTI"]["also_below_buy"])
        self.assertFalse(state["items"]["NBIS"]["sell_armed"])

        # 第 5 轮：NBIS 未触买点直接反弹到 104.80 -> 不报 SELL；纯卖点标的（无买点）才可直接触发 SELL
        live_quotes["q"]["NBIS"]["ep"] = 104.80
        alerts_5 = mts.evaluate_watch_triggers(state, live_quotes, snapshot, now_ts=1796355075, ext_fetcher=_fake_ext)
        self.assertEqual(alerts_5, [])
        st_sell_only, _ = mts.merge_watchlist_entries(
            {}, mts.parse_mark_message("nbis 卖出 105.0"), live_quotes, snapshot, now_ts=1796355076
        )
        live_quotes["q"]["NBIS"]["ep"] = 105.20
        al_so = mts.evaluate_watch_triggers(st_sell_only, live_quotes, snapshot, now_ts=1796355080)
        self.assertEqual([(a["ticker"], a["type"]) for a in al_so], [("NBIS", "SELL")])

    def test_partial_merge_cross_day_replace_and_channel_commands(self):
        self.assertEqual(mts.parse_channel_command("列表"), {"cmd": "list"})
        self.assertEqual(mts.parse_channel_command("<@1234567890> 复盘"), {"cmd": "distill_stats"})
        self.assertEqual(mts.parse_channel_command("清空"), {"cmd": "clear"})
        self.assertEqual(mts.parse_channel_command("删 aehr mu"), {"cmd": "remove", "tickers": ["AEHR", "MU"]})
        m_at = mts.parse_mark_message("<@1234567890> mu 止损改 690.5")
        self.assertEqual(len(m_at), 1)
        self.assertEqual((m_at[0]["ticker"], m_at[0]["stop"]), ("MU", 690.5))

        lq = {"session": "REGULAR", "q": {"MU": {"p": 730.0}, "COHR": {"p": 255.0}, "AMD": {"p": 470.0}, "NVDA": {"p": 140.0}}}
        snap = {"session_code": "REGULAR", "tickers": {}}
        state, _ = mts.merge_watchlist_entries(
            {},
            mts.parse_mark_message("mu 买入715.3，卖出758.2，止损692.4\ncohr 买入246.3，卖出259.1，止损242.2\namd 买入451.3，卖出485.7，止损441.1"),
            lq, snap, now_ts=1796355000,
        )
        state["items"]["MU"]["stop_triggered"] = True

        # 同日局部改 MU 止损：保留 COHR/AMD，仅更新 MU.stop 并重置 stop_triggered
        state, meta_part = mts.merge_watchlist_entries(
            state, mts.parse_mark_message("mu 止损改 688.0"), lq, snap, now_ts=1796356000
        )
        self.assertFalse(meta_part["replaced_old"])
        self.assertIn("COHR", state["items"])
        self.assertEqual(state["items"]["MU"]["buy"], 715.3)
        self.assertEqual(state["items"]["MU"]["stop"], 688.0)
        self.assertFalse(state["items"]["MU"]["stop_triggered"])

        # 跨日新发 3 只以上清单 -> 自动替换旧清单
        state, meta_next = mts.merge_watchlist_entries(
            state,
            mts.parse_mark_message("nvda 买入135 卖出145 止损130\namd 买入440 卖出475 止损430\nmu 买入700 卖出740 止损680"),
            lq, snap, now_ts=1796355000 + 24 * 3600,
        )
        self.assertTrue(meta_next["replaced_old"])
        self.assertNotIn("COHR", state["items"])
        self.assertEqual(set(state["items"].keys()), {"NVDA", "AMD", "MU"})

    def test_end_to_end_run_once_ignores_bot_and_replies_confirmation_and_trigger(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            st_p = os.path.join(tmpdir, "state.json")
            lq_p = os.path.join(tmpdir, "lq.json")
            sn_p = os.path.join(tmpdir, "sn.json")
            with open(lq_p, "w", encoding="utf-8") as f:
                json.dump({"session": "REGULAR", "q": {"COHR": {"p": 246.00}}}, f)
            with open(sn_p, "w", encoding="utf-8") as f:
                json.dump({"session_code": "REGULAR", "weather": "多云", "tickers": {"COHR": {"s1": 265.0, "s2": 245.9}}}, f)

            sent_embeds = []
            fake_msgs = [
                {"id": "1001", "author": {"bot": True}, "content": "cohr 买入 999"},
                {"id": "1002", "author": {"bot": False}, "content": "cohr 买入246.3，卖出259.1，止损242.2"},
            ]

            with patch.dict(os.environ, {"RADAR_DISABLE_EXTERNAL_ALERTS": ""}, clear=False), \
                 patch.object(mts, "fetch_new_channel_messages", return_value=fake_msgs), \
                 patch.object(mts, "send_channel_embed", side_effect=lambda cid, tok, emb, content="": sent_embeds.append(emb) or True):
                res = mts.run_mark_sentinel_once(
                    state_path=st_p, live_quotes_path=lq_p, snapshot_path=sn_p,
                    channel_id="1578249500366213303", bot_token="fake-token",
                    samples_path=os.path.join(tmpdir, "samples.jsonl"),
                    outcomes_path=os.path.join(tmpdir, "outcomes.jsonl"),
                    daily_bars_fetcher=lambda tk: [],
                    bars_5m_fetcher=lambda tk, td: [],
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["ingested"], 1)
            self.assertEqual(res["sent_count"], 1)
            # 共发 2 张卡片：1) 录入确认表，2) 立即触发 COHR 买点提醒（因现价 246.00 <= 246.30）
            self.assertEqual(len(sent_embeds), 2)
            self.assertIn("盯盘已启动", sent_embeds[0]["title"])
            self.assertIn("触发 Mark 买入点位", sent_embeds[1]["title"])

    def test_slash_mark_embed_readonly_sorting_and_out_of_pool_fallback(self):
        import discord_radar_bot as drb
        with tempfile.TemporaryDirectory() as tmpdir:
            wp = os.path.join(tmpdir, "mark_watch.json")
            lq = os.path.join(tmpdir, "live_quotes.json")
            sn = os.path.join(tmpdir, "snap.json")
            # 空清单状态
            emb_empty = drb.build_mark_embed_dict(watch_path=wp, live_quotes_path=lq, snapshot_path=sn)
            self.assertIn("尚未录入", emb_empty["description"])

            with open(wp, "w", encoding="utf-8") as f:
                json.dump({
                    "items": {
                        "COHR": {"buy": 246.3, "sell": 259.1, "stop": 242.2, "buy_triggered": True},
                        "SNDK": {"buy": 94.8, "sell": 99.5, "stop": 92.1, "buy_triggered": False},
                        "NBIS": {"buy": 97.9, "sell": 104.6, "stop": 95.3, "buy_triggered": False},
                        "AEHR": {"buy": 52.22, "sell": 56.14, "stop": 50.1, "buy_triggered": False, "last_price": 57.78},
                    }
                }, f)
            with open(lq, "w", encoding="utf-8") as f:
                json.dump({
                    "session": "OVERNIGHT",
                    "q": {
                        "COHR": {"p": 270.0, "ep": 246.0},
                        "SNDK": {"p": 101.1, "ep": 95.94},
                        "NBIS": {"p": 114.8, "ep": 106.92},
                    },
                }, f)
            with open(sn, "w", encoding="utf-8") as f:
                json.dump({"session_code": "OVERNIGHT", "tickers": {"SNDK": {"s2": 92.0}, "COHR": {"s2": 245.9}}}, f)

            emb = drb.build_mark_embed_dict(watch_path=wp, live_quotes_path=lq, snapshot_path=sn)
            desc = emb["description"]
            self.assertIn("共 `4` 只", desc)
            self.assertIn("已触买 `1` 只", desc)
            self.assertIn("逼近买点(≤1.5%) `1` 只", desc)
            # 排序检验：已触买点 COHR 排最前 -> 逼近买点 SNDK -> 较远 NBIS -> 池外 AEHR
            self.assertLess(desc.index("**COHR**"), desc.index("**SNDK**"))
            self.assertLess(desc.index("**SNDK**"), desc.index("**NBIS**"))
            self.assertIn("$57.78", desc)
            self.assertIn("池外标的", desc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
