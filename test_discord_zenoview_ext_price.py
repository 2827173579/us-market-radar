#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for extended-hours (PRE_MARKET / AFTER_HOURS / OVERNIGHT_23X5) price selection in discord_zenoview_bridge."""

import json
import os
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.abspath(os.path.dirname(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import discord_zenoview_bridge as dzb


def _make_check_bundle(sym: str, live_q: dict, session_code: str, last_close: float, s1: float, r1: float):
    return {
        "status": "ok",
        "symbol": sym,
        "chart": {
            "symbol": sym,
            "meta": {"name": sym, "stage": 4, "zeno_score": 45},
            "sr_ladder": {"s1": s1, "s2": s1 * 0.8, "sl": s1 * 0.94, "r1": r1, "r2": r1 * 1.2, "buffer_pct": 0.85},
            "bars": [
                {"time": "2026-12-10", "close": last_close * 1.05, "ema10": last_close * 1.02, "dollar_vol": 5e8},
                {"time": "2026-12-11", "close": last_close, "ema10": last_close * 1.02, "dollar_vol": 6e8},
            ],
        },
        "live_quote": live_q,
        "pool_row": {"price": last_close, "zeno_score": 45, "tightness": 38},
        "macro_pulse": {"session_code": session_code, "session_name": "🌅 盘前交易", "updated_at_et": "2026-12-14 05:45:00"},
    }


class TestDiscordZenoviewExtPrice(unittest.TestCase):
    def test_premarket_soxs_and_soxl_use_ep_and_ec_instead_of_friday_close(self):
        b_soxs = _make_check_bundle(
            "SOXS",
            {"p": 48.68, "c": -11.18, "ep": 49.75, "ec": 2.20, "_session": "PRE_MARKET"},
            "PRE_MARKET",
            48.62,
            41.73,
            53.13,
        )
        emb_s = dzb.build_zenoview_check_embed_dict("SOXS", bundle=b_soxs)
        desc_s = emb_s["description"]
        self.assertIn("盘前价", desc_s)
        self.assertIn("`$49.75`", desc_s)
        self.assertIn("`+2.20%`", desc_s)
        self.assertIn("收盘 `$48.68` `-11.18%`", desc_s)
        # S1 距离必须按盘前价 $49.75 计算: (41.73 / 49.75 - 1) * 100 = -16.1%（而非按 $48.68 算的 -14.3%）
        sr_val = emb_s["fields"][0]["value"]
        self.assertIn("-16.1%", sr_val)

        b_soxl = _make_check_bundle(
            "SOXL",
            {"p": 34.11, "c": 11.62, "ep": 33.40, "ec": -2.10, "_session": "PRE_MARKET"},
            "PRE_MARKET",
            33.73,
            30.45,
            36.62,
        )
        emb_l = dzb.build_zenoview_check_embed_dict("SOXL", bundle=b_soxl)
        desc_l = emb_l["description"]
        self.assertIn("盘前价", desc_l)
        self.assertIn("`$33.40`", desc_l)
        self.assertIn("`-2.10%`", desc_l)
        self.assertIn("收盘 `$34.11` `+11.62%`", desc_l)

    def test_regular_session_uses_regular_p_and_c_and_overnight_uses_ep(self):
        b_reg = _make_check_bundle(
            "SOXS",
            {"p": 48.68, "c": -11.18, "ep": 49.75, "ec": 2.20, "_session": "REGULAR"},
            "REGULAR",
            48.62,
            41.73,
            53.13,
        )
        desc_reg = dzb.build_zenoview_check_embed_dict("SOXS", bundle=b_reg)["description"]
        self.assertIn("**现价**：`$48.68`（`-11.18%`）", desc_reg)
        self.assertNotIn("盘前价", desc_reg)

        b_on = _make_check_bundle(
            "SOXL",
            {"p": 34.11, "c": 11.62, "ep": 33.10, "ec": -2.96, "_session": "OVERNIGHT_23X5"},
            "OVERNIGHT_23X5",
            33.73,
            30.45,
            36.62,
        )
        desc_on = dzb.build_zenoview_check_embed_dict("SOXL", bundle=b_on)["description"]
        self.assertIn("**夜盘价**：`$33.10`（`-2.96%`）", desc_on)

    def test_top5_prefers_ep_ec_during_premarket(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            static_dir = os.path.join(tmpdir, "zenoview_static")
            os.makedirs(static_dir, exist_ok=True)
            with open(os.path.join(static_dir, "universe_screener.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "items": [{
                        "symbol": "SOXL", "name": "3x Semi", "sector": "半导体", "asset_type": "etf",
                        "price": 34.11, "chg_1d": 11.62, "zeno_score": 88, "tightness": 70, "stage": 2, "avg_dvol_20d": 1e9,
                    }]
                }, f)
            with open(os.path.join(tmpdir, "live_quotes.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "session": "PRE_MARKET",
                    "q": {"SOXL": {"p": 34.11, "c": 11.62, "ep": 33.40, "ec": -2.10}},
                }, f)
            store = dzb.ZenoViewStaticStore(cache_dir=tmpdir, allow_remote_sync=False)
            emb = dzb.build_zenoview_top5_embed_dict("US", store=store, cache_dir=tmpdir)
            self.assertIn("盘前 `$33.40` (`-2.10%`)", emb["description"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
