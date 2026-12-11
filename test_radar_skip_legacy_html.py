# -*- coding: utf-8 -*-
"""单元测试：RADAR_SKIP_LEGACY_HTML=1 无头数据模式（跳过旧版 HTML 渲染与推送，保留核心快照与 ML 判定）。"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

WORKSPACE_DIR = os.path.dirname(os.path.abspath(__file__))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

import integrated_market_radar as radar


class TestRadarSkipLegacyHtml(unittest.TestCase):
    def test_01_env_flag_parsing(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RADAR_SKIP_LEGACY_HTML", None)
            self.assertFalse(radar._skip_legacy_html_enabled())

            os.environ["RADAR_SKIP_LEGACY_HTML"] = "0"
            self.assertFalse(radar._skip_legacy_html_enabled())

            for truthy in ("1", "true", "TRUE", "yes", "on"):
                os.environ["RADAR_SKIP_LEGACY_HTML"] = truthy
                self.assertTrue(radar._skip_legacy_html_enabled())

    def test_02_headless_skips_html_render_but_writes_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            snap_file = os.path.join(td, "latest_radar_snapshot.json")
            with mock.patch.dict(os.environ, {"RADAR_SKIP_LEGACY_HTML": "1"}), \
                 mock.patch.object(radar, "generate_macro_radar_html") as m_macro, \
                 mock.patch.object(radar, "generate_stocks_radar_html") as m_stocks, \
                 mock.patch.object(radar, "build_futu_terminal_html") as m_futu, \
                 mock.patch.object(radar, "sync_live_prices_to_predict_html") as m_pred_sync:

                r1 = radar._maybe_render_legacy_overview_html(
                    macro_data={},
                    weather_info={},
                    history_dict={},
                    stocks_sorted=[],
                    now_str="2026-12-11 09:00:00 ET",
                    has_realtime=True,
                    cross_market_liquidity={},
                    market_temperature={},
                    ai_commentary={},
                    apac_doc={},
                    vix_regime={},
                )
                r2 = radar._maybe_render_legacy_terminal_html(
                    stocks_sorted=[],
                    macro_data={},
                    weather_info={},
                    now_str="2026-12-11 09:00:00 ET",
                    has_realtime=True,
                    target_watchlist=[],
                    terminal_notifications=[],
                    session_code="PRE_MARKET",
                    session_name="盘前",
                    daily_sr_anchors={},
                    apac_doc={},
                    apac_ml_doc={},
                    apac_intraday_doc={},
                    round_idx=1,
                    is_first_run=True,
                    is_once=False,
                )
                self.assertFalse(r1)
                self.assertFalse(r2)
                self.assertEqual(m_macro.call_count, 0)
                self.assertEqual(m_stocks.call_count, 0)
                self.assertEqual(m_futu.call_count, 0)
                self.assertEqual(m_pred_sync.call_count, 0)

                snap_obj = radar.build_latest_radar_snapshot(
                    macro_data={"SPY": {"last": 690.0, "pct": 0.2}},
                    stocks_data=[{"ticker": "NVDA", "name": "英伟达", "last": 130.0, "pct": 1.1}],
                    weather_info={"market_regime": "RISK_ON"},
                    vix_regime={"vix_spot": 18.2},
                    cross_market_liquidity={},
                    intraday_forecasts=None,
                    session_code="PRE_MARKET",
                    session_name="盘前",
                    now_str="2026-12-11 09:00:00 ET",
                )
                written = radar.write_latest_radar_snapshot(snap_obj, snapshot_path=snap_file)
                self.assertEqual(written, snap_file)
                self.assertTrue(os.path.exists(snap_file))
                doc = json.loads(open(snap_file, encoding="utf-8").read())
                self.assertEqual(doc.get("ticker_count"), 2)
                self.assertIn("NVDA", doc.get("tickers", {}))

    def test_03_ml_refresh_ignores_retirement_predict_html_in_headless_mode(self):
        with tempfile.TemporaryDirectory() as td:
            dc_dir = os.path.join(td, "data_cache")
            os.makedirs(dc_dir, exist_ok=True)
            exp_us = radar._latest_closed_us_day_et().strftime("%Y-%m-%d")
            exp_btc = datetime.now(timezone.utc).date().strftime("%Y-%m-%d")

            with open(os.path.join(dc_dir, ".ml_panel_max_date"), "w", encoding="utf-8") as f:
                f.write(exp_us)
            with open(os.path.join(dc_dir, ".ml_btc_utc_date"), "w", encoding="utf-8") as f:
                f.write(exp_btc)
            # Legacy HTML file is now a static retirement page without `const timeCycleData`
            with open(os.path.join(td, "predict_radar_5y.html"), "w", encoding="utf-8") as f:
                f.write("<html><body>旧版看盘终端已正式停运</body></html>")

            ai_path = os.path.join(dc_dir, "latest_ai_predictions.json")
            with open(ai_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "time_cycle_projections": {
                            "SPY": {"history": [{"date": exp_us}]},
                            "BTC-USD": {"history": [{"date": "2026-12-06"}, {"date": exp_btc}]},
                        }
                    },
                    f,
                )

            with mock.patch.object(radar, "SCRATCH_DIR", td), \
                 mock.patch.dict(os.environ, {"RADAR_SKIP_LEGACY_HTML": "1"}), \
                 mock.patch.object(radar.subprocess, "run") as m_sub:
                radar.maybe_refresh_daily_ml_panel()
                self.assertEqual(m_sub.call_count, 0)

                # When AI JSON is stale, ML refresh still triggers properly
                with open(ai_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "time_cycle_projections": {
                                "SPY": {"history": [{"date": "2020-01-01"}]},
                                "BTC-USD": {"history": [{"date": "2026-12-06"}]},
                            }
                        },
                        f,
                    )
                m_sub.return_value = mock.MagicMock(returncode=0)
                radar.maybe_refresh_daily_ml_panel()
                self.assertEqual(m_sub.call_count, 1)


if __name__ == "__main__":
    unittest.main()
