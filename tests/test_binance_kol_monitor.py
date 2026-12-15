# -*- coding: utf-8 -*-
"""离线单元测试：binance_kol_monitor.py（拆单聚合、动作分类、冷启动防刷屏、增量去重）。"""

import unittest
from unittest.mock import patch

import binance_kol_monitor as bkm


class TestBinanceKolMonitor(unittest.TestCase):
    def test_01_extract_portfolio_id_and_action_classify(self):
        url = "https://www.binance.com/zh-CN/copy-trading/lead-details/5075281354358777856?timeRange=7D"
        self.assertEqual(bkm.extract_portfolio_id(url), "5075281354358777856")
        self.assertEqual(bkm.extract_portfolio_id("5075281354358777856"), "5075281354358777856")

        self.assertEqual(bkm.classify_order_action("BUY", "LONG")["code"], "OPEN_LONG")
        self.assertEqual(bkm.classify_order_action("SELL", "LONG", 100.0)["code"], "CLOSE_LONG")
        self.assertEqual(bkm.classify_order_action("SELL", "SHORT")["code"], "OPEN_SHORT")
        self.assertEqual(bkm.classify_order_action("BUY", "SHORT", -50.0)["code"], "CLOSE_SHORT")

    def test_02_twap_slice_aggregation(self):
        orders = [
            {"symbol": "NVDAUSDT", "baseAsset": "NVDA", "quoteAsset": "USDT", "side": "BUY", "positionSide": "LONG", "type": "MARKET", "executedQty": 1000.0, "avgPrice": 144.0, "totalPnl": 0.0, "orderUpdateTime": 1795626500000},
            {"symbol": "NVDAUSDT", "baseAsset": "NVDA", "quoteAsset": "USDT", "side": "BUY", "positionSide": "LONG", "type": "MARKET", "executedQty": 2000.0, "avgPrice": 144.3, "totalPnl": 0.0, "orderUpdateTime": 1795626530000},
            {"symbol": "牛来USDT", "baseAsset": "牛来", "quoteAsset": "USDT", "side": "SELL", "positionSide": "LONG", "type": "MARKET", "executedQty": 10000.0, "avgPrice": 0.045, "totalPnl": 500.0, "orderUpdateTime": 1795675360000},
        ]
        groups = bkm.aggregate_orders_for_alert(orders, merge_window_ms=120_000)
        self.assertEqual(len(groups), 2)
        nvda = groups[0]
        self.assertEqual(nvda["symbol"], "NVDAUSDT")
        self.assertEqual(nvda["fill_count"], 2)
        self.assertAlmostEqual(nvda["total_qty"], 3000.0, places=4)
        self.assertAlmostEqual(nvda["avg_price"], 144.2, places=4)
        self.assertAlmostEqual(nvda["total_notional"], 432600.0, places=2)

    def test_03_cold_start_and_incremental_dedupe(self):
        detail = {"nickname": "熬鹰资本", "marginBalance": "585950.85", "aumAmount": "8577636.45", "currentCopyCount": 1000, "maxCopyCount": 1000, "sharpRatio": "2.68", "positionShow": False}
        old_orders = [
            {"symbol": "牛来USDT", "baseAsset": "牛来", "quoteAsset": "USDT", "side": "SELL", "positionSide": "LONG", "type": "MARKET", "executedQty": 480192.0, "avgPrice": 0.0457336, "totalPnl": 1901.35, "orderUpdateTime": 1795675360878},
        ]
        new_order = {"symbol": "ETHUSDT", "baseAsset": "ETH", "quoteAsset": "USDT", "side": "SELL", "positionSide": "SHORT", "type": "MARKET", "executedQty": 50.0, "avgPrice": 3200.0, "totalPnl": 0.0, "orderUpdateTime": 1795680000000}

        state = {"schema_version": "binance-kol-v1", "kols": {}}
        kol_cfg = {"name": "熬鹰资本", "portfolio_id": "5075281354358777856", "webhook_url": "https://discord.com/api/webhooks/test/abc", "send_startup_card": True}
        sent_embeds = []

        def fake_post(session, url, embed, **kwargs):
            sent_embeds.append(embed)
            return True

        with patch.object(bkm, "fetch_kol_detail", return_value=detail), \
             patch.object(bkm, "fetch_kol_order_history", return_value=old_orders), \
             patch.object(bkm, "post_discord_embed", side_effect=fake_post):
            # 第1轮冷启动：仅发 1 张上线基线卡，绝不把历史单当新单发
            r1 = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
            self.assertEqual(r1["status"], "initialized")
            self.assertEqual(r1["pushed"], 1)
            self.assertIn("监控已上线", sent_embeds[-1]["title"])

            # 第2轮相同历史数据：0 推送
            r2 = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
            self.assertEqual(r2["pushed"], 0)

        with patch.object(bkm, "fetch_kol_detail", return_value=detail), \
             patch.object(bkm, "fetch_kol_order_history", return_value=[new_order] + old_orders), \
             patch.object(bkm, "post_discord_embed", side_effect=fake_post):
            # 第3轮出现 1 笔 ETHUSDT 开空：精准推送 1 张开空卡片
            r3 = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
            self.assertEqual(r3["pushed"], 1)
            self.assertIn("开空 / 加空", sent_embeds[-1]["title"])
            self.assertIn("ETHUSDT", sent_embeds[-1]["title"])

            # 第4轮重复拉到同一笔 ETHUSDT：严格去重 0 推送
            r4 = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
            self.assertEqual(r4["pushed"], 0)

    def test_04_qwer22_dual_scope_cold_start_and_shared_cache(self):
        import json
        import tempfile
        import os

        leaders_doc = {
            "liuyuan_private": {
                "name": "鎏渊（私域）",
                "marginBalance": 353018.32,
                "positions": [
                    {"symbol": "BTCUSDT", "side": "SHORT", "quantity": "20", "entryPrice": "49688.09", "leverage": 69, "markPrice": "45400", "marginUsdt": 13160, "unrealizedPnl": 85761},
                    {"symbol": "NVDAUSDT", "side": "LONG", "quantity": "7500", "entryPrice": "145.44", "leverage": 19, "markPrice": "123.89", "marginUsdt": 48905, "unrealizedPnl": -161625},
                ],
            },
            "liuyuan": {
                "name": "鎏渊",
                "marginBalance": 824408.48,
                "positions": [
                    {"symbol": "BTCUSDT", "side": "SHORT", "quantity": "30", "entryPrice": "58220.94", "leverage": 49, "markPrice": "45400", "marginUsdt": 27748, "unrealizedPnl": 384628},
                ],
            },
        }

        sent = []
        fetch_cnt = {"n": 0}

        def fake_fetch(session, url=bkm.QWER22_LEADER_POSITIONS_URL, timeout=12):
            fetch_cnt["n"] += 1
            return leaders_doc

        def fake_post(session, url, embed, username=None, **kwargs):
            sent.append({"username": username, "embed": embed})
            return True

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "cfg.json")
            state_path = os.path.join(tmpdir, "state.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({
                    "poll_interval_seconds": 20,
                    "kols": [
                        {"id": "liuyuan_private", "name": "鎏渊 · 私域", "source": "qwer22_positions", "leader_key": "liuyuan_private", "account_scope": "private", "webhook_url": "https://discord.com/api/webhooks/test/shared", "enabled": True},
                        {"id": "liuyuan_public", "name": "鎏渊 · 公域", "source": "qwer22_positions", "leader_key": "liuyuan", "account_scope": "public", "webhook_url": "https://discord.com/api/webhooks/test/shared", "enabled": True},
                    ],
                }, f)

            with patch.object(bkm, "fetch_qwer22_leaders", side_effect=fake_fetch), \
                 patch.object(bkm, "post_discord_embed", side_effect=fake_post):
                res = bkm.run_once(cfg_path, state_path, dry_run=False)
                self.assertEqual(len(res), 2)
                self.assertEqual(fetch_cnt["n"], 1)  # 同轮共享缓存仅请求 1 次
                self.assertEqual(len(sent), 2)

                priv_card = sent[0]
                pub_card = sent[1]
                self.assertIn("私域", priv_card["username"])
                self.assertIn("🔒", priv_card["embed"]["title"])
                self.assertIn("私域", priv_card["embed"]["author"]["name"])
                self.assertIn("私域盘", priv_card["embed"]["footer"]["text"])

                self.assertIn("公域", pub_card["username"])
                self.assertIn("🌐", pub_card["embed"]["title"])
                self.assertIn("公域", pub_card["embed"]["author"]["name"])
                self.assertIn("公域盘", pub_card["embed"]["footer"]["text"])

                # 第2轮仓位未变：0 推送
                res2 = bkm.run_once(cfg_path, state_path, dry_run=False)
                self.assertEqual([r["pushed"] for r in res2], [0, 0])

    def test_05_qwer22_diff_open_add_reduce_close_and_empty_debounce(self):
        state = {"schema_version": "binance-kol-v1", "kols": {}}
        kol_cfg = {
            "id": "liuyuan_private",
            "name": "鎏渊 · 私域",
            "source": "qwer22_positions",
            "leader_key": "liuyuan_private",
            "account_scope": "private",
            "webhook_url": "https://discord.com/api/webhooks/test/shared",
            "send_startup_card": True,
        }
        sent = []

        def fake_post(session, url, embed, username=None, **kwargs):
            sent.append({"username": username, "embed": embed})
            return True

        snap1 = {
            "liuyuan_private": {
                "marginBalance": 350000.0,
                "positions": [
                    {"symbol": "BTCUSDT", "side": "SHORT", "quantity": "20", "entryPrice": "50000", "leverage": 69, "markPrice": "46000", "marginUsdt": 13000, "unrealizedPnl": 80000},
                    {"symbol": "ETHUSDT", "side": "SHORT", "quantity": "600", "entryPrice": "1500", "leverage": 69, "markPrice": "1400", "marginUsdt": 12000, "unrealizedPnl": 60000},
                ],
            }
        }
        # 变动：BTC 加仓 20->30, ETH 减仓 600->300, 新增 SOL LONG 500
        snap2 = {
            "liuyuan_private": {
                "marginBalance": 360000.0,
                "positions": [
                    {"symbol": "BTCUSDT", "side": "SHORT", "quantity": "30", "entryPrice": "48666.66", "leverage": 69, "markPrice": "46000", "marginUsdt": 19500, "unrealizedPnl": 80000},
                    {"symbol": "ETHUSDT", "side": "SHORT", "quantity": "300", "entryPrice": "1500", "leverage": 69, "markPrice": "1400", "marginUsdt": 6000, "unrealizedPnl": 30000},
                    {"symbol": "SOLUSDT", "side": "LONG", "quantity": "500", "entryPrice": "60", "leverage": 20, "markPrice": "60", "marginUsdt": 1500, "unrealizedPnl": 0},
                ],
            }
        }
        # 瞬时抖动全空数组：第1轮不触发平仓；第2轮恢复则 0 误报
        snap_empty = {"liuyuan_private": {"marginBalance": 360000.0, "positions": []}}
        # 正常单个清仓 SOL
        snap3 = {
            "liuyuan_private": {
                "marginBalance": 360000.0,
                "positions": [
                    {"symbol": "BTCUSDT", "side": "SHORT", "quantity": "30", "entryPrice": "48666.66", "leverage": 69, "markPrice": "46000", "marginUsdt": 19500, "unrealizedPnl": 80000},
                    {"symbol": "ETHUSDT", "side": "SHORT", "quantity": "300", "entryPrice": "1500", "leverage": 69, "markPrice": "1400", "marginUsdt": 6000, "unrealizedPnl": 30000},
                ],
            }
        }

        with patch.object(bkm, "post_discord_embed", side_effect=fake_post):
            with patch.object(bkm, "fetch_qwer22_leaders", return_value=snap1):
                r1 = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
                self.assertEqual(r1["pushed"], 1)

            with patch.object(bkm, "fetch_qwer22_leaders", return_value=snap2):
                r2 = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
                self.assertEqual(r2["pushed"], 3)
                titles = [x["embed"]["title"] for x in sent[-3:]]
                self.assertTrue(any("加仓做空" in t and "BTCUSDT" in t for t in titles))
                self.assertTrue(any("减仓平空" in t and "ETHUSDT" in t for t in titles))
                self.assertTrue(any("新开多单" in t and "SOLUSDT" in t for t in titles))

            # 全空抖动第1轮防抖拦截
            with patch.object(bkm, "fetch_qwer22_leaders", return_value=snap_empty):
                r_glitch = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
                self.assertEqual(r_glitch["status"], "empty_confirm_pending")
                self.assertEqual(r_glitch["pushed"], 0)

            # 下轮恢复正常 0 误报
            with patch.object(bkm, "fetch_qwer22_leaders", return_value=snap2):
                r_recover = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
                self.assertEqual(r_recover["pushed"], 0)

            # 单个清仓 SOL 立即触发
            with patch.object(bkm, "fetch_qwer22_leaders", return_value=snap3):
                r3 = bkm.poll_single_kol(None, kol_cfg, state, poll_interval=20)
                self.assertEqual(r3["pushed"], 1)
                self.assertIn("全部平多", sent[-1]["embed"]["title"])
                self.assertIn("SOLUSDT", sent[-1]["embed"]["title"])


if __name__ == "__main__":
    unittest.main()
