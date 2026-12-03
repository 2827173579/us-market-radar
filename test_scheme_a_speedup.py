import datetime
import pathlib
import unittest
from unittest import mock

import pandas as pd

import integrated_market_radar as imr


class TestSchemeASpeedup(unittest.TestCase):
    def setUp(self):
        imr.clear_daily_history_cache()

    def tearDown(self):
        imr.clear_daily_history_cache()

    def _sample_df(self, dates, closes):
        idx = pd.DatetimeIndex([pd.Timestamp(d) for d in dates])
        return pd.DataFrame(
            {
                "Open": closes,
                "High": [c + 1.0 for c in closes],
                "Low": [c - 1.0 for c in closes],
                "Close": closes,
                "Volume": [1_000_000] * len(closes),
            },
            index=idx,
        )

    def test_01_boundary_key_invalidates_on_us_0930_et_and_apac_opens_and_date_roll(self):
        # 2026-12-03 is EST (UTC-5): 09:29 ET = 14:29 UTC, 09:30 ET = 14:30 UTC
        k_pre_us = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 3, 14, 29, tzinfo=datetime.timezone.utc)
        )
        k_open_us = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 3, 14, 30, tzinfo=datetime.timezone.utc)
        )
        self.assertNotEqual(k_pre_us, k_open_us, "Must invalidate at 09:30 ET open")

        # KRX 09:00 KST = 00:00 UTC (23:59 UTC prev day vs 00:00 UTC)
        k_pre_krx = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 2, 23, 59, tzinfo=datetime.timezone.utc)
        )
        k_open_krx = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 3, 0, 0, tzinfo=datetime.timezone.utc)
        )
        self.assertNotEqual(k_pre_krx, k_open_krx, "Must invalidate at KRX 09:00 KST / UTC date roll")

        # CN/HK 09:30 CST = 01:30 UTC
        k_pre_cn = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 3, 1, 29, tzinfo=datetime.timezone.utc)
        )
        k_open_cn = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 3, 1, 30, tzinfo=datetime.timezone.utc)
        )
        self.assertNotEqual(k_pre_cn, k_open_cn, "Must invalidate at CN/HK 09:30 CST open")

        # US midnight ET date roll (04:59 UTC vs 05:00 UTC in EST)
        k_et_prev = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 3, 4, 59, tzinfo=datetime.timezone.utc)
        )
        k_et_next = imr._compute_daily_history_boundary_key(
            datetime.datetime(2026, 12, 3, 5, 0, tzinfo=datetime.timezone.utc)
        )
        self.assertNotEqual(k_et_prev, k_et_next, "Must invalidate on ET date roll")

    def test_02_daily_history_cache_hit_ttl_and_forced_boundary_invalidation(self):
        df_nvda = self._sample_df(["2026-12-02", "2026-12-03"], [135.0, 140.0])
        t_open = datetime.datetime(2026, 12, 3, 14, 35, tzinfo=datetime.timezone.utc)

        with mock.patch("integrated_market_radar.fetch_all_market_data", return_value={"NVDA": df_nvda}) as m_fetch:
            d1, hit1 = imr.fetch_all_market_data_cached(["NVDA"], now_utc=t_open, now_monotonic=1000.0)
            self.assertFalse(hit1)
            self.assertEqual(m_fetch.call_count, 1)

            # Mutating returned DataFrame must NOT pollute cache
            d1["NVDA"].iloc[-1, d1["NVDA"].columns.get_loc("Close")] = 999.0

            # 10 min later, same boundary -> cache hit with original value
            d2, hit2 = imr.fetch_all_market_data_cached(["NVDA"], now_utc=t_open, now_monotonic=1600.0)
            self.assertTrue(hit2)
            self.assertEqual(m_fetch.call_count, 1)
            self.assertAlmostEqual(float(d2["NVDA"]["Close"].iloc[-1]), 140.0)

            # 31 min later -> TTL expired -> refetch
            d3, hit3 = imr.fetch_all_market_data_cached(["NVDA"], now_utc=t_open, now_monotonic=2860.0)
            self.assertFalse(hit3)
            self.assertEqual(m_fetch.call_count, 2)

            # Crossing 16:05 ET boundary (21:05 UTC) even 10 seconds later -> forced refetch
            t_close = datetime.datetime(2026, 12, 3, 21, 6, tzinfo=datetime.timezone.utc)
            d4, hit4 = imr.fetch_all_market_data_cached(["NVDA"], now_utc=t_close, now_monotonic=2870.0)
            self.assertFalse(hit4)
            self.assertEqual(m_fetch.call_count, 3)

    def test_03_patch_latest_bar_only_updates_active_session_last_row(self):
        # US REGULAR session on 2026-12-03 15:00 UTC (10:00 ET)
        now_rth = datetime.datetime(2026, 12, 3, 15, 0, tzinfo=datetime.timezone.utc)
        hist = {
            "NVDA": self._sample_df(["2026-12-02", "2026-12-03"], [135.0, 140.0]),
            "KOSPI": self._sample_df(["2026-12-02", "2026-12-03"], [5334.0, 5440.0]),
        }
        n = imr.patch_daily_history_latest_bar(
            hist,
            realtime_quotes={"NVDA": {"last": 143.5}},
            session_code="REGULAR",
            now_utc=now_rth,
        )
        self.assertEqual(n, 1)
        self.assertAlmostEqual(float(hist["NVDA"]["Close"].iloc[0]), 135.0)  # historical untouched
        self.assertAlmostEqual(float(hist["NVDA"]["Close"].iloc[-1]), 143.5)
        self.assertAlmostEqual(float(hist["NVDA"]["High"].iloc[-1]), 143.5)
        self.assertAlmostEqual(float(hist["NVDA"]["Low"].iloc[-1]), 139.0)

        # During OVERNIGHT, closed US bar must NOT be overwritten
        now_ov = datetime.datetime(2026, 12, 3, 3, 0, tzinfo=datetime.timezone.utc)  # 22:00 ET Dec 2 / 12:00 KST Dec 3
        hist_ov = {
            "NVDA": self._sample_df(["2026-12-01", "2026-12-02"], [132.0, 135.0]),
            "KOSPI": self._sample_df(["2026-12-02", "2026-12-03"], [5334.0, 5440.0]),
            "SKHYNIX": self._sample_df(["2026-12-02", "2026-12-03"], [960.0, 995.0]),
        }
        n2 = imr.patch_daily_history_latest_bar(
            hist_ov,
            realtime_quotes={"KOSPI": {"last": 5460.0}, "SKHYNIX": {"last": 1002.0}},
            binance_equity_quotes={"NVDA": {"price": 138.0}},
            session_code="OVERNIGHT",
            now_utc=now_ov,
        )
        self.assertEqual(n2, 2)  # KOSPI + SKHYNIX patched, NVDA closed US bar protected
        self.assertAlmostEqual(float(hist_ov["NVDA"]["Close"].iloc[-1]), 135.0)
        self.assertAlmostEqual(float(hist_ov["KOSPI"]["Close"].iloc[-1]), 5460.0)
        self.assertAlmostEqual(float(hist_ov["SKHYNIX"]["Close"].iloc[-1]), 1002.0)

    def test_04_intraday_5m_never_skips_regular_session_and_only_caches_frozen_overnight_us(self):
        tickers = ["NVDA", "SPY", "KOSPI", "SKHYNIX", "BTC-USD"]
        bn_quotes = {"NVDA": {"price": 140.0}, "SPY": {"price": 600.0}}

        def fake_fetch(tks):
            return {t: {"vwap": 100.0, "cmf_6": 0.2, "src_len": len(tks)} for t in tks}

        with mock.patch("integrated_market_radar.fetch_intraday_5m_and_ext_data", side_effect=fake_fetch) as m_5m:
            # REGULAR session: MUST fetch all tickers every time (never cached)
            imr.fetch_intraday_5m_cached_for_session(tickers, session_code="REGULAR", binance_equity_quotes=bn_quotes, now_monotonic=100.0)
            imr.fetch_intraday_5m_cached_for_session(tickers, session_code="REGULAR", binance_equity_quotes=bn_quotes, now_monotonic=130.0)
            self.assertEqual(m_5m.call_count, 2)
            self.assertEqual(m_5m.call_args_list[0].args[0], tickers)
            self.assertEqual(m_5m.call_args_list[1].args[0], tickers)

            # PRE_MARKET / POST_MARKET: MUST fetch all tickers every time
            imr.fetch_intraday_5m_cached_for_session(tickers, session_code="PRE_MARKET", binance_equity_quotes=bn_quotes, now_monotonic=160.0)
            self.assertEqual(m_5m.call_args_list[2].args[0], tickers)

            # OVERNIGHT: first call warms cache (all tickers), second call within 10m only fetches non-frozen active tickers!
            r1 = imr.fetch_intraday_5m_cached_for_session(tickers, session_code="OVERNIGHT", binance_equity_quotes=bn_quotes, now_monotonic=200.0)
            self.assertEqual(m_5m.call_args_list[3].args[0], tickers)
            r2 = imr.fetch_intraday_5m_cached_for_session(tickers, session_code="OVERNIGHT", binance_equity_quotes=bn_quotes, now_monotonic=260.0)
            self.assertEqual(m_5m.call_args_list[4].args[0], ["KOSPI", "SKHYNIX", "BTC-USD"])
            self.assertIn("NVDA", r2)
            self.assertIn("SPY", r2)
            self.assertIn("KOSPI", r2)

    def test_05_predict_html_every_5_rounds_and_sleep_and_frontend_20s(self):
        self.assertTrue(imr.should_rebuild_predict_html(1))
        self.assertFalse(imr.should_rebuild_predict_html(2))
        self.assertFalse(imr.should_rebuild_predict_html(3))
        self.assertFalse(imr.should_rebuild_predict_html(4))
        self.assertFalse(imr.should_rebuild_predict_html(5))
        self.assertTrue(imr.should_rebuild_predict_html(6))
        self.assertFalse(imr.should_rebuild_predict_html(7))
        self.assertTrue(imr.should_rebuild_predict_html(11))
        self.assertTrue(imr.should_rebuild_predict_html(3, is_once=True))
        self.assertTrue(imr.should_rebuild_predict_html(3, is_first_run=True))

        # Verify loop sleep is 5.0 and frontend check interval is 20000ms
        radar_src = pathlib.Path(imr.__file__).read_text(encoding="utf-8")
        self.assertIn("sleep_time = 5.0", radar_src)
        futu_src = (pathlib.Path(imr.__file__).parent / "create_futu_terminal.py").read_text(encoding="utf-8")
        self.assertIn("const VERSION_CHECK_INTERVAL_MS = 20000;", futu_src)
        self.assertIn("20秒静默检测", futu_src)


if __name__ == "__main__":
    unittest.main()
