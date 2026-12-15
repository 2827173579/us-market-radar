# -*- coding: utf-8 -*-
"""
V4.3 Discord 双向交互机器人与轻量只读快照全 Mock 专项单元测试 (test_discord_radar_bot.py)

覆盖核心场景：
1. latest_radar_snapshot.json 原子落盘与 79 只监控池 (14 ETF + 65 个股) 完整覆盖；
2. /check 大小写不敏感、中文别名 (黄金/xau/soxl)、Autocomplete、多头挂单 vs 空头 R1/S1 切换、盘前旧 VWAP 标注、走廊偏离、未知代码优雅建议；
3. /vix 恐慌矩阵 + 策略 A/B + 跨市场流动性 + OPEX 护盾，以及 /top5 抗跌领涨真龙头榜；
4. /ledger 空白就绪兜底与多空严格分账回放（全临时路径隔离）；
5. 缺少 DISCORD_BOT_TOKEN 时 status=0 优雅退出、四命令注册验证、零行情 API 导入与零裸 `---` 校验。
"""

import ast
import json
import os
import pathlib
import tempfile
import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

import discord

import discord_radar_bot as bot
import integrated_market_radar as radar
import signal_ledger


NY_TZ = ZoneInfo("America/New_York")


def _assert_clean_embed(testcase: unittest.TestCase, emb_dict: dict) -> None:
    testcase.assertIsInstance(emb_dict, dict)
    for key in ("title", "description"):
        txt = str(emb_dict.get(key) or "")
        for ln in txt.splitlines():
            testcase.assertNotEqual(ln.strip(), "---", f"Bare '---' found in embed {key}: {txt!r}")
    for fld in emb_dict.get("fields") or []:
        val = str(fld.get("value") or "")
        testcase.assertTrue(len(val) > 0, f"Empty embed field value for {fld.get('name')}")
        testcase.assertLessEqual(len(val), 1024, f"Field value > 1024 for {fld.get('name')}")
        for ln in val.splitlines():
            testcase.assertNotEqual(ln.strip(), "---", f"Bare '---' found in field {fld.get('name')}: {val!r}")
    # 验证可被真实 discord.py Embed.from_dict 无损反序列化
    emb_obj = discord.Embed.from_dict(emb_dict)
    testcase.assertTrue(len(str(emb_obj.title or "")) > 0)


def _build_full_79_pool_fixture(session_code: str = "REGULAR"):
    etf_map = radar.MONITORED_TARGETS["ETFS"]
    stock_map = radar.MONITORED_TARGETS["STOCKS"]
    assert len(etf_map) == 17 and len(stock_map) == 68

    macro_data = {}
    for idx, (tk, meta) in enumerate(etf_map.items()):
        is_inv = tk in ("SQQQ", "SOXS", "VIXY")
        base_px = 50.0 + idx * 10.0
        vwap_px = round(base_px * (0.985 if tk == "SOXL" else 1.015), 2)
        macro_data[tk] = {
            "name": meta["name"],
            "sub": meta["sub"],
            "cat": meta["cat"],
            "last": base_px,
            "active_price": round(base_px * (1.012 if tk == "SOXL" else 0.992), 2),
            "pct_change": 1.25 if tk == "SOXL" else -0.80,
            "ext_price": round(base_px * 1.018, 2) if session_code != "REGULAR" else 0.0,
            "ext_pct": 1.80 if session_code != "REGULAR" else 0.0,
            "effective_pct": 1.80 if session_code != "REGULAR" else (1.25 if tk == "SOXL" else -0.80),
            "session_tag": "盘前" if session_code == "PRE_MARKET" else "盘中",
            "vwap": vwap_px,
            "has_5m_intraday": True,
            "rsi": 44.0 if tk == "SOXL" else 52.0,
            "rsi_5m": 46.5 if tk == "SOXL" else 39.2,
            "rvol_5m": 1.35,
            "rs_20d": 6.4 if tk == "SOXL" else -1.8,
            "bias": 3.2 if tk == "SOXL" else -4.5,
            "fib_low": round(base_px * 0.92, 2),
            "fib_high": round(base_px * 0.98, 2),
            "is_pit": tk == "SOXL",
            "is_stop": tk == "QQQ",
            "is_momentum": tk == "SPY",
            "is_take_profit": False,
            "is_deep_pullback": False,
            "is_crash_halt": False,
            "is_cooling_halt": False,
            "is_inverse_hedge": is_inv,
            "broken_bearish": tk == "QQQ",
            "broken_rebound_ready": False,
            "optimal_limit": round(base_px * 0.995, 2) if tk != "QQQ" else 0.0,
            "entry_stop_loss": round(base_px * 0.945, 2) if tk != "QQQ" else round(base_px * 0.91, 2),
            "broken_r1": round(base_px * 1.05, 2),
            "broken_s1": round(base_px * 0.91, 2),
            "signal": "🟢 黄金坑右侧反转" if tk == "SOXL" else ("🔴 破位止损" if tk == "QQQ" else "🔵 多头加速"),
        }

    stocks_list = []
    for idx, (tk, meta) in enumerate(stock_map.items()):
        base_px = 80.0 + idx * 3.0
        is_bear_stock = tk in ("AMD", "MRVL")
        is_leader = tk in ("NVDA", "TSM", "AVGO", "MU", "GLW", "ASML")
        stocks_list.append({
            "ticker": tk,
            "name": meta["name"],
            "sub": meta["sub"],
            "cat": meta["cat"],
            "last": base_px,
            "active_price": round(base_px * (0.95 if is_bear_stock else 1.02), 2),
            "pct_change": -3.1 if is_bear_stock else (3.4 if is_leader else 0.6),
            "ext_price": round(base_px * 1.025, 2) if session_code != "REGULAR" else 0.0,
            "ext_pct": 2.50 if session_code != "REGULAR" else 0.0,
            "effective_pct": 2.50 if session_code != "REGULAR" else (-3.1 if is_bear_stock else (3.4 if is_leader else 0.6)),
            "session_tag": "盘前" if session_code == "PRE_MARKET" else "盘中",
            "vwap": round(base_px * (1.03 if is_bear_stock else 0.995), 2),
            "has_5m_intraday": True,
            "rsi": 34.0 if is_bear_stock else 56.0,
            "rsi_5m": 31.2 if is_bear_stock else 58.5,
            "rvol_5m": 1.45,
            "rs_20d": -7.5 if is_bear_stock else (12.0 + (idx % 7) if is_leader else 1.5),
            "bias": -11.2 if is_bear_stock else 4.8,
            "fib_low": round(base_px * 0.90, 2),
            "fib_high": round(base_px * 0.96, 2),
            "is_pit": tk == "NVDA",
            "is_stop": is_bear_stock,
            "is_momentum": is_leader and tk != "NVDA",
            "is_take_profit": False,
            "is_deep_pullback": False,
            "is_crash_halt": False,
            "is_cooling_halt": False,
            "is_inverse_hedge": False,
            "broken_bearish": is_bear_stock,
            "broken_rebound_ready": False,
            "optimal_limit": 0.0 if is_bear_stock else round(base_px * 0.99, 2),
            "entry_stop_loss": round(base_px * 0.92, 2),
            "broken_r1": round(base_px * 1.04, 2),
            "broken_s1": round(base_px * 0.88, 2),
            "signal": "🔴 破位止损" if is_bear_stock else ("🟢 黄金坑右侧反转" if tk == "NVDA" else "🔵 多头推进"),
        })

    vix_regime = {
        "as_of_date": "2026-11-20",
        "vix_spot": 31.20,
        "vix_pct": 8.40,
        "vxn_spot": 38.90,
        "vxn_pct": 9.10,
        "vxn_vix_spread": 7.70,
        "tech_fear_label": "🔥 科技/半导体极端去杠杆（VXN 显著高于大盘）",
        "vix3m_spot": 29.10,
        "vix_term_ratio": 1.072,
        "term_structure_state": "BACKWARDATION",
        "term_structure_cn": "期限倒挂 · 机构恐慌踩踏",
        "vvix_spot": 124.50,
        "tnx_yield": 4.42,
        "vix_10d_peak": 32.10,
        "vix_drawdown_from_peak_pct": 2.8,
        "vix_term_ratio_10d_peak": 1.080,
        "vix_state": "BACKWARDATION_BRAKE",
        "vix_hard_brake": True,
        "raw_bottom_signal": False,
        "vix_bottom_signal": False,
        "vix_bottom_premarket_preview": False,
        "pill_text": "🔴 VIX 31.2 · 倒挂预警(1.07)",
        "summary_cn": "机构恐慌倒挂踩踏期，严禁左侧接飞刀",
        "advice_cn": "倒挂期间大盘体制锁死 BEAR_DEFENSE，等待 VIX/VIX3M < 0.97 且回撤 >=5%。",
        "degraded": False,
    }
    liq = {
        "hyg_ief_ratio": 0.8214,
        "hyg_ief_1d_pct": -0.45,
        "hyg_ief_5d_pct": -1.32,
        "dxy_spot": 106.45,
        "dxy_1d_pct": 0.35,
        "dxy_5d_pct": 1.55,
        "usdjpy_spot": 152.30,
        "usdjpy_1d_pct": -0.60,
        "usdjpy_5d_pct": -1.10,
        "stress_level": "danger",
        "stress_flags": ["信用利差走阔", "美元急升收紧"],
        "badge_cn": "🔴 跨市场流动性收紧预警",
        "summary_cn": "信用利差走阔 + 美元急升收紧",
        "degraded": False,
    }
    weather_info = {
        "market_regime": "BEAR_DEFENSE",
        "market_regime_cn": "🔴 空头防守体制",
        "weather": "暴雨空仓",
        "desc": "纳指基准与半导体破位",
        "breadth_ma20_pct": 22.5,
        "vix_regime": vix_regime,
        "cross_market_liquidity": liq,
    }
    ai_predictions = {
        "by_ticker": {
            "SOXL": {
                "calibrated_win_rate_pct": 56.2,
                "model_raw_prob_pct": 54.0,
                "calibrated_short_win_rate_pct": 38.4,
                "model_raw_short_prob_pct": 40.0,
                "action": "🟢 低吸窗口打开",
                "short_action": "观望",
                "r1": 120.5,
                "s1": 96.0,
                "target_profit_price": 122.0,
            },
            "AMD": {
                "calibrated_win_rate_pct": 37.5,
                "model_raw_prob_pct": 49.0,
                "calibrated_short_win_rate_pct": 61.2,
                "model_raw_short_prob_pct": 58.0,
                "action": "🛡️ 暴雨空仓·严禁左侧接刀",
                "short_action": "🩸 空头占优·逢高做空",
                "r1": 92.8,
                "r2": 102.0,
                "s1": 79.0,
                "s2": 75.5,
                "target_profit_price": 92.8,
            },
        }
    }
    intraday_forecasts = {
        "by_ticker": {
            "SOXL": {
                "status": "ok",
                "pmh": 114.2,
                "pml": 107.1,
                "divergence": {
                    "status": "IN_CORRIDOR",
                    "latest_time": "14:30",
                    "slot_p25": 108.5,
                    "slot_p50": 110.8,
                    "slot_p75": 113.0,
                    "pct_vs_p50": 0.45,
                },
            },
            "AMD": {
                "status": "ok",
                "pmh": 112.0,
                "pml": 101.5,
                "divergence": {
                    "status": "BELOW_P25",
                    "latest_time": "14:30",
                    "slot_p25": 104.0,
                    "slot_p50": 106.2,
                    "slot_p75": 108.5,
                    "pct_vs_p50": -3.40,
                },
            },
        }
    }
    opex = {
        "active": True,
        "timing": "TODAY",
        "kind": "MONTHLY_OPEX",
        "badge": "OPEX 护盾",
        "headline": "⚠️ 月度 OPEX 期权到期日 · 警惕尾盘负 Gamma 剧烈波动",
        "detail": "到期换仓集中，防尾盘假突破与插针。",
        "next_opex_date": "2026-11-20",
        "days_to_opex": 0,
    }
    return macro_data, stocks_list, weather_info, vix_regime, liq, intraday_forecasts, ai_predictions, opex


class TestDiscordRadarBot(unittest.TestCase):
    def test_01_snapshot_atomic_write_and_79_ticker_coverage(self):
        macro_data, stocks_list, weather_info, vix_regime, liq, ip_res, ai_res, opex = _build_full_79_pool_fixture("REGULAR")
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_path = os.path.join(tmpdir, "latest_radar_snapshot.json")
            snap = radar.build_latest_radar_snapshot(
                macro_data=macro_data,
                stocks_data=stocks_list,
                weather_info=weather_info,
                vix_regime=vix_regime,
                cross_market_liquidity=liq,
                intraday_forecasts=ip_res,
                ai_predictions=ai_res,
                session_code="REGULAR",
                session_name="常规盘中",
                now_str="2026-11-20 14:30:00",
                now_et=datetime(2026, 11, 20, 14, 30, tzinfo=NY_TZ),
                opex_shield=opex,
                daily_sr_anchors={},
            )
            written = radar.write_latest_radar_snapshot(snap, snapshot_path=snap_path)
            self.assertTrue(os.path.exists(written))
            leftover_tmps = [fn for fn in os.listdir(tmpdir) if ".tmp." in fn]
            self.assertEqual(leftover_tmps, [])

            loaded = bot.load_radar_snapshot(snap_path)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["ticker_count"], 85)
            expected_pool = set(radar.MONITORED_TARGETS["ETFS"]) | set(radar.MONITORED_TARGETS["STOCKS"])
            self.assertIn("AEHR", expected_pool)
            self.assertEqual(set(loaded["tickers"].keys()), expected_pool)
            for idx_sym in ("^VIX", "^VXN", "^VIX3M", "^VVIX", "^TNX"):
                self.assertNotIn(idx_sym, loaded["tickers"])

            self.assertIn("倒挂", loaded["vix_regime"]["strategy_a_status"])
            self.assertIn("倒挂期绝对禁多", loaded["vix_regime"]["strategy_b_status"])
            self.assertEqual(len(loaded["resilient_leaders_top5"]), 5)
            leader_tickers = {x["ticker"] for x in loaded["resilient_leaders_top5"]}
            self.assertTrue(leader_tickers.isdisjoint({"SQQQ", "SOXS", "VIXY", "TLT", "GLD", "XAUUSD", "BTC-USD"}))
            self.assertEqual(loaded["tickers"]["AMD"]["corridor"]["status_cn"], "跌破下沿")
            self.assertEqual(loaded["tickers"]["SOXL"]["corridor"]["status_cn"], "贴合剧本")

    def test_02_check_command_fuzzy_autocomplete_and_stances(self):
        macro_data, stocks_list, weather_info, vix_regime, liq, ip_res, ai_res, opex = _build_full_79_pool_fixture("PRE_MARKET")
        snap = radar.build_latest_radar_snapshot(
            macro_data=macro_data,
            stocks_data=stocks_list,
            weather_info=weather_info,
            vix_regime=vix_regime,
            cross_market_liquidity=liq,
            intraday_forecasts=ip_res,
            ai_predictions=ai_res,
            session_code="PRE_MARKET",
            session_name="盘前交易",
            now_str="2026-11-20 08:15:00",
            now_et=datetime(2026, 11, 20, 8, 15, tzinfo=NY_TZ),
            opex_shield=opex,
            daily_sr_anchors={},
        )

        # Autocomplete 上限、关键词命中、大小写不敏感
        blank_choices = bot.build_autocomplete_choices("", snap)
        self.assertEqual(len(blank_choices), 25)
        for label, val in blank_choices:
            self.assertLessEqual(len(label), 100)
            self.assertTrue(len(val) > 0)

        self.assertEqual(bot.resolve_ticker("soxl", snap), "SOXL")
        self.assertEqual(bot.resolve_ticker("xau", snap), "XAUUSD")
        self.assertEqual(bot.resolve_ticker("黄金", snap), "XAUUSD")
        self.assertEqual(bot.resolve_ticker("比特币", snap), "BTC-USD")
        self.assertIsNone(bot.resolve_ticker("ZZZZZ_UNKNOWN", snap))

        # 多头窗 + 盘前扩展价 + 旧 VWAP 昨日参考标注 + 大白话诊断
        soxl_emb = bot.build_check_embed_dict("soxl", snap)
        _assert_clean_embed(self, soxl_emb)
        self.assertEqual(soxl_emb["color"], 0x10B981)
        soxl_text = json.dumps(soxl_emb, ensure_ascii=False)
        self.assertIn("一句话结论", soxl_text)
        self.assertIn("参考关注价", soxl_text)
        self.assertIn("防守止损线", soxl_text)
        self.assertIn("昨日参考", soxl_text)
        self.assertIn("盘前", soxl_text)
        self.assertIn("基本按正常预期节奏走", soxl_text)
        self.assertNotIn("BEAR_DEFENSE", soxl_text)

        # 空头防守视角：别手痒抄底 + 禁止出现挂单 + 弱于预期
        amd_emb = bot.build_check_embed_dict("AMD", snap)
        _assert_clean_embed(self, amd_emb)
        self.assertEqual(amd_emb["color"], 0xEF4444)
        amd_text = json.dumps(amd_emb, ensure_ascii=False)
        self.assertIn("一句话结论", amd_text)
        self.assertIn("别抄底", amd_text)
        self.assertIn("别手痒抄底", amd_text)
        self.assertIn("比预期弱很多", amd_text)
        self.assertNotIn("参考挂单", amd_text)
        self.assertNotIn("参考关注价", amd_text)
        self.assertNotIn("BEAR_DEFENSE", amd_text)

        # 中文别名 "黄金" 命中 XAUUSD
        xau_emb = bot.build_check_embed_dict("黄金", snap)
        _assert_clean_embed(self, xau_emb)
        self.assertIn("XAUUSD", xau_emb["title"])

        # 未知代码优雅提示
        unk_emb = bot.build_check_embed_dict("NONEXISTENT99", snap)
        _assert_clean_embed(self, unk_emb)
        self.assertEqual(unk_emb["color"], 0xF59E0B)
        self.assertIn("81", unk_emb["description"])

    def test_03_vix_and_top5_embeds_and_no_bare_hr(self):
        macro_data, stocks_list, weather_info, vix_regime, liq, ip_res, ai_res, opex = _build_full_79_pool_fixture("PRE_MARKET")
        vix_regime_preview = dict(vix_regime)
        vix_regime_preview.update({
            "vix_spot": 23.40,
            "vix_pct": -6.80,
            "vix_term_ratio": 0.942,
            "vix_state": "BOTTOM_PREMARKET_PREVIEW",
            "vix_hard_brake": False,
            "raw_bottom_signal": True,
            "vix_bottom_signal": False,
            "vix_bottom_premarket_preview": True,
            "pill_text": "🟡 VIX 23.4 · 盘前预热 (0.94)",
        })
        snap = radar.build_latest_radar_snapshot(
            macro_data=macro_data,
            stocks_data=stocks_list,
            weather_info=weather_info,
            vix_regime=vix_regime_preview,
            cross_market_liquidity=liq,
            intraday_forecasts=ip_res,
            ai_predictions=ai_res,
            session_code="PRE_MARKET",
            session_name="盘前交易",
            now_str="2026-11-20 08:30:00",
            now_et=datetime(2026, 11, 20, 8, 30, tzinfo=NY_TZ),
            opex_shield=opex,
            daily_sr_anchors={},
        )

        vix_emb = bot.build_vix_embed_dict(snap)
        _assert_clean_embed(self, vix_emb)
        self.assertEqual(vix_emb["color"], 0xF59E0B)
        vix_text = json.dumps(vix_emb, ensure_ascii=False)
        for token in (
            "一句话结论",
            "大盘恐慌",
            "科技股恐慌",
            "10年美债利率",
            "波段抄底",
            "日内抢反弹",
            "美东 09:30",
            "高收益债偏好（跌 = 资金在躲风险）",
            "美元指数",
            "日元",
            "期权到期日提醒",
        ):
            self.assertIn(token, vix_text)
        for bad in ("BEAR_DEFENSE", "信用利差", "期限矩阵"):
            self.assertNotIn(bad, vix_text)

        top5_emb = bot.build_top5_embed_dict(snap)
        _assert_clean_embed(self, top5_emb)
        self.assertEqual(top5_emb["color"], 0x10B981)
        self.assertIn("最抗跌的 5 只票", top5_emb["title"])
        self.assertIn("一句话结论", top5_emb["description"])

        empty_top5 = bot.build_top5_embed_dict({"resilient_leaders_top5": [], "updated_at_et": "2026-11-22 10:00:00"})
        _assert_clean_embed(self, empty_top5)
        self.assertIn("一句话结论", empty_top5["description"])

    def test_04_ledger_embed_empty_and_populated(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_ledger = os.path.join(tmpdir, "signal_ledger.json")

            # 空白状态不应创建文件，且展示「账本已就绪，从下周第一条实盘提醒开始自动记账复盘」
            empty_emb = bot.build_ledger_embed_dict(ledger_path=temp_ledger, snapshot={"updated_at_et": "2026-11-22 10:00:00"})
            _assert_clean_embed(self, empty_emb)
            self.assertFalse(os.path.exists(temp_ledger))
            self.assertIn("账本已就绪，从下周第一条实盘提醒开始自动记账复盘", empty_emb["description"])

            # 写入 1 笔做多成功 + 1 笔防守有效拦截（仅写入临时路径）
            now_et = datetime(2026, 11, 20, 10, 15, tzinfo=NY_TZ)
            signal_ledger.record_signal(
                "INTRADAY_5M_BUY", "NVDA", 140.0,
                timestamp_et=now_et, ledger_path=temp_ledger, allow_when_disabled=True,
            )
            signal_ledger.record_signal(
                "VIX_BACKWARDATION_BRAKE", "SPY", 600.0,
                timestamp_et=now_et, ledger_path=temp_ledger, allow_when_disabled=True,
            )
            doc = signal_ledger.load_ledger(temp_ledger)
            doc["signals"][0]["eval"].update({"ret_eod_pct": 2.40, "mae_pct": -0.50})
            doc["signals"][0]["status"] = "COMPLETE"
            doc["signals"][1]["eval"].update({"ret_eod_pct": -1.80, "mae_pct": -2.10})
            doc["signals"][1]["status"] = "COMPLETE"
            signal_ledger.save_ledger(doc, temp_ledger)

            pop_emb = bot.build_ledger_embed_dict(ledger_path=temp_ledger, snapshot={"updated_at_et": "2026-11-22 10:00:00"})
            _assert_clean_embed(self, pop_emb)
            pop_text = json.dumps(pop_emb, ensure_ascii=False)
            self.assertIn("一句话结论", pop_text)
            self.assertIn("做多提醒准不准", pop_text)
            self.assertIn("拦截有效率", pop_text)
            self.assertIn("100.0%", pop_text)
            self.assertIn("NVDA", pop_text)
            self.assertIn("SPY", pop_text)
            self.assertNotIn("BEAR_DEFENSE", pop_text)

    def test_05_missing_token_graceful_exit_and_security_hygiene(self):
        # 缺少 Token 时返回 0 且绝不抛异常
        rc = bot.main(env_override={})
        self.assertEqual(rc, 0)

        # 离线构建 Client 确认 11 个斜杠命令注册完毕 (含 /tech5)
        client = bot.RadarBotClient(guild_id="1569503976477433987")
        cmd_names = {c.name for c in client.tree.get_commands()}
        self.assertEqual(cmd_names, {"check", "vix", "def", "top5", "tech5", "ledger", "temp", "ai", "aichat", "copy", "mark"})

        # 静态安全审计：零外部行情 API 导入、零硬编码密钥/Webhook
        bot_src = pathlib.Path(bot.__file__).read_text(encoding="utf-8")
        tree = ast.parse(bot_src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden_imports = {"yfinance", "finnhub", "jin10_news_sentinel", "integrated_market_radar", "requests", "urllib"}
        self.assertTrue(imported.isdisjoint(forbidden_imports), f"Forbidden network/market imports in bot: {imported & forbidden_imports}")
        self.assertNotIn("discord.com/api/webhooks", bot_src)
        self.assertNotIn("MTU3Mzkz", bot_src)

    def test_06_qqq_overnight_thin_breakout_and_vwap_consistency(self):
        """回归验证 2026-11-26 23:37 ET QQQ 夜盘三项实盘问题：近端 R2、薄盘不计有效突破、非正规盘及站上均价线文案无自相矛盾。"""
        base_qqq = {
            "ticker": "QQQ",
            "name": "纳指100ETF",
            "cat": "大盘基准",
            "last": 633.93,
            "active_price": 650.07,
            "pct_change": -0.65,
            "ext_price": 650.07,
            "ext_pct": 2.55,
            "vwap": 620.08,
            "rs_20d": 0.0,
            "is_deep_pullback": True,
            "ai_long_prob": 46.9,
            "ai_raw_prob": 62.0,
            "ai_win_rate_capped_by_vix": True,
            "sr_breach_state": "R1_BROKEN",
            "anchor_s1": 620.00,
            "anchor_s2": 600.00,
            "anchor_sl": 592.00,
            "anchor_r1": 640.00,
            "anchor_r2": 657.53,
            "r1_source": "OPT_CALL_WALL",
            "r2_source": "NEAR_SWING_HIGH",
            "s1_source": "REAL_CHIPS",
            "s2_source": "REAL_CHIPS",
            "atr_pct": 0.0368,
        }
        vix_bear = {
            "vix_spot": 31.8,
            "vix_term_ratio": 1.12,
            "vix_state": "BACKWARDATION_BRAKE",
            "vix_hard_brake": True,
        }
        weather_bear = {"market_regime": "BEAR_DEFENSE", "weather": "暴雨空仓"}

        # 场景 A：美股夜盘（OVERNIGHT）薄盘 $650.07 > R1 $640.00，昨日 VWAP $620.08
        snap_overnight = radar.build_latest_radar_snapshot(
            macro_data={"QQQ": dict(base_qqq)},
            stocks_data=[],
            weather_info=weather_bear,
            vix_regime=vix_bear,
            session_code="OVERNIGHT",
            session_name="美股夜盘",
            now_str="2026-11-26 23:37:23",
            now_et=datetime(2026, 11, 26, 23, 37, 23, tzinfo=NY_TZ),
            ai_predictions={"by_ticker": {"QQQ": {"calibrated_win_rate_pct": 46.9, "model_raw_prob_pct": 62.0}}},
            intraday_forecasts={"by_ticker": {}},
            daily_sr_anchors={
                "QQQ": {
                    "anchor_s1": 620.00,
                    "anchor_s2": 600.00,
                    "anchor_sl": 592.00,
                    "anchor_r1": 640.00,
                    "anchor_r2": 657.53,
                    "r1_source": "OPT_CALL_WALL",
                    "r2_source": "NEAR_SWING_HIGH",
                    "s1_source": "REAL_CHIPS",
                    "s2_source": "REAL_CHIPS",
                }
            },
        )
        emb_on = bot.build_check_embed_dict("QQQ", snap_overnight)
        _assert_clean_embed(self, emb_on)
        txt_on = json.dumps(emb_on, ensure_ascii=False)
        self.assertIn("夜盘暂越原阻力 $640.00（薄盘不计有效突破，待正规盘放量站稳确认）", txt_on)
        self.assertIn("上方近端观察 **$657.53**", txt_on)
        self.assertNotIn("现转为支撑", txt_on)
        self.assertNotIn("已突破原阻力", txt_on)
        self.assertNotIn("等待股价站稳均价线", txt_on)
        self.assertNotIn("等股价放量站回均价线上方", txt_on)
        self.assertIn("当前为非正规盘（昨日均价线仅供参考）", txt_on)

        # 场景 B：正规盘（REGULAR），现价 $650.07 >= 实时均价线 $640.00，但受空头防守/AI胜率不足限制
        qqq_reg_above = dict(base_qqq)
        qqq_reg_above.update({"last": 650.07, "active_price": 650.07, "vwap": 640.00})
        snap_reg_above = dict(snap_overnight)
        snap_reg_above.update({"session_code": "REGULAR", "session_name": "美股盘中", "tickers": {"QQQ": qqq_reg_above}})
        emb_reg_above = bot.build_check_embed_dict("QQQ", snap_reg_above)
        _assert_clean_embed(self, emb_reg_above)
        txt_reg_above = json.dumps(emb_reg_above, ensure_ascii=False)
        self.assertNotIn("等待股价站稳均价线", txt_reg_above)
        self.assertNotIn("等股价放量站回均价线上方", txt_reg_above)
        self.assertIn("现价虽在均价线 $640.00 上方", txt_reg_above)
        self.assertIn("大盘空头防守", txt_reg_above)

        # 场景 C：正规盘（REGULAR），现价 $630.00 < 实时均价线 $640.00 -> 允许正常提示等待站稳均价线
        qqq_reg_below = dict(base_qqq)
        qqq_reg_below.update({"last": 630.00, "active_price": 630.00, "vwap": 640.00, "sr_breach_state": "IN_RANGE"})
        snap_reg_below = dict(snap_overnight)
        snap_reg_below.update({"session_code": "REGULAR", "session_name": "美股盘中", "tickers": {"QQQ": qqq_reg_below}})
        emb_reg_below = bot.build_check_embed_dict("QQQ", snap_reg_below)
        _assert_clean_embed(self, emb_reg_below)
        txt_reg_below = json.dumps(emb_reg_below, ensure_ascii=False)
        self.assertIn("等待股价站稳均价线 $640.00", txt_reg_below)

    def test_07_overnight_23x5_live_quotes_merge_and_corridor_label(self):
        """验证 OVERNIGHT_23X5 合并 live_quotes 实时夜盘价、不再误标常规盘中且正确标注上日波动带。"""
        snap_23x5 = {
            "session_code": "OVERNIGHT_23X5",
            "session_name": "官方夜盘 23/5",
            "market_regime": "BEAR_DEFENSE",
            "weather": "暴雨空仓",
            "vix_regime": {"vix_hard_brake": False},
            "tickers": {
                "SNDK": {
                    "ticker": "SNDK",
                    "name": "闪迪",
                    "sub": "独立上市NAND闪存与企业级SSD",
                    "cat": "闪存存储",
                    "price": 90.86,
                    "last": 90.86,
                    "pct_change": -11.32,
                    "ext_price": None,
                    "ext_pct": None,
                    "effective_pct": -11.32,
                    "session_tag": "🌙 ",
                    "vwap": 90.63,
                    "vwap_stale": True,
                    "rs_20d": -11.13,
                    "ai_long_win_rate_pct": 33.4,
                    "ai_long_raw_pct": 15.0,
                    "ai_short_win_rate_pct": 49.0,
                    "is_bear_defense_card": True,
                    "is_crash_halt": True,
                    "decision_stance": "BEAR",
                    "anchor_s1": 90.0,
                    "anchor_s2": 82.8,
                    "anchor_r1": 91.75,
                    "anchor_r2": 98.58,
                    "corridor": {"status": "ABOVE_P75", "pmh": 100.35, "pml": 94.24},
                }
            },
        }
        # 场景 1：新格式 live_quotes (ep/ec)
        lq_new = {"session": "OVERNIGHT_23X5", "q": {"SNDK": {"p": 90.86, "c": -11.32, "ep": 92.9, "ec": 2.25}}}
        emb_new = bot.build_check_embed_dict("SNDK", snap_23x5, live_quotes=lq_new)
        _assert_clean_embed(self, emb_new)
        txt_new = json.dumps(emb_new, ensure_ascii=False)
        self.assertIn("夜盘 **$92.90**（夜盘 +2.25%，薄盘供参考）｜上日正规盘收 **$90.86**（-11.32%）", txt_new)
        self.assertNotIn("常规盘中", txt_new)
        self.assertNotIn("走势很强", txt_new)
        self.assertIn("上日波动带", txt_new)
        self.assertIn("上日参考 · 开盘重置", txt_new)
        self.assertIn("上日盘前高 $100.35 / 上日盘前低 $94.24", txt_new)

        # 场景 2：旧格式 live_quotes (未拆 ep/ec，p 直接给夜盘最新价)
        lq_old = {"session": "OVERNIGHT_23X5", "q": {"SNDK": {"p": 92.9, "c": -9.33}}}
        emb_old = bot.build_check_embed_dict("SNDK", snap_23x5, live_quotes=lq_old)
        _assert_clean_embed(self, emb_old)
        txt_old = json.dumps(emb_old, ensure_ascii=False)
        self.assertIn("夜盘 **$92.90**（夜盘 +2.25%，薄盘供参考）｜上日正规盘收 **$90.86**（-11.32%）", txt_old)
        self.assertNotIn("常规盘中", txt_old)

    def test_08_snapshot_and_live_quotes_mtime_cache(self):
        """验证 load_radar_snapshot 与 _load_live_quotes_safe 在文件未变时命中内存缓存，变更后自动刷新。"""
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "snap.json")
            lq = os.path.join(td, "lq.json")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"session_code": "REGULAR", "tickers": {"NVDA": {"last": 130.0}}}, f)
            with open(lq, "w", encoding="utf-8") as f:
                json.dump({"session": "REGULAR", "q": {"NVDA": {"p": 130.5}}}, f)

            s1 = bot.load_radar_snapshot(sp)
            s2 = bot.load_radar_snapshot(sp)
            self.assertIsNotNone(s1)
            self.assertIs(s1, s2)

            q1 = bot._load_live_quotes_safe(lq)
            q2 = bot._load_live_quotes_safe(lq)
            self.assertIs(q1, q2)

            # 改写大小不同的新内容 -> 自动失效并加载新值
            with open(sp, "w", encoding="utf-8") as f:
                json.dump({"session_code": "PRE_MARKET", "tickers": {"NVDA": {"last": 131.25}}}, f)
            with open(lq, "w", encoding="utf-8") as f:
                json.dump({"session": "PRE_MARKET", "q": {"NVDA": {"p": 131.25, "ep": 134.5}}}, f)

            s3 = bot.load_radar_snapshot(sp)
            q3 = bot._load_live_quotes_safe(lq)
            self.assertEqual(s3["session_code"], "PRE_MARKET")
            self.assertAlmostEqual(q3["q"]["NVDA"]["ep"], 134.5, places=2)

    def test_09_aichat_general_qa_and_daily_quota_guard(self):
        """验证 /aichat 通用 DeepSeek 问答、空输入保护、每日配额拦截以及失败不扣额度。"""
        bot.reset_aichat_daily_quota()
        try:
            # 1) 空问题保护，0 次 API 调用
            calls = []

            def fake_post(url, headers, payload, timeout):
                calls.append((url, headers, payload, timeout))
                return 200, json.dumps({"choices": [{"message": {"content": "2026年海力士完成40万亿韩元回购，美光禁令12月解禁。"}}]})

            def fake_search(queries):
                return [
                    {"title": "SK Hynix Completes 40 Trillion Won Share Buyback in Oct 2026", "date": "2026-10-21", "snippet": "Largest ever buyback."},
                    {"title": "Micron $35.16B Buyback Restriction Ends Dec 9 2026", "date": "2026-12-09", "snippet": "CHIPS Act cap expires."},
                ]

            def fake_quote(symbols):
                return [
                    {"symbol": "MU", "name": "Micron", "price": 100.0, "day_chg_pct": 1.2, "high_52w": 120.0, "high_52w_date": "2026-10-01", "drawdown_from_52w_high_pct": -16.67, "ytd_pct": 15.0, "as_of_date": "2026-12-09"}
                ]

            r_empty = bot.handle_aichat_command_request(
                "   ", env_override={"DEEPSEEK_API_KEY": "sk-mock-secret-xyz"}, http_post_fn=fake_post, search_fn=fake_search, quote_fn=fake_quote, daily_limit=2
            )
            self.assertFalse(r_empty["ok"])
            self.assertEqual(r_empty["reason"], "empty_question")
            self.assertEqual(len(calls), 0)

            # 2) 正常问答成功（额度 1/2，校验 deepseek-flash + high + 行情与 Tavily 注入 + 零密钥泄露）
            r1 = bot.handle_aichat_command_request(
                "mu和海力士哪个回购最猛？",
                requester_name="zhuzhu",
                env_override={"DEEPSEEK_API_KEY": "sk-mock-secret-xyz", "TAVILY_API_KEY": "tvly-mock-canary-999"},
                http_post_fn=fake_post,
                search_fn=fake_search,
                quote_fn=fake_quote,
                daily_limit=2,
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["used"], 1)
            self.assertEqual(r1["limit"], 2)
            self.assertEqual(calls[0][2]["model"], "deepseek-flash")
            self.assertEqual(calls[0][2]["reasoning_effort"], "high")
            sent_prompt = calls[0][2]["messages"][1]["content"]
            self.assertIn("40 Trillion Won", sent_prompt)
            self.assertIn("实时权威行情与回撤数据", sent_prompt)
            self.assertIn("-16.67%", sent_prompt)
            emb_txt = json.dumps(r1["embed"], ensure_ascii=False)
            self.assertIn("40万亿韩元", emb_txt)
            self.assertIn("深度思考", emb_txt)
            self.assertIn("实时行情", emb_txt)
            self.assertIn("Tavily联网 2 条", emb_txt)
            self.assertIn("1/2", emb_txt)
            self.assertNotIn("sk-mock-secret-xyz", emb_txt)
            self.assertNotIn("tvly-mock-canary-999", emb_txt)

            # 3) 上游 HTTP 500 失败 -> 退还额度，仍保留 1/2
            def fake_err(url, headers, payload, timeout):
                return 500, "internal error"

            r_err = bot.handle_aichat_command_request(
                "测试失败退额度",
                env_override={"DEEPSEEK_API_KEY": "sk-mock-secret-xyz"},
                http_post_fn=fake_err,
                search_fn=fake_search,
                daily_limit=2,
            )
            self.assertFalse(r_err["ok"])
            self.assertEqual(r_err["reason"], "http_500")
            self.assertNotIn("sk-mock-secret-xyz", json.dumps(r_err["embed"], ensure_ascii=False))

            # 4) 再次成功用完第 2/2 个名额
            r2 = bot.handle_aichat_command_request(
                "第二个问题",
                env_override={"DEEPSEEK_API_KEY": "sk-mock-secret-xyz"},
                http_post_fn=fake_post,
                search_fn=fake_search,
                daily_limit=2,
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["used"], 2)

            # 5) 第 3 次超额拦截
            r3 = bot.handle_aichat_command_request(
                "超额问题",
                env_override={"DEEPSEEK_API_KEY": "sk-mock-secret-xyz"},
                http_post_fn=fake_post,
                search_fn=fake_search,
                daily_limit=2,
            )
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["reason"], "daily_limit_exceeded")
        finally:
            bot.reset_aichat_daily_quota()

    def test_10_def_command_embed_and_selloff_states(self):
        """验证 /def 极简卡片在 SEVERE/RECOVERING/MODERATE/NONE 下的显隐与 8789 同源回退（全程 Mock）。"""
        import discord_defensive_formatter as ddf

        base_df = {
            "available": True,
            "et_date": "2026-12-10",
            "session_code": "REGULAR",
            "score_pp": 3.79,
            "def_mean_pp": -0.42,
            "off_mean_pp": -4.21,
            "s2": -5.0,
            "s1": -3.2,
            "r1": 3.2,
            "r2": 5.5,
            "vix_scale": 1.05,
            "day_high": 4.50,
            "day_low": 3.64,
            "from_high_pp": -0.71,
            "from_low_pp": 0.15,
            "regime": "RESISTANCE_PULLBACK",
            "direction": "pullback",
            "severity": "warning",
            "action_hint": "防御遇阻回落（距日高 -0.71%p）· 恐慌缓和，忌盲目割肉",
            "def_components": [
                {"symbol": "VIXY", "pct": 8.02},
                {"symbol": "MRNA", "pct": -4.06},
                {"symbol": "KO", "pct": -1.72},
            ],
            "off_components": [
                {"symbol": "SOXL", "pct": -8.90},
                {"symbol": "NVDA", "pct": -4.31},
            ],
        }

        # 1. SEVERE -> 警示红 + 第4行系统性普跌
        p_sev = {
            "available": True,
            "updated_at_et": "2026-12-10 11:45:00",
            "session_code": "REGULAR",
            "defensive_factor": dict(base_df),
            "broad_selloff": {
                "level": "SEVERE",
                "trad_down_count": 7,
                "trad_total": 7,
                "trad_median_pct": -1.72,
                "tech_median_pct": -3.28,
            },
        }
        e_sev = bot.build_def_embed_dict(payload=p_sev)
        _assert_clean_embed(self, e_sev)
        self.assertEqual(e_sev["color"], 0xEF4444)
        self.assertIn("遇阻降级 ↓", e_sev["title"])
        lines_sev = e_sev["description"].splitlines()
        self.assertEqual(len(lines_sev), 4)
        self.assertIn("🚨", lines_sev[3])
        self.assertIn("S1/S2 易击穿禁抄底", lines_sev[3])
        self.assertIn("ZenoView · 芝诺视界", e_sev["footer"]["text"])

        # 2. RECOVERING -> warning 橙黄 + 第4行低开修复中
        p_rec = dict(p_sev)
        p_rec["broad_selloff"] = {
            "level": "RECOVERING",
            "trad_down_count": 6,
            "trad_total": 7,
            "trad_median_pct": -1.42,
            "tech_median_pct": -2.10,
        }
        e_rec = bot.build_def_embed_dict(payload=p_rec)
        _assert_clean_embed(self, e_rec)
        self.assertEqual(e_rec["color"], 0xF59E0B)
        lines_rec = e_rec["description"].splitlines()
        self.assertEqual(len(lines_rec), 4)
        self.assertIn("🟡", lines_rec[3])
        self.assertIn("低开修复中", lines_rec[3])

        # 3. MODERATE -> 第4行市场偏弱
        p_mod = dict(p_sev)
        p_mod["broad_selloff"] = {
            "level": "MODERATE",
            "trad_down_count": 5,
            "trad_total": 7,
            "trad_median_pct": -0.68,
            "tech_median_pct": -1.25,
        }
        e_mod = bot.build_def_embed_dict(payload=p_mod)
        _assert_clean_embed(self, e_mod)
        lines_mod = e_mod["description"].splitlines()
        self.assertEqual(len(lines_mod), 4)
        self.assertIn("市场偏弱", lines_mod[3])

        # 4. NONE -> 完全隐藏第4行（仅 3 行正文）
        p_none = dict(p_sev)
        p_none["broad_selloff"] = {"level": "NONE"}
        e_none = bot.build_def_embed_dict(payload=p_none)
        _assert_clean_embed(self, e_none)
        lines_none = e_none["description"].splitlines()
        self.assertEqual(len(lines_none), 3)
        self.assertNotIn("普跌", e_none["description"])
        self.assertNotIn("市场偏弱", e_none["description"])

        # 5. 验证 fetch_unified_macro_risk 同源优先 + 8789 不可达静默回退本地
        hit = ddf.fetch_unified_macro_risk(
            http_get_fn=lambda url, timeout: (200, json.dumps(p_sev, ensure_ascii=False))
        )
        self.assertEqual(hit["source"], "api_8789")
        self.assertEqual(hit["defensive_factor"]["score_pp"], 3.79)

        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "latest_radar_snapshot.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "updated_at_et": "2026-12-10 10:30:00",
                    "session_code": "REGULAR",
                    "vix_regime": {"vix_spot": 21.0},
                    "tickers": {"SPY": {"last": 710.0, "vwap": 712.0}, "QQQ": {"last": 640.0, "vwap": 643.0}},
                }, f)
            with open(os.path.join(td, "live_quotes.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "updated_et": "2026-12-10 10:32:00",
                    "session": "REGULAR",
                    "q": {
                        "KO": {"p": 95.0, "c": 0.4},
                        "PEP": {"p": 134.0, "c": 0.3},
                        "MCD": {"p": 280.0, "c": 0.2},
                        "LLY": {"p": 1380.0, "c": 0.1},
                        "VIXY": {"p": 20.0, "c": 3.0},
                        "SOXL": {"p": 35.0, "c": -2.5},
                        "SMH": {"p": 420.0, "c": -1.2},
                        "NVDA": {"p": 129.0, "c": -1.5},
                        "QQQ": {"p": 640.0, "c": -0.9},
                    },
                }, f)

            def _boom(_url, _timeout):
                raise OSError("8789 down")

            fb = ddf.fetch_unified_macro_risk(cache_dir=td, http_get_fn=_boom)
            self.assertTrue(fb["available"])
            self.assertEqual(fb["source"], "local_fallback")
            self.assertTrue(fb["defensive_factor"]["available"])

    def test_11_zenoview_bridge_us_cn_ooc_and_resilience(self):
        """验证 Discord /check 桥接：核心美股(含期权墙+AI+普跌警告)、池外美股、A股个股/ETF(¥且零$且不误触美股普跌)、503/超时降级与 Autocomplete。"""
        import discord_zenoview_bridge as dzb

        with tempfile.TemporaryDirectory() as td:
            static_dir = os.path.join(td, "zenoview_static")
            os.makedirs(static_dir, exist_ok=True)
            with open(os.path.join(static_dir, "universe_screener.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "items": [
                        {"symbol": "NVDA", "name": "英伟达", "sector": "科技", "asset_type": "stock", "zeno_score": 91, "tightness": 78, "stage": 2, "price": 135.5, "chg_1d": 2.4, "avg_dvol_20d": 2.5e10, "signal": "BUY"},
                        {"symbol": "AMD", "name": "超微", "sector": "科技", "asset_type": "stock", "zeno_score": 82, "tightness": 70, "stage": 2, "price": 152.0, "chg_1d": 1.1, "avg_dvol_20d": 8e9, "signal": None},
                    ]
                }, f)
            with open(os.path.join(static_dir, "cn_screener.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "items": [
                        {"symbol": "600519.SS", "name": "贵州茅台", "py": "gzmt", "sector": "食品饮料", "asset_type": "stock", "is_etf": False, "decimals": 2, "currency": "CNY", "zeno_score": 93, "tightness": 89, "stage": 2, "price": 1533.41, "chg_1d": 0.52, "avg_dvol_20d": 6.0e9, "signal": None},
                        {"symbol": "588200.SS", "name": "科创芯片ETF嘉实", "py": "kcxpetfjs", "sector": "半导体与算力ETF", "asset_type": "etf", "is_etf": True, "decimals": 3, "currency": "CNY", "zeno_score": 43, "tightness": 70, "stage": 4, "price": 0.903, "chg_1d": -4.65, "avg_dvol_20d": 4.1e9, "signal": "SELL"},
                    ]
                }, f)
            with open(os.path.join(static_dir, "cn_symbol_directory.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "items": [
                        ["600519.SS", "贵州茅台", "gzmt", 0],
                        ["588200.SS", "科创芯片ETF嘉实", "kcxpetfjs", 1],
                        ["600004.SS", "白云机场", "byjc", 0],
                    ]
                }, f)

            store = dzb.ZenoViewStaticStore(cache_dir=td, allow_remote_sync=False)

            # Autocomplete 验证（中文、拼音、池外美股、A股代码）
            for q_in, expected_val in (("茅台", "600519.SS"), ("gzmt", "600519.SS"), ("byjc", "600004.SS"), ("588200", "588200.SS"), ("RBLX", "RBLX"), ("三星", "SAMSUNG")):
                ch = dzb.build_zenoview_autocomplete_choices(q_in, store=store, limit=25)
                self.assertGreater(len(ch), 0, f"Empty autocomplete for {q_in}")
                self.assertLessEqual(len(ch), 25)
                for lbl, val in ch:
                    self.assertLessEqual(len(lbl), 100)
                    self.assertLessEqual(len(val), 100)
                self.assertIn(expected_val, [v for _, v in ch], f"{expected_val} missing in {ch} for {q_in}")

            def _make_chart(sym: str, px: float, prev_px: float, cur: str, dec: int, is_etf: bool, dn: str, sig="BUY"):
                return {
                    "symbol": sym,
                    "tf": "1d",
                    "meta": {"name": dn, "display_name": dn, "currency": cur, "decimals": dec, "is_etf": is_etf, "stage": 2, "zeno_score": 88},
                    "sr_ladder": {"r2": round(px * 1.08, dec), "r1": round(px * 1.03, dec), "s1": round(px * 0.96, dec), "sl": round(px * 0.93, dec), "s2": round(px * 0.90, dec), "hunt_zone": [round(px * 0.955, dec), round(px * 0.96, dec)], "buffer_pct": 0.55},
                    "bars": [
                        {"time": "2026-12-09", "open": prev_px, "high": prev_px * 1.01, "low": prev_px * 0.99, "close": prev_px, "dollar_vol": 2.1e9, "vol_color": "NEUTRAL", "ema10": prev_px, "signal": None, "checkup": {"good": [], "bad": []}},
                        {"time": "2026-12-10", "open": prev_px, "high": px * 1.01, "low": px * 0.98, "close": px, "dollar_vol": 3.5e9, "vol_color": "BLUE", "ema10": prev_px * 0.99, "signal": sig, "checkup": {"good": ["收盘站稳 10 日线", "放量上攻"], "bad": []}},
                    ],
                }

            macro_severe = {
                "available": True,
                "session_name": "🌙 官方夜盘 23/5",
                "updated_at_et": "2026-12-11 00:05:00",
                "broad_selloff": {"level": "SEVERE"},
            }

            def mock_http(url: str, timeout: float):
                if "symbol=NVDA" in url and "/api/chart" in url:
                    return 200, json.dumps(_make_chart("NVDA", 136.2, 132.0, "USD", 2, False, "英伟达", "BUY"))
                if "symbol=RBLX" in url and "/api/chart" in url:
                    return 200, json.dumps(_make_chart("RBLX", 58.4, 57.1, "USD", 2, False, "RBLX", None))
                if "symbol=600519.SS" in url and "/api/chart" in url:
                    return 200, json.dumps(_make_chart("600519.SS", 1533.41, 1525.52, "CNY", 2, False, "贵州茅台", "BUY"))
                if "symbol=588200.SS" in url and "/api/chart" in url:
                    return 200, json.dumps(_make_chart("588200.SS", 0.903, 0.947, "CNY", 3, True, "科创芯片ETF嘉实", "SELL"))
                if "symbol=NVDA" in url and "/api/options_wall" in url:
                    return 200, json.dumps({"symbol": "NVDA", "has_options": True, "call_wall": 145.0, "put_wall": 130.0, "call_wall_oi": 45000, "put_wall_oi": 38000, "exp_low": 129.5, "exp_high": 142.8, "straddle_pct": 4.9, "pcr_vol": 0.68, "expiry": "2026-12-18"})
                if "symbol=RBLX" in url and "/api/options_wall" in url:
                    return 200, json.dumps({"symbol": "RBLX", "has_options": False, "status": "no_options"})
                if "symbol=NVDA" in url and "/api/ai_prediction" in url:
                    return 200, json.dumps({"symbol": "NVDA", "covered": True, "long_win_rate": 64.2, "short_win_rate": 29.1, "long_target": 152.0, "long_stop": 127.0, "long_rr": 1.85})
                if "symbol=588200.SS" in url and "/api/ai_prediction" in url:
                    return 200, json.dumps({"symbol": "588200.SS", "covered": True, "long_win_rate": 51.2, "short_win_rate": 41.6, "long_target": 0.979, "long_stop": 0.899, "long_rr": 0.67})
                if "/api/ai_prediction" in url:
                    return 200, json.dumps({"covered": False})
                if "/api/macro_pulse" in url:
                    return 200, json.dumps(macro_severe)
                if "/api/cn_quotes" in url:
                    return 200, json.dumps({"market_status": "CLOSED", "hibernated": True, "quotes": {}})
                return 404, "{}"

            # 1. 核心美股 NVDA：含期权墙 + AI胜率 + S1普跌警告 + ZenoView 链接
            e_nvda = dzb.build_zenoview_check_embed_dict("英伟达", store=store, cache_dir=td, http_get_fn=mock_http)
            _assert_clean_embed(self, e_nvda)
            nvda_txt = e_nvda["description"] + "\n" + "\n".join(f["value"] for f in e_nvda["fields"])
            self.assertIn("NVDA · 英伟达", e_nvda["title"])
            self.assertIn("$136.20", nvda_txt)
            self.assertIn("CALL 墙压力", nvda_txt)
            self.assertIn("64.2%", nvda_txt)
            self.assertIn("全市场普跌 · S1 易击穿禁抄底", nvda_txt)
            self.assertIn("https://zenoview.app", nvda_txt)

            # 2. 池外美股 RBLX：优雅隐藏期权墙与 AI 卡片
            e_rblx = dzb.build_zenoview_check_embed_dict("RBLX", store=store, cache_dir=td, http_get_fn=mock_http)
            _assert_clean_embed(self, e_rblx)
            rblx_names = [f["name"] for f in e_rblx["fields"]]
            self.assertEqual(len(rblx_names), 1)
            self.assertIn("撑压天梯", rblx_names[0])
            self.assertIn("池外实时按需", e_rblx["description"])

            # 3. A股个股 贵州茅台 (通过 gzmt 拼音查)：2位 ¥、零 $、无期权墙、不误触美股普跌警告
            e_mt = dzb.build_zenoview_check_embed_dict("gzmt", store=store, cache_dir=td, http_get_fn=mock_http)
            _assert_clean_embed(self, e_mt)
            mt_all = e_mt["title"] + "\n" + e_mt["description"] + "\n" + "\n".join(f["name"] + f["value"] for f in e_mt["fields"])
            self.assertIn("600519.SS · 贵州茅台", e_mt["title"])
            self.assertIn("¥1533.41", mt_all)
            self.assertNotIn("$", mt_all)
            self.assertNotIn("CALL 墙", mt_all)
            self.assertNotIn("全市场普跌", mt_all)

            # 4. A股 ETF 588200：3位 ¥ (¥0.903)、零 $、AI 止盈也显示 3位 ¥0.979
            e_etf = dzb.build_zenoview_check_embed_dict("588200", store=store, cache_dir=td, http_get_fn=mock_http)
            _assert_clean_embed(self, e_etf)
            etf_all = e_etf["title"] + "\n" + e_etf["description"] + "\n" + "\n".join(f["name"] + f["value"] for f in e_etf["fields"])
            self.assertIn("¥0.903", etf_all)
            self.assertIn("¥0.979", etf_all)
            self.assertNotIn("$", etf_all)
            self.assertNotIn("全市场普跌", etf_all)

            # 5. 8789 503 繁忙 & 超时优雅降级
            e_busy = dzb.build_zenoview_check_embed_dict("NVDA", store=store, cache_dir=td, http_get_fn=lambda u, t: (503, "{}"))
            _assert_clean_embed(self, e_busy)
            self.assertIn("3 秒后重试", e_busy["description"])

            def _timeout_http(u, t):
                raise TimeoutError("timed out")

            e_to = dzb.build_zenoview_check_embed_dict("NVDA", store=store, cache_dir=td, http_get_fn=_timeout_http)
            _assert_clean_embed(self, e_to)
            self.assertIn("超时", e_to["title"])
            self.assertIn("已自动重试仍超时", e_to["description"])

            # 6. 冷拉首次 504 -> 自动重试第2次 200 成功恢复
            retry_calls = {"chart": 0}

            def _retry_504_then_200(u: str, t: float):
                if "symbol=600519.SS" in u and "/api/chart" in u:
                    retry_calls["chart"] += 1
                    if retry_calls["chart"] == 1:
                        return 504, '{"error":"upstream_timeout"}'
                    return 200, json.dumps(_make_chart("600519.SS", 1533.41, 1525.52, "CNY", 2, False, "贵州茅台", "BUY"))
                return mock_http(u, t)

            e_retry = dzb.build_zenoview_check_embed_dict("600519.SS", store=store, cache_dir=td, http_get_fn=_retry_504_then_200)
            _assert_clean_embed(self, e_retry)
            self.assertEqual(retry_calls["chart"], 2)
            self.assertIn("600519.SS · 贵州茅台", e_retry["title"])
            self.assertIn("¥1533.41", e_retry["description"])

            # 7. 双次 504 时优雅回退本地过期磁盘缓存 + 叠加实时 A 股开盘行情
            od_dir = os.path.join(td, "zenoview_ondemand")
            os.makedirs(od_dir, exist_ok=True)
            with open(os.path.join(od_dir, "chart_600519.SS_1d.json"), "w", encoding="utf-8") as f:
                json.dump(_make_chart("600519.SS", 1533.41, 1525.52, "CNY", 2, False, "贵州茅台", "BUY"), f)

            def _double_504_with_live_cn(u: str, t: float):
                if "/api/chart" in u:
                    return 504, '{"error":"upstream_timeout"}'
                if "/api/cn_quotes" in u:
                    return 200, json.dumps({"market_status": "OPEN", "quotes": {"600519.SS": {"p": 1545.0, "c": 1.5}}})
                return mock_http(u, t)

            e_stale = dzb.build_zenoview_check_embed_dict("600519.SS", store=store, cache_dir=td, http_get_fn=_double_504_with_live_cn)
            _assert_clean_embed(self, e_stale)
            self.assertIn("600519.SS · 贵州茅台", e_stale["title"])
            self.assertIn("¥1545.00", e_stale["description"])
            self.assertIn("A股盘中实时", e_stale["footer"]["text"])
            self.assertIn("缓存兜底", e_stale["footer"]["text"])

    def test_12_zenoview_top5_and_macro_alignment(self):
        """验证 /top5 美股/A股切换与 /vix + /temp 合并 8789 /api/macro_pulse 一致性。"""
        import discord_zenoview_bridge as dzb

        with tempfile.TemporaryDirectory() as td:
            static_dir = os.path.join(td, "zenoview_static")
            os.makedirs(static_dir, exist_ok=True)
            with open(os.path.join(static_dir, "universe_screener.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "items": [
                        {"symbol": "NVDA", "name": "NVDA", "sector": "科技", "asset_type": "stock", "zeno_score": 96, "tightness": 81, "stage": 2, "price": 135.5, "chg_1d": 2.4, "avg_dvol_20d": 2.5e10, "signal": "BUY"},
                        {"symbol": "SQQQ", "name": "SQQQ", "sector": "反向对冲", "asset_type": "inverse_etf", "zeno_score": 99, "tightness": 90, "stage": 2, "price": 12.0, "chg_1d": 3.0, "avg_dvol_20d": 1e9, "signal": "BUY"},
                    ]
                }, f)
            with open(os.path.join(static_dir, "cn_screener.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "items": [
                        {"symbol": "600519.SS", "name": "贵州茅台", "sector": "食品饮料", "asset_type": "stock", "is_etf": False, "decimals": 2, "currency": "CNY", "zeno_score": 93, "tightness": 89, "stage": 2, "price": 1533.41, "chg_1d": 0.52, "avg_dvol_20d": 6.0e9, "signal": None},
                        {"symbol": "588200.SS", "name": "科创芯片ETF嘉实", "sector": "半导体与算力ETF", "asset_type": "etf", "is_etf": True, "decimals": 3, "currency": "CNY", "zeno_score": 88, "tightness": 72, "stage": 2, "price": 0.903, "chg_1d": 1.25, "avg_dvol_20d": 4.1e9, "signal": "BUY"},
                    ]
                }, f)
            store = dzb.ZenoViewStaticStore(cache_dir=td, allow_remote_sync=False)

            top_us = dzb.build_zenoview_top5_embed_dict("US", store=store, cache_dir=td)
            _assert_clean_embed(self, top_us)
            self.assertIn("NVDA", top_us["description"])
            self.assertNotIn("SQQQ", top_us["description"])
            self.assertNotIn("NVDA NVDA", top_us["description"])

            top_cn = dzb.build_zenoview_top5_embed_dict("CN", store=store, cache_dir=td)
            _assert_clean_embed(self, top_cn)
            self.assertIn("贵州茅台", top_cn["description"])
            self.assertIn("¥1533.41", top_cn["description"])
            self.assertIn("¥0.903", top_cn["description"])
            self.assertNotIn("$", top_cn["description"])

            merged = dzb.merge_macro_pulse_into_snapshot(
                {"weather": "多云"},
                {
                    "available": True,
                    "updated_at_et": "2026-12-11 00:05:00",
                    "session_code": "OVERNIGHT_23X5",
                    "market_regime": "BEAR_DEFENSE",
                    "vix_regime": {"vix_spot": 26.2, "vxn_spot": 29.8, "vxn_vix_spread": 3.6, "vix_term_ratio": 1.02, "vix_state": "BACKWARDATION_BRAKE"},
                    "futures": {"nq": {"last": 25822.5, "pct_chg": -0.74, "vwap_diff_pct": -0.1}, "es": {"last": 7028.75, "pct_chg": -0.34, "vwap_diff_pct": -0.07}},
                    "market_temperature": {"macro_bubble_score": 12.0, "intraday_bubble_score": 8.0, "macro_bottom_score": 35.0, "intraday_bottom_score": 15.0, "headline_cn": "宏观防守"},
                },
                {"regime": {"score": 28, "light": "RED", "status_label": "防守为主"}},
            )
            e_vix = bot.build_vix_embed_dict(merged)
            e_temp = bot.build_temp_embed_dict(merged)
            _assert_clean_embed(self, e_vix)
            _assert_clean_embed(self, e_temp)
            self.assertIn("25,822.50", e_temp["fields"][0]["value"])
            self.assertEqual(merged["zenoview_regime"]["score"], 28)

    def test_14_public_guild_command_isolation_and_sync(self):
        """验证朋友群仅同步 check/vix/def/top5/tech5/temp/mark/aichat（8个），彻底隐藏并拦截 ledger/copy/ai。"""
        from types import SimpleNamespace

        parsed = bot.parse_guild_id_list("1578482387917217874, bad_id; 1578482387917217874 99887766")
        self.assertEqual(parsed, ["1578482387917217874", "99887766"])

        client = bot.RadarBotClient(
            guild_id="1569503976477433987",
            public_guild_ids=["1578482387917217874", "1569503976477433987"],
        )
        self.assertEqual(client.public_guild_ids, ["1578482387917217874"])

        prim_obj = discord.Object(id=1569503976477433987)
        client.tree.copy_global_to(guild=prim_obj)
        prim_cmds = {c.name for c in client.tree.get_commands(guild=prim_obj)}
        self.assertEqual(
            prim_cmds,
            {"check", "vix", "def", "top5", "tech5", "ledger", "temp", "copy", "mark", "ai", "aichat"},
        )

        pub_obj = client.apply_public_guild_scope("1578482387917217874")
        pub_cmds = {c.name for c in client.tree.get_commands(guild=pub_obj)}
        self.assertEqual(pub_cmds, bot.PUBLIC_GUILD_ALLOWED_COMMANDS)
        self.assertIn("tech5", pub_cmds)
        self.assertTrue(bot.PRIVATE_ONLY_COMMANDS.isdisjoint(pub_cmds))

        # 主群再次读取仍完整保留 11 个命令，绝不被朋友群隔离污染
        prim_cmds_after = {c.name for c in client.tree.get_commands(guild=prim_obj)}
        self.assertEqual(len(prim_cmds_after), 11)

        # 运行时 Guild 校验防御
        self.assertTrue(client._is_primary_guild_interaction(SimpleNamespace(guild_id=1569503976477433987)))
        self.assertFalse(client._is_primary_guild_interaction(SimpleNamespace(guild_id=1578482387917217874)))
        self.assertFalse(client._is_primary_guild_interaction(SimpleNamespace(guild_id=None)))

    def test_15_jin10_extra_webhook_broadcast_isolation(self):
        """验证金十新闻多群 Webhook 去重解析与隔离广播（朋友群失败绝不影响主群推送）。"""
        from unittest.mock import patch
        import jin10_news_sentinel as jns

        with patch.dict(
            os.environ,
            {
                "DISCORD_JIN10_WEBHOOK_URL": "https://discord.com/api/webhooks/111/primary",
                "DISCORD_JIN10_EXTRA_WEBHOOK_URLS": (
                    "https://discord.com/api/webhooks/111/primary,"
                    "https://discord.com/api/webhooks/222/friend1 ; invalid_url\n"
                    "https://discord.com/api/webhooks/222/friend1"
                ),
            },
            clear=False,
        ):
            extras = jns.get_jin10_extra_webhook_urls()
            self.assertEqual(extras, ["https://discord.com/api/webhooks/222/friend1"])

        sent_urls = []

        def fake_send(url, embed, username="金十·宏观快讯哨兵", timeout=3.0):
            sent_urls.append(url)
            if "friend_boom" in url:
                raise RuntimeError("friend webhook 500")
            return True

        sample_emb = {"title": "测试快讯", "description": "美联储维持利率不变"}
        with patch.object(jns, "send_discord_embed", side_effect=fake_send):
            ok = jns.broadcast_discord_embed(
                "https://discord.com/api/webhooks/111/primary",
                [
                    "https://discord.com/api/webhooks/222/friend_ok",
                    "https://discord.com/api/webhooks/333/friend_boom",
                ],
                sample_emb,
            )
        self.assertTrue(ok)
        self.assertEqual(
            sent_urls,
            [
                "https://discord.com/api/webhooks/111/primary",
                "https://discord.com/api/webhooks/222/friend_ok",
                "https://discord.com/api/webhooks/333/friend_boom",
            ],
        )

    def test_13_zenoview_bridge_crypto_spot_and_collision_safe_search(self):
        """验证 Discord /check 加密货币现货解析、BTC/ETH 防撞车、BNB/SOL/ZEC 自动映射、无期权墙与不误触美股普跌。"""
        import discord_zenoview_bridge as dzb

        with tempfile.TemporaryDirectory() as td:
            store = dzb.ZenoViewStaticStore(cache_dir=td, allow_remote_sync=False)

            # 中文别名与代码解析
            for q_in, expected in (
                ("比特币", "BTC-USD"),
                ("以太坊", "ETH-USD"),
                ("币安币", "BNB-USD"),
                ("索拉纳", "SOL-USD"),
                ("BNB", "BNB-USD"),
                ("sol", "SOL-USD"),
                ("ZEC", "ZEC-USD"),
                ("BTC-USD", "BTC-USD"),
                ("zecusdt", "ZEC-USD"),
            ):
                self.assertEqual(dzb.resolve_zenoview_symbol(q_in, store=store), expected)

            # Autocomplete: btc 同时展示 BTC-USD 现货与 BTC 美股 ETF；sol 置顶 SOL-USD
            btc_choices = dzb.build_zenoview_autocomplete_choices("btc", store=store, limit=25)
            btc_vals = [v for _, v in btc_choices]
            self.assertIn("BTC-USD", btc_vals)
            self.assertIn("BTC", btc_vals)
            sol_choices = dzb.build_zenoview_autocomplete_choices("sol", store=store, limit=25)
            self.assertEqual(sol_choices[0][1], "SOL-USD")

            def mock_crypto_http(url: str, timeout: float):
                if "/api/options_wall" in url or "/api/ai_prediction" in url:
                    raise AssertionError(f"Unexpected US-only call for crypto: {url}")
                if "symbol=SOL-USD" in url and "/api/chart" in url:
                    return 200, json.dumps({
                        "symbol": "SOL-USD",
                        "tf": "1d",
                        "meta": {"name": "索拉纳 (SOL)", "display_name": "索拉纳 (SOL)", "currency": "USD", "decimals": 2, "market": "CRYPTO", "stage": 2, "zeno_score": 78},
                        "sr_ladder": {"r2": 225.0, "r1": 210.0, "s1": 185.0, "sl": 176.0, "s2": 168.0, "hunt_zone": [183.98, 185.0], "buffer_pct": 0.55},
                        "bars": [
                            {"time": "2026-12-09", "open": 190.0, "high": 195.0, "low": 188.0, "close": 192.0, "dollar_vol": 1.8e9, "vol_color": "NEUTRAL", "ema10": 188.0, "signal": None, "checkup": {"good": [], "bad": []}},
                            {"time": "2026-12-10", "open": 192.0, "high": 201.0, "low": 191.0, "close": 198.5, "dollar_vol": 2.6e9, "vol_color": "BLUE", "ema10": 190.2, "signal": "BUY", "checkup": {"good": ["收盘站稳 10 日线", "放量上攻"], "bad": []}},
                        ],
                    })
                if "symbol=SOL-USD" in url and "/api/quote" in url:
                    return 200, json.dumps({"symbol": "SOL-USD", "p": 201.25, "c": 4.82, "currency": "USD", "decimals": 2, "market": "CRYPTO", "source": "BINANCE_SPOT"})
                if "/api/macro_pulse" in url:
                    return 200, json.dumps({"available": True, "broad_selloff": {"level": "SEVERE"}})
                return 404, "{}"

            e_sol = dzb.build_zenoview_check_embed_dict("SOL", store=store, cache_dir=td, http_get_fn=mock_crypto_http)
            _assert_clean_embed(self, e_sol)
            sol_all = e_sol["title"] + "\n" + e_sol["description"] + "\n" + "\n".join(f["name"] + f["value"] for f in e_sol["fields"])
            self.assertIn("SOL-USD · 索拉纳 (SOL)", e_sol["title"])
            self.assertIn("$201.25", sol_all)
            self.assertIn("+4.82%", sol_all)
            self.assertIn("币安 24H 现货", sol_all)
            self.assertNotIn("CALL 墙", sol_all)
            self.assertNotIn("全市场普跌", sol_all)

    def test_16_hard_tech_top5_bottom5_embed_scope_and_fusion(self):
        """验证 AI硬科技红黑榜：融合 Screener + 雷达独占股 (BE/CRWV/NBIS/APLD)，剔除非科技/传统军工/反向ETF，并输出无重叠最强5 vs 最弱5。"""
        import discord_zenoview_bridge as dzb

        with tempfile.TemporaryDirectory() as td:
            static_dir = os.path.join(td, "zenoview_static")
            os.makedirs(static_dir, exist_ok=True)
            universe_items = [
                {"symbol": "MU", "name": "Micron", "asset_type": "stock", "price": 118.5, "chg_1d": 3.4, "chg_1m": 18.0, "zeno_score": 95, "rs_rating": 92, "stage": 2, "avg_dvol_20d": 2e9, "signal": "BUY"},
                {"symbol": "SNDK", "name": "SanDisk", "asset_type": "stock", "price": 62.1, "chg_1d": 2.1, "chg_1m": 15.0, "zeno_score": 91, "rs_rating": 88, "stage": 2, "avg_dvol_20d": 5e8},
                {"symbol": "LITE", "name": "Lumentum", "asset_type": "stock", "price": 94.0, "chg_1d": 4.2, "chg_1m": 22.0, "zeno_score": 89, "rs_rating": 90, "stage": 2, "avg_dvol_20d": 4e8},
                {"symbol": "LRCX", "name": "Lam Research", "asset_type": "stock", "price": 84.3, "chg_1d": 1.8, "chg_1m": 12.0, "zeno_score": 87, "rs_rating": 84, "stage": 2, "avg_dvol_20d": 1e9},
                {"symbol": "RKLB", "name": "Rocket Lab", "asset_type": "stock", "price": 26.8, "chg_1d": 5.1, "chg_1m": 24.0, "zeno_score": 86, "rs_rating": 89, "stage": 2, "avg_dvol_20d": 6e8},
                {"symbol": "VST", "name": "Vistra", "asset_type": "stock", "price": 142.0, "chg_1d": 1.2, "chg_1m": 6.0, "zeno_score": 82, "rs_rating": 78, "stage": 2, "avg_dvol_20d": 9e8},
                {"symbol": "NVDA", "name": "NVIDIA", "asset_type": "stock", "price": 136.0, "chg_1d": 0.9, "chg_1m": 8.0, "zeno_score": 80, "rs_rating": 81, "stage": 2, "avg_dvol_20d": 3e10},
                {"symbol": "INTC", "name": "Intel", "asset_type": "stock", "price": 20.1, "chg_1d": -2.4, "chg_1m": -14.0, "zeno_score": 28, "rs_rating": 18, "stage": 4, "avg_dvol_20d": 8e8},
                {"symbol": "SMCI", "name": "Supermicro", "asset_type": "stock", "price": 32.4, "chg_1d": -3.1, "chg_1m": -19.0, "zeno_score": 24, "rs_rating": 15, "stage": 4, "avg_dvol_20d": 7e8},
                # 以下低成交额/低换手标的必须被过滤（即使分数高）
                {"symbol": "GSAT", "name": "Globalstar", "asset_type": "stock", "price": 86.5, "chg_1d": 1.0, "chg_1m": 15.0, "zeno_score": 98, "rs_rating": 95, "stage": 2, "avg_dvol_20d": 68_000_000},
                {"symbol": "SLAB", "name": "Silicon Labs", "asset_type": "stock", "price": 225.0, "chg_1d": 1.0, "chg_1m": 15.0, "zeno_score": 97, "rs_rating": 94, "stage": 2, "avg_dvol_20d": 103_000_000},
                {"symbol": "MPWR", "name": "Monolithic", "asset_type": "stock", "price": 1358.0, "chg_1d": 1.0, "chg_1m": 15.0, "zeno_score": 96, "rs_rating": 93, "stage": 2, "avg_dvol_20d": 1_072_000_000},
                # 以下三只不应混入硬科技赛道榜
                {"symbol": "KO", "name": "Coca-Cola", "asset_type": "stock", "price": 68.0, "chg_1d": 0.5, "chg_1m": 2.0, "zeno_score": 99, "rs_rating": 99, "stage": 2, "avg_dvol_20d": 1e9},
                {"symbol": "LMT", "name": "Lockheed", "asset_type": "stock", "price": 510.0, "chg_1d": 0.2, "chg_1m": 1.0, "zeno_score": 98, "rs_rating": 95, "stage": 2, "avg_dvol_20d": 1e9},
                {"symbol": "SOXS", "name": "Direxion 3x Bear", "asset_type": "inverse_etf", "price": 12.0, "chg_1d": -8.0, "chg_1m": -30.0, "zeno_score": 1, "rs_rating": 1, "stage": 4, "avg_dvol_20d": 1e9},
            ]
            with open(os.path.join(static_dir, "universe_screener.json"), "w", encoding="utf-8") as f:
                json.dump({"items": universe_items}, f)
            with open(os.path.join(static_dir, "market_overview.json"), "w", encoding="utf-8") as f:
                json.dump({"regime": {"score": 52}}, f)
            with open(os.path.join(static_dir, "cn_screener.json"), "w", encoding="utf-8") as f:
                json.dump({"items": []}, f)
            with open(os.path.join(static_dir, "cn_symbol_directory.json"), "w", encoding="utf-8") as f:
                json.dump({"items": []}, f)

            radar_snap = {
                "session_code": "PRE_MARKET",
                "tickers": {
                    "MU": {"last": 118.5, "ext_price": 120.2, "ext_pct": 1.43, "session_tag": "盘前", "rs_20d": 12.0, "is_crash_halt": True},
                    "BE": {"last": 176.61, "ext_price": 179.15, "ext_pct": 1.44, "session_tag": "盘前", "rs_20d": -0.94, "bias_ma50": -14.12, "rsi_14": 44.3, "is_cooling_halt": True},
                    "CRWV": {"last": 39.56, "ext_price": 40.38, "ext_pct": 2.07, "session_tag": "盘前", "rs_20d": -18.47, "bias_ma50": -28.16, "rsi_14": 38.2, "is_crash_halt": True},
                    "NBIS": {"last": 84.35, "ext_price": 86.47, "ext_pct": 2.51, "session_tag": "盘前", "rs_20d": -20.14, "bias_ma50": -38.77, "rsi_14": 37.8, "is_cooling_halt": True},
                    "APLD": {"last": 10.32, "ext_price": 10.48, "ext_pct": 1.55, "session_tag": "盘前", "rs_20d": -28.27, "bias_ma50": -38.30, "rsi_14": 33.5, "is_crash_halt": True},
                },
            }

            store = dzb.ZenoViewStaticStore(cache_dir=td, allow_remote_sync=False)
            emb = dzb.build_zenoview_tech_rank_embed_dict(store=store, cache_dir=td, snapshot=radar_snap)
            _assert_clean_embed(self, emb)
            self.assertEqual(len(emb["fields"]), 2)
            top_txt = emb["fields"][0]["value"]
            weak_txt = emb["fields"][1]["value"]
            all_txt = emb["title"] + "\n" + emb["description"] + "\n" + top_txt + "\n" + weak_txt

            for sym in ("MU", "SNDK", "LITE", "LRCX", "RKLB"):
                self.assertIn(sym, top_txt)
            for sym in ("CRWV", "NBIS", "APLD"):
                self.assertIn(sym, weak_txt)
            self.assertIn("盘前", weak_txt)
            for excluded in ("KO", "LMT", "SOXS", "GSAT", "SLAB", "MPWR"):
                self.assertNotIn(excluded, top_txt)
                self.assertNotIn(excluded, weak_txt)
            self.assertIn("均额", top_txt)
            self.assertIn("日均成交额 ≥ $2亿", emb["description"])
            self.assertLessEqual(len(top_txt), 1024)
            self.assertLessEqual(len(weak_txt), 1024)
            self.assertIn("BE/VST", all_txt)


if __name__ == "__main__":
    unittest.main()
