# -*- coding: utf-8 -*-
import base64
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request

import numpy as np
import pandas as pd

from datetime import datetime
from unittest.mock import patch

from zenoview_ondemand_cache import (
    OnDemandCacheEngine,
    _crypto_decimals_for_price,
    _fetch_binance_spot_klines_df,
    _fetch_binance_spot_quote,
    _merge_krx_backfill_df,
    _options_payload_ttl,
    crypto_to_binance_pair,
    is_crypto_symbol,
    normalize_crypto_symbol,
    validate_symbol,
    validate_timeframe,
)
from zenoview_options_wall import compute_options_wall_from_chain, fetch_options_wall, select_candidate_expiries
from zenoview_readonly_server import (
    _P256_GX,
    _P256_GY,
    _P256_N,
    _SupabaseJwtVerifier,
    _p256_scalar_mult,
    create_zenoview_readonly_server,
)


def _sample_daily_df(days: int = 80) -> pd.DataFrame:
    dates = pd.bdate_range("2026-08-01", periods=days)
    closes = np.linspace(100.0, 130.0, days)
    return pd.DataFrame(
        {
            "Open": closes * 0.99,
            "High": closes * 1.01,
            "Low": closes * 0.985,
            "Close": closes,
            "Volume": np.full(days, 1_500_000.0),
        },
        index=dates,
    )


def test_validation_rejects_bad_tickers_and_timeframes() -> None:
    assert validate_symbol("nvda") == "NVDA"
    assert validate_symbol("BRK.B") == "BRK.B"
    assert validate_symbol("../etc/passwd") is None
    assert validate_symbol("NVDA;rm") is None
    assert validate_symbol("VERYLONGSYMBOL123") is None
    assert validate_timeframe("1d") == "1d"
    assert validate_timeframe("1w") == "1w"
    assert validate_timeframe("1wk") == "1w"
    assert validate_timeframe("4h") == "4h"
    assert validate_timeframe("65m") == "65m"
    assert validate_timeframe("15m") == "15m"
    assert validate_timeframe("5m") == "5m"
    assert validate_timeframe("1m") == "1m"
    assert validate_timeframe("1h") is None
    assert validate_timeframe("2d") is None


def test_options_wall_uses_oi_primary_anchor_and_graceful_fallback() -> None:
    calls = pd.DataFrame(
        [
            {"strike": 100.0, "volume": 500, "openInterest": 1200, "lastPrice": 4.2, "impliedVolatility": 0.45},
            {"strike": 110.0, "volume": 800, "openInterest": 9500, "lastPrice": 1.1, "impliedVolatility": 0.42},
        ]
    )
    puts = pd.DataFrame(
        [
            {"strike": 100.0, "volume": 400, "openInterest": 1100, "lastPrice": 3.8, "impliedVolatility": 0.46},
            {"strike": 90.0, "volume": 300, "openInterest": 7200, "lastPrice": 0.9, "impliedVolatility": 0.48},
        ]
    )
    res = compute_options_wall_from_chain("AAPL", "2026-12-18", calls, puts, spot=100.0)
    assert res["has_options"] is True
    assert res["call_wall"] == 110.0
    assert res["put_wall"] == 90.0
    assert res["anchor_method"] == "open_interest"
    assert res["straddle_pct"] > 0

    empty_res = compute_options_wall_from_chain("XYZ", "2026-12-18", pd.DataFrame(), pd.DataFrame())
    assert empty_res["has_options"] is False


def test_ondemand_disk_cache_lru_and_concurrency_semaphore() -> None:
    with tempfile.TemporaryDirectory() as td:
        fetch_calls = {"opt": 0, "chart": 0}
        gate = threading.Event()
        entered = threading.Event()

        def slow_chart_fetcher(sym: str, tf: str):
            fetch_calls["chart"] += 1
            entered.set()
            gate.wait(timeout=2.0)
            return _sample_daily_df(), None

        def opt_fetcher(sym: str):
            fetch_calls["opt"] += 1
            return {"symbol": sym, "has_options": True, "call_wall": 200.0, "put_wall": 150.0}

        eng = OnDemandCacheEngine(
            cache_dir=td,
            max_concurrent_fetch=2,
            semaphore_wait_sec=0.15,
            fetch_timeout_sec=3.0,
            max_cache_files=4,
            chart_fetcher=slow_chart_fetcher,
            options_fetcher=opt_fetcher,
        )

        # 1. 磁盘缓存命中：连续两次请求 options_wall 仅触发 1 次上游抓包
        st1, b1 = eng.get_options_wall_bytes("NVDA")
        st2, b2 = eng.get_options_wall_bytes("NVDA")
        assert st1 == 200 and st2 == 200 and b1 == b2
        assert fetch_calls["opt"] == 1

        # 2. LRU 淘汰上限验证（max_cache_files=4）：连写 6 个标的后目录最多剩 4 个文件
        for sym in ("AAPL", "MSFT", "AMD", "MU", "META", "TSLA"):
            st, _ = eng.get_options_wall_bytes(sym)
            assert st == 200
            time.sleep(0.01)
        cached_files = [p for p in (eng.ondemand_dir).iterdir() if p.suffix == ".json"]
        assert len(cached_files) <= 4

        # 3. 并发锁 Semaphore(2)：占用 2 路慢请求时，第 3 路应直接返回 503 而不卡死
        results = {}

        def _worker(tag: str, sym: str):
            results[tag] = eng.get_chart_bytes(sym, "1d")[0]

        t1 = threading.Thread(target=_worker, args=("w1", "INTC"))
        t2 = threading.Thread(target=_worker, args=("w2", "ORCL"))
        t1.start()
        t2.start()
        entered.wait(timeout=1.0)
        time.sleep(0.08)
        st3, body3 = eng.get_chart_bytes("QCOM", "1d")
        gate.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert st3 == 503
        assert b"busy_retry_later" in body3
        assert results["w1"] == 200 and results["w2"] == 200


def test_readonly_server_non_blocking_and_cors_and_methods() -> None:
    with tempfile.TemporaryDirectory() as td:
        with open(os.path.join(td, "live_quotes.json"), "w", encoding="utf-8") as f:
            json.dump({"v": 1, "count": 1, "q": {"SPY": {"p": 600.0}}}, f)

        slow_gate = threading.Event()

        def blocking_chart_fetcher(sym: str, tf: str):
            slow_gate.wait(timeout=1.5)
            return _sample_daily_df(), None

        eng = OnDemandCacheEngine(
            cache_dir=td,
            max_concurrent_fetch=2,
            semaphore_wait_sec=0.5,
            fetch_timeout_sec=3.0,
            chart_fetcher=blocking_chart_fetcher,
            options_fetcher=lambda sym: {"symbol": sym, "has_options": True, "call_wall": 150.0, "put_wall": 120.0},
            tradfi_fetcher=lambda: {"PLTR": {"p": 88.5, "source": "BINANCE_TRADIFI_PERP"}},
        )

        srv = create_zenoview_readonly_server(port=0, cache_dir=td, ondemand_engine=eng)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # 启动慢请求占住线程，验证 /healthz 与 /live_quotes.json 绝不被阻塞
            slow_res = []
            t_slow = threading.Thread(
                target=lambda: slow_res.append(
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=NVDA&tf=1d", timeout=3.0).status
                )
            )
            t_slow.start()
            time.sleep(0.08)

            t_start = time.time()
            req_h = urllib.request.Request(
                f"http://127.0.0.1:{port}/healthz",
                headers={"Origin": "https://zenoview.app"},
            )
            with urllib.request.urlopen(req_h, timeout=1.0) as resp:
                assert resp.status == 200
                assert resp.headers.get("Access-Control-Allow-Origin") == "https://zenoview.app"
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/live_quotes.json", timeout=1.0) as resp_q:
                assert resp_q.status == 200
            elapsed_ms = (time.time() - t_start) * 1000.0
            assert elapsed_ms < 250.0, f"Static route blocked by on-demand fetch: {elapsed_ms:.1f}ms"

            slow_gate.set()
            t_slow.join(timeout=2.0)
            assert slow_res == [200]

            # 验证 /api/options_wall 与 /api/live_quotes_v2.json
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/options_wall?symbol=AAPL", timeout=2.0) as ro:
                assert ro.status == 200
                od = json.loads(ro.read().decode("utf-8"))
                assert od["call_wall"] == 150.0

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/live_quotes_v2.json", timeout=2.0) as r2:
                assert r2.status == 200
                d2 = json.loads(r2.read().decode("utf-8"))
                assert "SPY" in d2["q"] and "PLTR" in d2["q"]

            # 验证非白名单 POST 返回 405，非法参数返回 400
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/chart?symbol=NVDA", method="POST"))
                assert False, "POST must be rejected"
            except urllib.error.HTTPError as e:
                assert e.code == 405

            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=../bad&tf=1d")
                assert False, "Bad symbol must be rejected"
            except urllib.error.HTTPError as e:
                assert e.code == 400
        finally:
            srv.shutdown()
            srv.server_close()


def test_multi_timeframe_ondemand_cache_and_ttl() -> None:
    with tempfile.TemporaryDirectory() as td:
        calls = []

        def fake_fetcher(sym: str, tf: str):
            calls.append((sym, tf))
            if tf in ("1d", "1w"):
                return _sample_daily_df(40), None
            if tf in ("4h", "65m"):
                idx = pd.date_range("2026-12-09 09:30", periods=14, freq="60min")
                idx = idx[(idx.hour * 60 + idx.minute >= 570) & (idx.hour * 60 + idx.minute < 960)]
                return pd.DataFrame(
                    {
                        "Open": np.linspace(100, 106, len(idx)),
                        "High": np.linspace(101, 107, len(idx)),
                        "Low": np.linspace(99, 105, len(idx)),
                        "Close": np.linspace(100.5, 106.5, len(idx)),
                        "Volume": np.full(len(idx), 500_000.0),
                    },
                    index=idx,
                ), None
            idx_m = pd.date_range("2026-12-09 09:30", periods=30, freq="1min")
            return pd.DataFrame(
                {
                    "Open": np.linspace(100, 103, len(idx_m)),
                    "High": np.linspace(100.5, 103.5, len(idx_m)),
                    "Low": np.linspace(99.5, 102.5, len(idx_m)),
                    "Close": np.linspace(100.2, 103.2, len(idx_m)),
                    "Volume": np.full(len(idx_m), 25_000.0),
                },
                index=idx_m,
            ), None

        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=fake_fetcher)
        for tf in ("1m", "15m", "4h", "1w"):
            st, body = eng.get_chart_bytes("NVDA", tf)
            assert st == 200
            doc = json.loads(body.decode("utf-8"))
            assert doc["tf"] == tf
            assert doc["signal_daily_only"] is True
            assert doc["signals"] == []
            assert doc["daily_checkup"] == []
            assert len(doc["bars"]) >= 1
            # 再次请求命中磁盘缓存
            st2, _ = eng.get_chart_bytes("NVDA", tf)
            assert st2 == 200
        assert len(calls) == 4


def test_options_wall_premarket_zero_volume_and_oi_fallback() -> None:
    calls = pd.DataFrame(
        [
            {"strike": 420.0, "volume": 0, "openInterest": 1800, "lastPrice": 0.0, "bid": 20.0, "ask": 22.0, "impliedVolatility": 0.6},
            {"strike": 490.0, "volume": float("nan"), "openInterest": 8070, "lastPrice": 1.2, "bid": 0.0, "ask": 0.0, "impliedVolatility": 0.55},
        ]
    )
    puts = pd.DataFrame(
        [
            {"strike": 400.0, "volume": 0, "openInterest": 15130, "lastPrice": 2.4, "bid": 0.0, "ask": 0.0, "impliedVolatility": 0.58},
            {"strike": 420.0, "volume": 0, "openInterest": 3100, "lastPrice": 0.0, "bid": 12.0, "ask": 13.0, "impliedVolatility": 0.57},
        ]
    )
    res = compute_options_wall_from_chain("AMD", "2026-12-18", calls, puts, spot=437.85)
    assert res["has_options"] is True
    assert res["status"] == "ok"
    assert res["retryable"] is False
    assert res["call_wall"] == 490.0
    assert res["put_wall"] == 400.0
    assert res["call_wall_oi"] == 8070
    assert res["put_wall_oi"] == 15130
    assert res["anchor_method"] == "open_interest"
    assert res["dollar_pcr"] == res["pcr_vol"] == round((15130 + 3100) / (1800 + 8070), 2)


def test_options_wall_expiry_rollover_and_transient_error_not_cached_long() -> None:
    exps = ("2026-12-11", "2026-12-18", "2026-12-24")
    cands = select_candidate_expiries(exps, now_ny=datetime(2026, 12, 10, 4, 0), max_candidates=3)
    assert cands[0] == "2026-12-18" and len(cands) == 3

    class _Chain:
        def __init__(self, calls, puts):
            self.calls = calls
            self.puts = puts

    class _FakeTicker:
        def __init__(self, mode: str):
            self.mode = mode
            self.fast_info = {"lastPrice": 437.85}

        @property
        def options(self):
            if self.mode == "boom":
                raise RuntimeError("Yahoo 429 rate limited")
            return exps

        def option_chain(self, exp: str):
            if exp == "2026-12-18":
                return _Chain(pd.DataFrame(), pd.DataFrame())
            calls = pd.DataFrame([{"strike": 490.0, "volume": 0, "openInterest": 5000, "lastPrice": 1.2}])
            puts = pd.DataFrame([{"strike": 400.0, "volume": 0, "openInterest": 7000, "lastPrice": 1.8}])
            return _Chain(calls, puts)

    with patch("zenoview_options_wall.yf.Ticker", side_effect=lambda s: _FakeTicker("boom")), patch(
        "zenoview_options_wall.time.sleep", return_value=None
    ):
        err_res = fetch_options_wall("AMD")
    assert err_res["has_options"] is False
    assert err_res["status"] == "error"
    assert err_res["retryable"] is True
    assert "RuntimeError" in err_res["reason"]

    with patch("zenoview_options_wall.yf.Ticker", side_effect=lambda s: _FakeTicker("rollover")):
        ok_res = fetch_options_wall("AMD")
    assert ok_res["has_options"] is True
    assert ok_res["status"] == "ok"
    assert ok_res["call_wall"] == 490.0
    assert ok_res["put_wall"] == 400.0

    # 缓存拦截验证：旧版假空与 error 短缓存都不允许占用 30 分钟
    assert _options_payload_ttl(b'{"symbol":"AMD","has_options":false}', 1800.0) == 0.0
    assert _options_payload_ttl(json.dumps(err_res).encode("utf-8"), 1800.0, err_ttl=45.0) == 45.0
    assert _options_payload_ttl(json.dumps(ok_res).encode("utf-8"), 1800.0) == 1800.0

    with tempfile.TemporaryDirectory() as td:
        calls_count = {"n": 0}

        def seq_fetcher(sym: str):
            calls_count["n"] += 1
            if calls_count["n"] == 1:
                return {"symbol": sym, "has_options": False, "status": "error", "retryable": True, "reason": "timeout"}
            return {"symbol": sym, "has_options": True, "status": "ok", "call_wall": 490.0, "put_wall": 400.0}

        eng = OnDemandCacheEngine(cache_dir=td, options_ttl_sec=1800.0, options_fetcher=seq_fetcher)
        # 先写入旧版假空污染文件 -> 应自动失效并触发恢复拉取
        legacy_file = eng.ondemand_dir / "options_AMD.json"
        legacy_file.write_bytes(b'{"symbol":"AMD","has_options":false}')
        st1, b1 = eng.get_options_wall_bytes("AMD")
        assert st1 == 200 and json.loads(b1.decode("utf-8"))["status"] == "error"
        assert calls_count["n"] == 1

        # 立即再请求在 45s 短防刷内命中，将文件 mtime 回拨 50s 后应恢复成有效数据
        os.utime(legacy_file, (time.time() - 50, time.time() - 50))
        st2, b2 = eng.get_options_wall_bytes("AMD")
        d2 = json.loads(b2.decode("utf-8"))
        assert st2 == 200 and d2["has_options"] is True and d2["call_wall"] == 490.0
        assert calls_count["n"] == 2


def test_ai_prediction_endpoint_whitelist_and_uncovered_fallback() -> None:
    with tempfile.TemporaryDirectory() as td:
        ai_path = os.path.join(td, "latest_ai_predictions.json")
        sample_payload = {
            "kpi": {"sync_time": "2026-12-10 06:35:32"},
            "macro_weather": {
                "status": "🌧️ 暴雨空仓",
                "market_regime": "BEAR_DEFENSE",
                "market_regime_cn": "🔴 空头防守体制",
                "latest_date": "2026-12-02",
            },
            "by_ticker": {
                "NVDA": {
                    "ticker": "NVDA",
                    "sector_cn": "半导体与设备",
                    "sector_rating": "⭐☆☆☆☆",
                    "macro_temp": "🌧️ 暴雨空仓",
                    "market_regime": "BEAR_DEFENSE",
                    "calibrated_win_rate_pct": 44.9,
                    "calibrated_short_win_rate_pct": 50.2,
                    "target_profit_price": 144.77,
                    "target_profit_pct": 8.1,
                    "stop_loss_price": 127.95,
                    "stop_loss_pct": 4.5,
                    "short_target_profit_price": 123.15,
                    "short_target_profit_pct": 8.1,
                    "short_stop_loss_price": 141.97,
                    "short_stop_loss_pct": 6.0,
                    "trend_temperature_label": "多空拉锯",
                    "p15_t5_pct": -8.6,
                    "p15_t15_pct": -9.1,
                    "p85_t15_pct": 0.6,
                    "scenario_script": "PRIVATE_SCENARIO_SHOULD_NOT_LEAK",
                    "copy_trade_ledger": {"secret": 999},
                    "cost": 120.5,
                    "shares": 100,
                    "#mark提示": "PRIVATE_MARK_NOTE",
                }
            },
            "time_cycle_projections": {
                "NVDA": {
                    "projection": [{"day": "T+15", "pct": -3.4}],
                    "cycle_windows": [{"date": "2026-12-16", "tag": "周期阻力窗"}],
                }
            },
        }
        with open(ai_path, "w", encoding="utf-8") as f:
            json.dump(sample_payload, f, ensure_ascii=False)

        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=lambda sym, tf: (_sample_daily_df(), None))
        srv = create_zenoview_readonly_server(port=0, cache_dir=td, ondemand_engine=eng)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2.0) as rh:
                hz = json.loads(rh.read().decode("utf-8"))
                assert hz["ok"] is True and hz["has_ai_predictions"] is True

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/ai_prediction?symbol=nvda",
                headers={"Origin": "https://zenoview.app"},
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                assert resp.status == 200
                assert resp.headers.get("Access-Control-Allow-Origin") == "https://zenoview.app"
                raw_txt = resp.read().decode("utf-8")
                obj = json.loads(raw_txt)
                assert obj["symbol"] == "NVDA"
                assert obj["covered"] is True
                assert obj["long_win_rate"] == 44.9
                assert obj["short_win_rate"] == 50.2
                assert obj["long_rr"] == round(8.1 / 4.5, 2)
                assert obj["path_15d"]["t15_median_pct"] == -3.4
                for forbidden in ("scenario_script", "copy_trade_ledger", "#mark提示", "PRIVATE_", "shares", "cost"):
                    assert forbidden not in raw_txt, f"Forbidden field leaked: {forbidden}"

            # 池外长尾股返回 covered: false
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ai_prediction?symbol=ABNB", timeout=2.0) as ru:
                assert json.loads(ru.read().decode("utf-8")) == {"symbol": "ABNB", "covered": False}

            # mtime 变更自动热加载
            sample_payload["by_ticker"]["NVDA"]["calibrated_win_rate_pct"] = 58.2
            with open(ai_path, "w", encoding="utf-8") as f:
                json.dump(sample_payload, f, ensure_ascii=False)
            future_ts = time.time() + 5.0
            os.utime(ai_path, (future_ts, future_ts))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ai_prediction?symbol=NVDA", timeout=2.0) as r2:
                assert json.loads(r2.read().decode("utf-8"))["long_win_rate"] == 58.2

            # 非法代码拦截 400
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ai_prediction?symbol=../bad", timeout=2.0)
                raise AssertionError("Expected 400")
            except urllib.error.HTTPError as he:
                assert he.code == 400
        finally:
            srv.shutdown()
            srv.server_close()


def test_intraday_forecast_endpoint_whitelist_and_uncovered_fallback() -> None:
    with tempfile.TemporaryDirectory() as td:
        ip_path = os.path.join(td, "intraday_path_forecasts.json")
        slots = [f"{9 + (30 + i * 5) // 60:02d}:{(30 + i * 5) % 60:02d}" for i in range(12)]
        sample_doc = {
            "updated_at": "2026-12-10 12:07:59",
            "updated_at_et": "2026-12-10 07:06:58",
            "forecast_date": "2026-12-10",
            "time_slots": slots,
            "by_ticker": {
                "NVDA": {
                    "ticker": "NVDA",
                    "forecast_date": "2026-12-10",
                    "prev_close": 132.92,
                    "anchor_open": 132.52,
                    "pmh": 134.7,
                    "pml": 132.15,
                    "gap_pct": -0.3,
                    "p25_pcts": [-1.0 + i * 0.05 for i in range(12)],
                    "p50_pcts": [-0.5 + i * 0.08 for i in range(12)],
                    "p75_pcts": [0.2 + i * 0.1 for i in range(12)],
                    "p25_prices": [131.2 + i * 0.1 for i in range(12)],
                    "p50_prices": [131.8 + i * 0.12 for i in range(12)],
                    "p75_prices": [132.8 + i * 0.15 for i in range(12)],
                    "actual_pcts": [-0.2, 0.1] + [None] * 10,
                    "actual_prices": [132.25, 132.65] + [None] * 10,
                    "snapshot_locked": False,
                    "lock_window_tag": "PREOPEN_PREVIEW",
                    "status": "ok",
                    "summary_text": "历史匹配 12 个相似开盘日（盘前跳空 -0.30%）：42% 出现早盘冲高回落",
                    "divergence": {
                        "status": "PRE_OPEN",
                        "badge": "⏳ 等待 09:30 ET 开盘锚定走势",
                        "color": "#9ca3af",
                        "latest_slot": None,
                    },
                    "matched_dates": ["2026-10-15"],
                    "copy_trade_ledger": {"secret": "PRIVATE_LEDGER"},
                    "#mark提示": "PRIVATE_MARK",
                },
                "KORU": {
                    "ticker": "KORU",
                    "status": "non_us_session",
                    "p50_pcts": [],
                },
            },
        }
        with open(ip_path, "w", encoding="utf-8") as f:
            json.dump(sample_doc, f, ensure_ascii=False)

        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=lambda sym, tf: (_sample_daily_df(), None))
        srv = create_zenoview_readonly_server(port=0, cache_dir=td, ondemand_engine=eng)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2.0) as rh:
                hz = json.loads(rh.read().decode("utf-8"))
                assert hz["ok"] is True and hz["has_intraday_forecasts"] is True

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/intraday_forecast?symbol=nvda",
                headers={"Origin": "https://zenoview.app"},
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                assert resp.status == 200
                assert resp.headers.get("Access-Control-Allow-Origin") == "https://zenoview.app"
                raw_txt = resp.read().decode("utf-8")
                obj = json.loads(raw_txt)
                assert obj["symbol"] == "NVDA"
                assert obj["covered"] is True
                assert obj["status"] == "ok"
                assert obj["open_anchor"] == 132.52
                assert obj["prev_close"] == 132.92
                assert obj["pmh"] == 134.7
                assert obj["pml"] == 132.15
                assert len(obj["slots"]) == 12
                assert len(obj["p50_pct"]) == 12
                assert obj["actual_prices"][:2] == [132.25, 132.65]
                assert obj["actual_prices"][2] is None
                assert obj["divergence"]["status"] == "PRE_OPEN"
                assert "相似开盘日" in obj["summary"]
                for forbidden in ("matched_dates", "copy_trade_ledger", "#mark提示", "PRIVATE_"):
                    assert forbidden not in raw_txt, f"Forbidden field leaked: {forbidden}"

            # 非 covered / 非美股 ok 条目 返回 covered: false
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/intraday_forecast?symbol=ABNB", timeout=2.0) as ru:
                assert json.loads(ru.read().decode("utf-8")) == {"symbol": "ABNB", "covered": False}
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/intraday_forecast?symbol=KORU", timeout=2.0) as rb:
                assert json.loads(rb.read().decode("utf-8")) == {"symbol": "KORU", "covered": False}

            # mtime 热加载
            sample_doc["by_ticker"]["NVDA"]["snapshot_locked"] = True
            with open(ip_path, "w", encoding="utf-8") as f:
                json.dump(sample_doc, f, ensure_ascii=False)
            future_ts = time.time() + 5.0
            os.utime(ip_path, (future_ts, future_ts))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/intraday_forecast?symbol=NVDA", timeout=2.0) as r2:
                assert json.loads(r2.read().decode("utf-8"))["snapshot_locked"] is True

            # 非法代码拦截 400
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/intraday_forecast?symbol=../bad", timeout=2.0)
                raise AssertionError("Expected 400")
            except urllib.error.HTTPError as he:
                assert he.code == 400
        finally:
            srv.shutdown()
            srv.server_close()


def test_apac_whitelist_endpoints_precision_and_no_options() -> None:
    for sym in ("^KS11", "^N225", "HSTECH", "000688", "399006", "159530", "588200"):
        assert validate_symbol(sym.lower()) == sym
    for bad in ("^BAD", "999999", "../bad", "APAC;rm"):
        assert validate_symbol(bad) is None

    with tempfile.TemporaryDirectory() as td:
        dates = pd.bdate_range("2026-09-01", periods=30)
        daily_ohlc = [
            [d.strftime("%Y-%m-%d"), round(1.20 + i * 0.003, 3), round(1.215 + i * 0.003, 3), round(1.19 + i * 0.003, 3), round(1.205 + i * 0.003, 3), 1_000_000.0]
            for i, d in enumerate(dates)
        ]
        intra_5m = [
            [f"{9 + (30 + i * 5) // 60:02d}:{(30 + i * 5) % 60:02d}", 1.281, 1.292, 1.275, 1.287, 250_000.0]
            for i in range(12)
        ]
        with open(os.path.join(td, "apac_ashare_cache.json"), "w", encoding="utf-8") as f:
            json.dump({
                "updated_at_cst": "2026-12-10 15:05:00 CST",
                "items": {
                    "159530": {
                        "ticker": "159530",
                        "name": "机器人ETF易方达",
                        "last": 1.287,
                        "prev_close": 1.276,
                        "effective_pct": 0.86,
                        "vwap": 1.283,
                        "daily_ohlc": daily_ohlc,
                        "intraday_5m": intra_5m,
                    },
                    "^N225": {
                        "ticker": "^N225",
                        "name": "日经225",
                        "last": 59830.19,
                        "prev_close": 59354.99,
                        "effective_pct": 0.8,
                        "daily_ohlc": [[d.strftime("%Y-%m-%d"), 59000 + i * 20, 59400 + i * 20, 58800 + i * 20, 59200 + i * 20, 100000.0] for i, d in enumerate(dates)],
                        "intraday_5m": [["08:00", 59722.32, 59900.1, 59700.0, 59830.19, 0.0] for _ in range(10)],
                    },
                },
            }, f, ensure_ascii=False)
        with open(os.path.join(td, "live_quotes.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "v": 1,
                    "q": {
                        "KOSPI": {"p": 5351.09, "c": 1.71},
                        "SAMSUNG": {"p": 142.87, "c": 1.45},
                        "SKHYNIX": {"p": 962.56, "c": 3.12},
                    },
                },
                f,
            )
        slots_cst = [f"09:{30 + i * 5:02d}" for i in range(6)] + [f"13:{i * 5:02d}" for i in range(6)]
        slots_kr = [f"{9 + (30 + i * 5) // 60:02d}:{(30 + i * 5) % 60:02d}" for i in range(12)]
        with open(os.path.join(td, "apac_intraday_path_forecasts.json"), "w", encoding="utf-8") as f:
            json.dump({
                "updated_at_cst": "2026-12-10 15:01:00 CST",
                "forecast_date": "2026-12-10",
                "by_ticker": {
                    "159530": {
                        "ticker": "159530",
                        "status": "ok",
                        "decimals": 3,
                        "price_unit": "cny",
                        "session_tz": "CST",
                        "anchor_open": 1.287,
                        "prev_close": 1.276,
                        "gap_pct": 0.86,
                        "time_slots": slots_cst,
                        "p25_pcts": [-0.5] * 12,
                        "p50_pcts": [0.2] * 12,
                        "p75_pcts": [0.8] * 12,
                        "p25_prices": [1.281] * 12,
                        "p50_prices": [1.290] * 12,
                        "p75_prices": [1.297] * 12,
                        "actual_prices": [1.287] * 12,
                        "actual_pcts": [0.0] * 12,
                        "snapshot_locked": True,
                        "early_window_slot": 3,
                        "early_window_label": "09:45 CST 观察窗",
                        "divergence": {"status": "INSIDE_BAND", "badge": "✅ 走势贴合推演走廊", "color": "#38bdf8"},
                        "summary_text": "历史匹配 12 个相似A股开盘日",
                    },
                },
            }, f, ensure_ascii=False)
        with open(os.path.join(td, "intraday_path_forecasts.json"), "w", encoding="utf-8") as f:
            json.dump({
                "forecast_date": "2026-12-10",
                "time_slots": slots_kr,
                "by_ticker": {
                    "KOSPI": {
                        "ticker": "KOSPI",
                        "status": "ok",
                        "session_tz": "KST",
                        "anchor_open": 5424.23,
                        "prev_close": 5258.32,
                        "gap_pct": 3.16,
                        "p25_pcts": [-0.4] * 12,
                        "p50_pcts": [0.1] * 12,
                        "p75_pcts": [0.6] * 12,
                        "p25_prices": [5400.0] * 12,
                        "p50_prices": [5430.0] * 12,
                        "p75_prices": [5460.0] * 12,
                        "actual_prices": [5351.09] * 12,
                        "actual_pcts": [-1.3] * 12,
                        "snapshot_locked": True,
                        "early_window_slot": 3,
                        "early_window_label": "09:15 KST",
                        "divergence": {"status": "IN_CORRIDOR", "badge": "✅ 走势贴合韩盘推演走廊"},
                        "summary_text": "历史匹配 12 个相似韩盘开盘日",
                    },
                },
            }, f, ensure_ascii=False)

        def _mock_apac_fetcher(sym: str, tf: str):
            if sym == "512530" and tf == "1d":
                idx = pd.date_range("2025-11-01", periods=260, freq="B")
                closes = np.linspace(1.512, 1.739, len(idx))
                df = pd.DataFrame(
                    {
                        "open": closes - 0.005,
                        "high": closes + 0.012,
                        "low": closes - 0.011,
                        "close": closes,
                        "volume": np.full(len(idx), 12000000.0),
                    },
                    index=idx,
                )
                return df, None
            if sym in ("SAMSUNG", "SKHYNIX") and tf == "1d":
                idx = pd.date_range("2026-04-01", periods=140, freq="D")
                base = 140.0 if sym == "SAMSUNG" else 950.0
                closes = np.linspace(base * 0.85, base, len(idx))
                df = pd.DataFrame(
                    {
                        "open": closes - 1.0,
                        "high": closes + 2.0,
                        "low": closes - 2.0,
                        "close": closes,
                        "volume": np.full(len(idx), 500000.0),
                    },
                    index=idx,
                )
                return df, None
            if sym == "SKHYNIX" and tf == "5m":
                idx = pd.date_range("2026-12-09 09:00", periods=40, freq="5min")
                closes = np.linspace(958.0, 962.56, len(idx))
                df = pd.DataFrame(
                    {
                        "open": closes - 0.4,
                        "high": closes + 0.8,
                        "low": closes - 0.6,
                        "close": closes,
                        "volume": np.full(len(idx), 12000.0),
                    },
                    index=idx,
                )
                return df, None
            raise RuntimeError("upstream_unavailable_test_fallback")

        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=_mock_apac_fetcher)
        srv = create_zenoview_readonly_server(port=0, cache_dir=td, ondemand_engine=eng)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/apac_watchlist", timeout=2.0) as rw:
                wl = json.loads(rw.read().decode("utf-8"))
                assert wl["count"] == 19
                by_s = {it["symbol"]: it for it in wl["items"]}
                assert by_s["SAMSUNG"]["currency"] == "USD" and by_s["SAMSUNG"]["market"] == "KR_PERP" and by_s["SAMSUNG"]["price"] == 142.87
                assert by_s["SKHYNIX"]["currency"] == "USD" and by_s["SKHYNIX"]["price"] == 962.56
                assert by_s["159530"]["currency"] == "CNY" and by_s["159530"]["decimals"] == 3 and by_s["159530"]["price"] == 1.287
                assert by_s["^KS11"]["currency"] == "PT" and by_s["^KS11"]["decimals"] == 2 and by_s["^KS11"]["price"] == 5351.09

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=SKHYNIX&tf=1d", timeout=2.0) as rsk1d:
                sk1d = json.loads(rsk1d.read().decode("utf-8"))
                assert sk1d["meta"]["currency"] == "USD" and sk1d["meta"]["decimals"] == 2 and len(sk1d["bars"]) == 140
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=SKHYNIX&tf=5m", timeout=2.0) as rsk5m:
                sk5m = json.loads(rsk5m.read().decode("utf-8"))
                assert sk5m["tf"] == "5m" and sk5m["meta"]["currency"] == "USD" and len(sk5m["bars"]) == 40 and sk5m["signals"] == []

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/options_wall?symbol=159530", timeout=2.0) as ro:
                opt = json.loads(ro.read().decode("utf-8"))
                assert opt["has_options"] is False and opt["status"] == "not_applicable"

            # 长历史成功路径（260 bars + 3位小数精准保留）
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=512530&tf=1d", timeout=2.0) as r512:
                c512 = json.loads(r512.read().decode("utf-8"))
                assert c512["meta"]["currency"] == "CNY" and c512["meta"]["decimals"] == 3
                assert len(c512["bars"]) == 260 and c512["bars"][-1]["close"] == 1.739

            # 上游失败优雅回退本地 apac_ashare_cache.json（30 bars + 3位小数）
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=159530&tf=1d", timeout=2.0) as rc:
                ch = json.loads(rc.read().decode("utf-8"))
                assert ch["meta"]["currency"] == "CNY" and ch["meta"]["decimals"] == 3
                assert len(ch["bars"]) == 30 and ch["sr_ladder"] is not None
                assert ch["bars"][-1]["close"] == 1.292

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=%5EN225&tf=5m", timeout=2.0) as r5:
                c5 = json.loads(r5.read().decode("utf-8"))
                assert c5["tf"] == "5m" and len(c5["bars"]) == 10 and c5["bars"][0]["time"].endswith("08:00")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/intraday_forecast?symbol=159530", timeout=2.0) as ri:
                fi = json.loads(ri.read().decode("utf-8"))
                assert fi["covered"] is True and fi["currency"] == "CNY" and fi["decimals"] == 3
                assert fi["open_anchor"] == 1.287 and fi["divergence"]["status"] == "IN_CORRIDOR"

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/intraday_forecast?symbol=%5EKS11", timeout=2.0) as rk:
                fk = json.loads(rk.read().decode("utf-8"))
                assert fk["covered"] is True and fk["symbol"] == "^KS11" and fk["session_tz"] == "KST"
        finally:
            srv.shutdown()
            srv.server_close()


def test_macro_pulse_endpoint_whitelist_and_zero_leakage() -> None:
    with tempfile.TemporaryDirectory() as td:
        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=lambda sym, tf: (_sample_daily_df(), None))
        srv = create_zenoview_readonly_server(port=0, cache_dir=td, ondemand_engine=eng)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # 文件不存在时返回 available: false
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/macro_pulse", timeout=2.0) as r0:
                d0 = json.loads(r0.read().decode("utf-8"))
                assert d0["available"] is False

            snap_path = os.path.join(td, "latest_radar_snapshot.json")
            with open(snap_path, "w", encoding="utf-8") as f:
                json.dump({
                    "updated_at_et": "2026-12-10 08:03:49 ET",
                    "session_code": "PRE_MARKET",
                    "market_regime": "BEAR_DEFENSE",
                    "market_regime_cn": "🔴 空头防守体制",
                    "breadth_ma20_pct": 21.9,
                    "vix_regime": {
                        "vix_spot": 21.26,
                        "vix_pct": 2.56,
                        "vxn_spot": 28.87,
                        "vxn_pct": -5.34,
                        "vix3m_spot": 22.08,
                        "vix_term_ratio": 0.963,
                        "vvix_spot": 99.33,
                        "tnx_yield": 4.94,
                        "pill_text": "🟡 VIX 21.3 · 避险升温(0.96)",
                        "tech_fear_label": "🟢 科技恐慌回落",
                        "advice_cn": "控制单笔仓位",
                    },
                    "market_temperature": {
                        "excluded_btc": True,
                        "pure_us_equity_count": 64,
                        "macro_bubble_score": 3.4,
                        "macro_bubble_tier": "冰点无泡沫",
                        "intraday_bubble_score": 0.0,
                        "intraday_bubble_tier": "日内无追高泡沫",
                        "macro_bottom_score": 48.0,
                        "macro_bottom_tier": "🟡 温和回踩区",
                        "intraday_bottom_score": 27.7,
                        "intraday_bottom_tier": "⚪ 日内未见超卖抄底点",
                        "headline_cn": "大盘温度整体可控",
                    },
                    "futures": {
                        "NQ=F": {"symbol": "NQ=F", "code": "NQ", "short_name": "纳指100期货", "last": 26651.0, "pct_chg": -0.87, "vwap_diff_pct": 0.04, "status_tag": "24H 期货实时"},
                        "ES=F": {"symbol": "ES=F", "code": "ES", "short_name": "标普500期货", "last": 7222.75, "pct_chg": -0.57, "vwap_diff_pct": 0.0, "status_tag": "24H 期货实时"},
                    },
                    "cross_market_liquidity": {
                        "hyg_ief_ratio": 0.8365,
                        "hyg_ief_5d_pct": -0.92,
                        "dxy_spot": 104.83,
                        "dxy_5d_pct": -0.2,
                        "usdjpy_spot": 161.22,
                        "usdjpy_5d_pct": 0.4,
                        "stress_level": "calm",
                        "badge_cn": "🟢 跨市场流动性平稳",
                        "summary_cn": "高收益信用利差、美元指数与日元套息线温和运行",
                    },
                    "tickers": {"NVDA": {"secret_kol": "PRIVATE"}},
                    "#mark提示": "PRIVATE_MARK",
                    "copy_trade_ledger": {"positions": 999},
                }, f, ensure_ascii=False)
            future_ts = time.time() + 5.0
            os.utime(snap_path, (future_ts, future_ts))

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/macro_pulse", timeout=2.0) as r1:
                raw = r1.read().decode("utf-8")
                d1 = json.loads(raw)
                assert d1["available"] is True
                assert d1["vix_regime"]["vix_spot"] == 21.26
                assert d1["vix_regime"]["tnx_yield"] == 4.94
                assert d1["market_temperature"]["macro_bubble_score"] == 3.4
                assert d1["market_temperature"]["macro_bottom_score"] == 48.0
                assert d1["futures"]["nq"]["code"] == "NQ" and d1["futures"]["es"]["code"] == "ES"
                assert d1["cross_market_liquidity"]["hyg_ief_ratio"] == 0.8365
                for forbidden in ("PRIVATE_MARK", "#mark提示", "copy_trade_ledger", "secret_kol"):
                    assert forbidden not in raw
        finally:
            srv.shutdown()
            srv.server_close()


def test_kr_perp_krx_backfill_seam_continuity() -> None:
    p_dates = pd.bdate_range("2026-06-02", periods=60)
    k_dates = pd.bdate_range("2025-11-01", "2026-06-10")
    perp_df = pd.DataFrame(
        {
            "open": np.full(len(p_dates), 140.0),
            "high": np.full(len(p_dates), 144.0),
            "low": np.full(len(p_dates), 138.0),
            "close": np.linspace(142.0, 155.0, len(p_dates)),
            "volume": np.full(len(p_dates), 400_000.0),
        },
        index=p_dates,
    )
    krx_df = pd.DataFrame(
        {
            "Open": np.full(len(k_dates), 139_000.0),
            "High": np.full(len(k_dates), 143_000.0),
            "Low": np.full(len(k_dates), 137_000.0),
            "Close": np.full(len(k_dates), 142_000.0),
            "Volume": np.full(len(k_dates), 12_000_000.0),
        },
        index=k_dates,
    )
    merged = _merge_krx_backfill_df(perp_df, krx_df)
    assert len(merged) > len(perp_df)
    pre = merged[merged.index < pd.Timestamp("2026-06-02")]
    post = merged[merged.index >= pd.Timestamp("2026-06-02")]
    assert len(post) == len(perp_df)
    # 衔接日换算比例一致（142000 -> 142.0），不篡改币安上线后价格
    assert abs(float(pre["close"].iloc[-1]) - 142.0) < 0.01
    assert abs(float(post["close"].iloc[0]) - 142.0) < 0.01
    assert abs(float(post["close"].iloc[-1]) - 155.0) < 0.01
    assert abs(float(pre["volume"].median()) - 400_000.0) < 1.0


def _b64url_enc(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _generate_ephemeral_p256_jwk_and_signer(kid: str = "test-kid-1"):
    d = 0x1A2B3C4D5E6F77889900AABBCCDDEEFF00112233445566778899AABBCCDDEEFF % (_P256_N - 2) + 1
    q = _p256_scalar_mult(d, (_P256_GX, _P256_GY))
    assert q is not None
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "alg": "ES256",
        "kid": kid,
        "x": _b64url_enc(q[0].to_bytes(32, "big")),
        "y": _b64url_enc(q[1].to_bytes(32, "big")),
    }

    def sign_jwt(claims: dict) -> str:
        hdr = _b64url_enc(json.dumps({"alg": "ES256", "typ": "JWT", "kid": kid}, separators=(",", ":")).encode("utf-8"))
        pay = _b64url_enc(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        msg = f"{hdr}.{pay}".encode("ascii")
        z = int.from_bytes(hashlib.sha256(msg).digest(), "big") % _P256_N
        k = (z ^ 0x4F3E2D1C0B0A090807060504030201FF123456789ABCDEF0) % (_P256_N - 2) + 1
        r_pt = _p256_scalar_mult(k, (_P256_GX, _P256_GY))
        assert r_pt is not None
        r = r_pt[0] % _P256_N
        s = (pow(k, -1, _P256_N) * (z + r * d)) % _P256_N
        sig = _b64url_enc(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"{hdr}.{pay}.{sig}"

    return jwk, sign_jwt


def test_supabase_jwt_es256_and_hs256_verification() -> None:
    jwk, sign_es256 = _generate_ephemeral_p256_jwk_and_signer()
    now_t = time.time()
    verifier = _SupabaseJwtVerifier(
        supabase_url="https://mockproj.supabase.co",
        jwt_secret="mock-hs256-secret-key-not-real",
        static_jwks=[jwk],
    )

    valid_es = sign_es256({
        "sub": "user-123",
        "aud": "authenticated",
        "iss": "https://mockproj.supabase.co/auth/v1",
        "exp": int(now_t + 3600),
    })
    ok, claims = verifier.verify(valid_es, now_ts=now_t)
    assert ok is True and claims and claims["sub"] == "user-123"

    # 篡改载荷 -> 拒绝
    parts = valid_es.split(".")
    tampered_pay = _b64url_enc(json.dumps({
        "sub": "attacker",
        "aud": "authenticated",
        "exp": int(now_t + 3600),
    }).encode("utf-8"))
    ok_bad, _ = verifier.verify(f"{parts[0]}.{tampered_pay}.{parts[2]}", now_ts=now_t)
    assert ok_bad is False

    # 已过期 -> 拒绝
    expired_es = sign_es256({"sub": "u", "aud": "authenticated", "exp": int(now_t - 120)})
    assert verifier.verify(expired_es, now_ts=now_t)[0] is False

    # 错误 aud -> 拒绝
    wrong_aud = sign_es256({"sub": "u", "aud": "anon", "exp": int(now_t + 600)})
    assert verifier.verify(wrong_aud, now_ts=now_t)[0] is False

    # HS256 兼容校验
    h_hdr = _b64url_enc(b'{"alg":"HS256","typ":"JWT"}')
    h_pay = _b64url_enc(json.dumps({"sub": "u-hs", "aud": "authenticated", "exp": int(now_t + 600)}).encode("utf-8"))
    h_sig = _b64url_enc(hmac.new(b"mock-hs256-secret-key-not-real", f"{h_hdr}.{h_pay}".encode("ascii"), hashlib.sha256).digest())
    ok_hs, c_hs = verifier.verify(f"{h_hdr}.{h_pay}.{h_sig}", now_ts=now_t)
    assert ok_hs is True and c_hs and c_hs["sub"] == "u-hs"


def test_readonly_server_soft_auth_hard_auth_loopback_and_rate_limit() -> None:
    jwk, sign_es256 = _generate_ephemeral_p256_jwk_and_signer()
    now_t = time.time()
    valid_jwt = sign_es256({
        "sub": "user-uuid-1",
        "aud": "authenticated",
        "iss": "https://mockproj.supabase.co/auth/v1",
        "exp": int(now_t + 3600),
    })
    verifier = _SupabaseJwtVerifier(
        supabase_url="https://mockproj.supabase.co",
        static_jwks=[jwk],
    )

    def _req(url: str, headers=None, method: str = "GET"):
        req = urllib.request.Request(url, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8")

    # 1. 软鉴权模式 (auth_required=False) + 限流 (guest_rpm=3, auth_rpm=6)
    with tempfile.TemporaryDirectory() as td:
        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=lambda sym, tf: (_sample_daily_df(), None))
        srv = create_zenoview_readonly_server(
            port=0,
            cache_dir=td,
            ondemand_engine=eng,
            auth_required=False,
            supabase_url="https://mockproj.supabase.co",
            jwt_verifier=verifier,
            guest_rpm=3,
            auth_rpm=6,
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # OPTIONS 预检返回 204 且放行 Authorization / Content-Type
            st_opt, h_opt, _ = _req(
                f"http://127.0.0.1:{port}/api/macro_pulse",
                headers={"Origin": "https://zenoview.app"},
                method="OPTIONS",
            )
            assert st_opt == 204
            allow_hdrs = h_opt.get("Access-Control-Allow-Headers", "")
            assert "Authorization" in allow_hdrs and "Content-Type" in allow_hdrs

            # 游客无 Token 可连刷 3 次 200，第 4 次触发 429
            for _ in range(3):
                st_g, _, _ = _req(f"http://127.0.0.1:{port}/api/macro_pulse", headers={"CF-Connecting-IP": "1.2.3.4"})
                assert st_g == 200
            st_g4, h_g4, body_g4 = _req(f"http://127.0.0.1:{port}/api/macro_pulse", headers={"CF-Connecting-IP": "1.2.3.4"})
            assert st_g4 == 429 and "rate_limited" in body_g4
            assert h_g4.get("Retry-After")

            # 同 IP 下 /healthz 依然免限流返回 200 且显示 auth_required=false
            st_hz, _, body_hz = _req(f"http://127.0.0.1:{port}/healthz", headers={"CF-Connecting-IP": "1.2.3.4"})
            assert st_hz == 200 and json.loads(body_hz)["auth_required"] is False

            # 登录用户额度更高（6 次 200，第 7 次 429）
            for _ in range(6):
                st_u, _, _ = _req(
                    f"http://127.0.0.1:{port}/api/macro_pulse",
                    headers={"CF-Connecting-IP": "1.2.3.5", "Authorization": f"Bearer {valid_jwt}"},
                )
                assert st_u == 200
            st_u7, _, _ = _req(
                f"http://127.0.0.1:{port}/api/macro_pulse",
                headers={"CF-Connecting-IP": "1.2.3.5", "Authorization": f"Bearer {valid_jwt}"},
            )
            assert st_u7 == 429

            # 本机回环（无 CF-Connecting-IP）10 次全部 200 免限流
            for _ in range(10):
                st_loc, _, _ = _req(f"http://127.0.0.1:{port}/api/macro_pulse")
                assert st_loc == 200
        finally:
            srv.shutdown()
            srv.server_close()

    # 2. 硬开关模式 (auth_required=True)
    with tempfile.TemporaryDirectory() as td:
        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=lambda sym, tf: (_sample_daily_df(), None))
        srv = create_zenoview_readonly_server(
            port=0,
            cache_dir=td,
            ondemand_engine=eng,
            auth_required=True,
            supabase_url="https://mockproj.supabase.co",
            jwt_verifier=verifier,
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # 公网无 Token / 伪造 Token -> 401
            st_no, _, b_no = _req(f"http://127.0.0.1:{port}/api/macro_pulse", headers={"CF-Connecting-IP": "5.6.7.8"})
            assert st_no == 401 and "unauthorized" in b_no
            st_bad, _, _ = _req(
                f"http://127.0.0.1:{port}/api/macro_pulse",
                headers={"CF-Connecting-IP": "5.6.7.8", "Authorization": "Bearer invalid.jwt.token"},
            )
            assert st_bad == 401

            # 公网持有效 ES256 JWT -> 200
            st_ok, _, _ = _req(
                f"http://127.0.0.1:{port}/api/macro_pulse",
                headers={"CF-Connecting-IP": "5.6.7.8", "Authorization": f"Bearer {valid_jwt}"},
            )
            assert st_ok == 200

            # 本机回环无 CF-Connecting-IP（Discord /def & 主雷达）依然 200 直通
            st_loop, _, _ = _req(f"http://127.0.0.1:{port}/api/macro_pulse")
            assert st_loop == 200

            # /healthz 公网也 200 且显示 auth_required=true
            st_hz2, _, b_hz2 = _req(f"http://127.0.0.1:{port}/healthz", headers={"CF-Connecting-IP": "5.6.7.8"})
            assert st_hz2 == 200 and json.loads(b_hz2)["auth_required"] is True
        finally:
            srv.shutdown()
            srv.server_close()


def test_crypto_spot_validation_klines_precision_and_options_shortcircuit() -> None:
    # 1. 符号归一化与防撞车（SAMSUNG / BRK-B 不误伤，USD-USD 拒绝）
    assert normalize_crypto_symbol("btc-usd") == "BTC-USD"
    assert normalize_crypto_symbol("BTCUSDT") == "BTC-USD"
    assert normalize_crypto_symbol("solusdt") == "SOL-USD"
    assert normalize_crypto_symbol("zec/usdt") == "ZEC-USD"
    assert normalize_crypto_symbol("SAMSUNGUSDT") is None
    assert normalize_crypto_symbol("SKHYNIXUSDT") is None
    assert normalize_crypto_symbol("USD-USD") is None
    assert validate_symbol("BTCUSDT") == "BTC-USD"
    assert validate_symbol("ZEC-USD") == "ZEC-USD"
    assert validate_symbol("BRK-B") == "BRK-B"
    assert validate_symbol("SAMSUNG") == "SAMSUNG"
    assert is_crypto_symbol("BNB-USD") is True
    assert crypto_to_binance_pair("SOL-USD") == "SOLUSDT"
    assert _crypto_decimals_for_price(0.1425) == 4
    assert _crypto_decimals_for_price(3.45) == 3
    assert _crypto_decimals_for_price(95200.0) == 2

    # 2. Mock Binance klines 解析（quoteAssetVolume 折算成精确 USDT 成交额 + 分时 UTC 时间戳）
    base_ms = 1764547200000  # 2025-12-01 00:00:00 UTC
    fake_daily_rows = []
    for i in range(60):
        px = 0.12 + i * 0.002
        qvol = 50_000_000.0 + i * 500_000.0
        fake_daily_rows.append([
            base_ms + i * 86_400_000,
            f"{px * 0.99:.4f}",
            f"{px * 1.02:.4f}",
            f"{px * 0.98:.4f}",
            f"{px:.4f}",
            f"{qvol / px:.2f}",
            base_ms + (i + 1) * 86_400_000 - 1,
            f"{qvol:.2f}",
            1000,
            "0",
            "0",
            "0",
        ])

    with patch("zenoview_ondemand_cache._binance_spot_get_json", return_value=fake_daily_rows):
        df_doge = _fetch_binance_spot_klines_df("DOGEUSDT", "1d", limit=60)
    assert len(df_doge) == 60
    assert abs(float(df_doge["close"].iloc[-1]) * float(df_doge["volume"].iloc[-1]) - (50_000_000.0 + 59 * 500_000.0)) < 10.0

    # 3. 引擎完整流程：低价币 4 位小数精度、日/分时走势、期权墙短路、7x24 quote
    btc_idx = df_doge.index
    btc_series = pd.Series(np.linspace(80000.0, 96000.0, len(btc_idx)), index=btc_idx)

    def mock_crypto_fetcher(sym: str, tf: str):
        if tf in ("1d", "1w"):
            return df_doge, (None if sym == "BTC-USD" else btc_series)
        idx_i = pd.date_range("2026-12-10 00:00", periods=48, freq="15min")
        return pd.DataFrame(
            {
                "open": np.linspace(0.20, 0.24, len(idx_i)),
                "high": np.linspace(0.205, 0.245, len(idx_i)),
                "low": np.linspace(0.195, 0.235, len(idx_i)),
                "close": np.linspace(0.202, 0.242, len(idx_i)),
                "volume": np.full(len(idx_i), 15_000_000.0),
            },
            index=idx_i,
        ), None

    def mock_quote_fetcher(sym: str):
        return {
            "symbol": sym,
            "p": 0.2425,
            "c": 4.18,
            "currency": "USD",
            "decimals": 4,
            "market": "CRYPTO",
            "source": "BINANCE_SPOT",
            "ts": int(time.time()),
        }

    with tempfile.TemporaryDirectory() as td:
        eng = OnDemandCacheEngine(
            cache_dir=td,
            chart_fetcher=mock_crypto_fetcher,
            options_fetcher=lambda sym: (_ for _ in ()).throw(AssertionError("crypto options_wall must short-circuit")),
            crypto_quote_fetcher=mock_quote_fetcher,
        )
        # 日线 1d：CRYPTO 元数据、4 位小数、无期权墙、带撑压天梯
        st_d, body_d = eng.get_chart_bytes("dogeusdt", "1d")
        assert st_d == 200
        doc_d = json.loads(body_d.decode("utf-8"))
        assert doc_d["symbol"] == "DOGE-USD"
        assert doc_d["meta"]["market"] == "CRYPTO"
        assert doc_d["meta"]["currency"] == "USD"
        assert doc_d["meta"]["decimals"] == 4
        assert doc_d["has_options"] is False
        assert doc_d["sr_ladder"] is not None
        assert doc_d["sr_ladder"]["s1"] < doc_d["bars"][-1]["close"] < doc_d["sr_ladder"]["r1"]
        assert abs(doc_d["bars"][-1]["close"] - float(df_doge["close"].iloc[-1])) < 0.0002

        # 分时 15m：7x24 无 RTH 裁剪、零日线信号、含 VWAP/PDH/PDL
        st_i, body_i = eng.get_chart_bytes("DOGE-USD", "15m")
        assert st_i == 200
        doc_i = json.loads(body_i.decode("utf-8"))
        assert doc_i["signal_daily_only"] is True
        assert doc_i["signals"] == []
        assert doc_i["meta"]["market"] == "CRYPTO"
        assert len(doc_i["bars"]) == 48
        assert doc_i["intraday_levels"]["vwap"] is not None

        # 期权墙短路返回 {"covered": false, "market": "CRYPTO"}
        st_opt, body_opt = eng.get_options_wall_bytes("BTCUSDT")
        assert st_opt == 200
        doc_opt = json.loads(body_opt.decode("utf-8"))
        assert doc_opt["symbol"] == "BTC-USD"
        assert doc_opt["covered"] is False
        assert doc_opt["has_options"] is False
        assert doc_opt["market"] == "CRYPTO"

        # 实时报价 7x24 /api/quote
        st_q, body_q = eng.get_quote_bytes("SOLUSDT")
        assert st_q == 200
        doc_q = json.loads(body_q.decode("utf-8"))
        assert doc_q["symbol"] == "SOL-USD"
        assert doc_q["source"] == "BINANCE_SPOT"
        assert doc_q["p"] == 0.2425

        # _fetch_binance_spot_quote 回退 ticker/price 分支验证
        def mock_fallback(path_q: str, timeout: float = 4.0):
            if "ticker/24hr" in path_q:
                raise RuntimeError("24hr unavailable")
            return {"symbol": "ZECUSDT", "price": "42.35"}

        with patch("zenoview_ondemand_cache._binance_spot_get_json", side_effect=mock_fallback):
            q_zec = _fetch_binance_spot_quote("ZEC-USD")
        assert q_zec["symbol"] == "ZEC-USD" and q_zec["p"] == 42.35 and q_zec["source"] == "BINANCE_SPOT"


def test_new_ipo_under_25_bars_renders_daily_chart_and_signal_date() -> None:
    from zenoview_v2_engine import build_chart_payload_v2, compute_daily_indicators

    # 1. 次新股（仅 16 个交易日，类似 ANT）：日 K 必须正常渲染，禁止返回空 bars=[]
    dates_16 = pd.bdate_range("2026-11-20", periods=16)
    closes_16 = np.linspace(102.0, 121.64, 16)
    df_ipo = pd.DataFrame(
        {
            "Open": closes_16 - 1.2,
            "High": closes_16 + 2.4,
            "Low": closes_16 - 2.1,
            "Close": closes_16,
            "Volume": np.full(16, 4_500_000.0),
        },
        index=dates_16,
    )
    payload_ipo = build_chart_payload_v2("ANT", "1d", df_ipo, meta={"name": "Anthropic, PBC"})
    assert payload_ipo["ipo_limited"] is True
    assert len(payload_ipo["bars"]) == 16
    assert all(b["signal"] is None for b in payload_ipo["bars"])
    assert payload_ipo["bars"][-1]["ema10"] is not None
    assert payload_ipo["sr_ladder"] is not None
    assert payload_ipo["meta"]["adr_20"] > 0

    # 2. 成熟标的（60 日）：应返回 last_bar_date，若有 signal 则必带 signal_date
    df_mature = _sample_daily_df(60)
    ind = compute_daily_indicators(df_mature, include_bars=False, symbol="NVDA")
    assert ind is not None
    assert ind["last_bar_date"] == df_mature.index[-1].strftime("%Y-%m-%d")
    if ind["signal"]:
        assert ind["signal_date"] == ind["last_bar_date"]
    else:
        assert ind["signal_date"] is None


def test_new_ipo_short_window_checkup_causal_and_no_50_200_rules() -> None:
    from zenoview_v2_engine import build_chart_payload_v2

    # 构造 17 日次新股行情（贴近 ANT：首日高换手、随后回落至均线下方、再放量站上 10/20 日线并创上市新高）
    dates_17 = pd.bdate_range("2026-11-19", periods=17)
    closes_17 = np.array(
        [
            110.0, 91.0, 92.0, 82.0, 79.0, 88.0, 102.0, 104.0, 106.0,
            118.0, 125.0, 117.0, 114.0, 117.0, 118.5, 121.0, 126.5,
        ],
        dtype=float,
    )
    opens_17 = closes_17 - np.array([2.0, 4.0, -1.0, 3.0, 2.0, -5.0, -6.0, -1.5, -1.0, -5.0, -3.0, 3.0, 2.0, -1.5, -1.0, -2.0, -3.5])
    highs_17 = np.maximum(opens_17, closes_17) + 2.0
    lows_17 = np.minimum(opens_17, closes_17) - 1.8
    vols_17 = np.array(
        [
            8_000_000, 2_500_000, 1_900_000, 1_700_000, 1_600_000,
            2_100_000, 2_800_000, 1_800_000, 1_650_000, 3_600_000,
            3_900_000, 1_800_000, 1_200_000, 1_500_000, 1_400_000,
            1_900_000, 4_200_000,
        ],
        dtype=float,
    )
    df_17 = pd.DataFrame(
        {
            "Open": opens_17,
            "High": highs_17,
            "Low": lows_17,
            "Close": closes_17,
            "Volume": vols_17,
        },
        index=dates_17,
    )

    payload_17 = build_chart_payload_v2("ANT", "1d", df_17, meta={"name": "Anthropic, PBC"})
    assert payload_17["ipo_limited"] is True
    assert payload_17["ipo_trading_days"] == 17
    assert payload_17["checkup_mode"] == "ipo_short"
    assert all(b["signal"] is None for b in payload_17["bars"])
    assert payload_17["bars"][0]["checkup"] == {"good": [], "bad": []}

    all_events = [
        evt
        for b in payload_17["bars"]
        for evt in (b["checkup"]["good"] + b["checkup"]["bad"])
    ]
    assert len(all_events) > 0
    assert all("50 日" not in evt and "200 日" not in evt for evt in all_events)

    # 严格因果检验：截断至前 12 日的结果必须与 17 日前 12 根 K 线的体检完全一致
    payload_12 = build_chart_payload_v2("ANT", "1d", df_17.iloc[:12], meta={"name": "Anthropic, PBC"})
    for idx in range(12):
        assert payload_12["bars"][idx]["checkup"] == payload_17["bars"][idx]["checkup"]

    # 不足 5 日的超新次新股：暂不开启短周期体检，保持空事件与 ipo_wait 模式
    payload_3 = build_chart_payload_v2("ANT", "1d", df_17.iloc[:3], meta={"name": "Anthropic, PBC"})
    assert payload_3["ipo_limited"] is True
    assert payload_3["ipo_trading_days"] == 3
    assert payload_3["checkup_mode"] == "ipo_wait"
    assert all(b["checkup"] == {"good": [], "bad": []} for b in payload_3["bars"])
    assert all(b["signal"] is None for b in payload_3["bars"])


def test_us_intraday_extended_hours_prepost_sessions_and_rth_levels() -> None:
    import json
    import tempfile
    from zenoview_ondemand_cache import OnDemandCacheEngine
    from zenoview_v2_engine import build_chart_payload_v2

    # 构造连续 2 个美股交易日、覆盖 04:00–19:55 ET 的 5 分钟数据（次日包含盘前+常规盘前1小时）
    times = list(pd.date_range("2026-12-14 04:00", "2026-12-14 19:55", freq="5min", tz="America/New_York")) + list(
        pd.date_range("2026-12-15 04:00", "2026-12-15 10:30", freq="5min", tz="America/New_York")
    )
    rows = []
    for ts in times:
        m = ts.hour * 60 + ts.minute
        # 刻意在昨日盘前/盘后造极端高/低毛刺，验证 RTH 锚定 PDH/PDL 不受盘前盘后毛刺污染
        if ts.day == 14 and m < 570:
            rows.append((130.0, 150.0, 129.0, 131.0, 1000.0))
        elif ts.day == 14 and m >= 960:
            rows.append((110.0, 112.0, 90.0, 111.0, 1200.0))
        elif ts.day == 14:
            rows.append((120.0, 125.0, 115.0, 122.0, 50_000.0))
        elif m < 570:
            rows.append((123.0, 124.0, 122.5, 123.5, 2_000.0))
        else:
            rows.append((124.0, 124.5, 123.0, 124.2, 30_000.0))
    df_eth = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], index=pd.DatetimeIndex(times))

    # 1. extended=False：保持原常规盘 (09:30–16:00 ET)
    p_rth = build_chart_payload_v2("NVDA", "5m", df_eth, extended=False)
    assert p_rth["extended_hours"] is False
    assert all(b["session"] == "RTH" for b in p_rth["bars"])
    assert p_rth["intraday_levels"]["pdh"] == 125.0
    assert p_rth["intraday_levels"]["pdl"] == 115.0

    # 2. extended=True：输出 PRE / RTH / POST 三时段标签，且昨日 PDH/PDL 仍严格取自常规盘
    p_ext = build_chart_payload_v2("NVDA", "5m", df_eth, extended=True)
    assert p_ext["extended_hours"] is True
    sessions = {b["session"] for b in p_ext["bars"]}
    assert {"PRE", "RTH", "POST"}.issubset(sessions)
    assert p_ext["bars"][0]["session"] == "PRE"
    assert any(b["time"].startswith("2026-12-15 08:") and b["session"] == "PRE" for b in p_ext["bars"])
    assert p_ext["intraday_levels"]["pdh"] == 125.0
    assert p_ext["intraday_levels"]["pdl"] == 115.0

    # 3. 4H 扩展时段聚合成 04:00 / 09:30 / 13:30 / 16:00 四档，不跨时段混合
    p_4h_ext = build_chart_payload_v2("NVDA", "4h", df_eth, extended=True)
    bar_times_4h = [b["time"] for b in p_4h_ext["bars"]]
    assert "2026-12-14 04:00" in bar_times_4h
    assert "2026-12-14 09:30" in bar_times_4h
    assert "2026-12-14 13:30" in bar_times_4h
    assert "2026-12-14 16:00" in bar_times_4h

    # 4. OnDemandCacheEngine 对 ext=True/False 严格分键缓存并兼容 2-arg 与 3-arg fetcher
    with tempfile.TemporaryDirectory() as td:
        calls = []

        def fetcher_3arg(sym: str, tf: str, extended: bool = False):
            calls.append((sym, tf, extended))
            return df_eth, None

        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=fetcher_3arg)
        st0, b0 = eng.get_chart_bytes("NVDA", "5m", extended=False)
        st1, b1 = eng.get_chart_bytes("NVDA", "5m", extended=True)
        assert st0 == 200 and st1 == 200
        d0 = json.loads(b0.decode("utf-8"))
        d1 = json.loads(b1.decode("utf-8"))
        assert d0["extended_hours"] is False and d1["extended_hours"] is True
        assert len(d1["bars"]) > len(d0["bars"])
        assert calls == [("NVDA", "5m", False), ("NVDA", "5m", True)]


def test_prepost_bad_tick_despiker_cleans_isolated_spike_preserves_news_and_rth() -> None:
    from zenoview_v2_engine import build_chart_payload_v2

    idx = pd.DatetimeIndex(
        [
            "2026-12-15 08:50",
            "2026-12-15 08:51",
            "2026-12-15 08:52",  # 孤立 Form-T 向下插针毛刺 (433.97 -> 428.19 -> 433.90)
            "2026-12-15 08:53",
            "2026-12-15 08:54",  # 真实盘前突发利空下跌并维持在 425 一线（绝不可误抹）
            "2026-12-15 08:55",
            "2026-12-15 09:30",  # 常规盘开盘针刺/波动（绝不可触碰 RTH）
            "2026-12-15 09:31",
            "2026-12-15 09:32",
        ]
    ).tz_localize("America/New_York")
    df = pd.DataFrame(
        [
            (433.90, 433.95, 433.85, 433.90, 0.0),
            (433.80, 433.90, 433.75, 433.75, 0.0),
            (433.97, 433.97, 428.19, 428.19, 0.0),
            (433.90, 433.99, 433.90, 433.99, 0.0),
            (433.90, 433.95, 424.90, 425.00, 0.0),
            (425.00, 425.20, 424.60, 424.80, 0.0),
            (425.10, 425.50, 424.90, 425.20, 100000.0),
            (425.20, 425.30, 419.00, 419.50, 200000.0),
            (425.10, 425.40, 424.80, 425.10, 150000.0),
        ],
        columns=["Open", "High", "Low", "Close", "Volume"],
        index=idx,
    )

    payload = build_chart_payload_v2("MSFT", "1m", df, extended=True)
    by_time = {b["time"]: b for b in payload["bars"]}

    # 1. 08:52 孤立暗盘毛刺被抹平至邻近合法区间
    b_spike = by_time["2026-12-15 08:52"]
    assert b_spike["low"] >= 433.5
    assert b_spike["close"] >= 433.5

    # 2. 08:54 真实新闻跳空并持续在 425 一线未回跳 -> 完整保留
    b_news = by_time["2026-12-15 08:54"]
    assert b_news["low"] == 424.9
    assert b_news["close"] == 425.0

    # 3. 09:31 RTH 常规盘绝不被盘前去刺逻辑修改
    b_rth = by_time["2026-12-15 09:31"]
    assert b_rth["low"] == 419.0
    assert b_rth["close"] == 419.5


def test_intraday_sr_ladder_is_per_timeframe_not_overwritten_by_daily(tmp_path):
    import math

    idx_1d = pd.date_range("2026-06-01", periods=140, freq="B", tz="America/New_York")
    df_1d = pd.DataFrame(
        {
            "Open": [700.0 + (i % 25) * 4.0 for i in range(140)],
            "High": [712.0 + (i % 25) * 4.5 for i in range(140)],
            "Low": [690.0 + (i % 25) * 3.5 for i in range(140)],
            "Close": [705.0 + (i % 25) * 4.0 for i in range(140)],
            "Volume": [25_000_000 for _ in range(140)],
        },
        index=idx_1d,
    )
    # Keep last close around 766.0 while daily range spans 690..820
    df_1d.iloc[-1, df_1d.columns.get_loc("Close")] = 766.0

    idx_1m = pd.date_range("2026-12-15 09:30", periods=180, freq="1min", tz="America/New_York")
    df_1m = pd.DataFrame(
        {
            "Open": [761.0 + math.sin(i * 0.25) * 3.5 for i in range(180)],
            "High": [762.0 + math.sin(i * 0.25) * 3.8 + 0.6 for i in range(180)],
            "Low": [760.0 + math.sin(i * 0.25) * 3.8 - 0.6 for i in range(180)],
            "Close": [761.2 + math.sin(i * 0.25) * 3.5 for i in range(180)],
            "Volume": [180_000 for _ in range(180)],
        },
        index=idx_1m,
    )
    df_1m.iloc[-1, df_1m.columns.get_loc("Close")] = 763.0

    idx_5m = pd.date_range("2026-12-12 09:30", periods=120, freq="5min", tz="America/New_York")
    df_5m = pd.DataFrame(
        {
            "Open": [758.0 + math.sin(i * 0.20) * 6.5 for i in range(120)],
            "High": [759.5 + math.sin(i * 0.20) * 7.0 + 1.0 for i in range(120)],
            "Low": [756.5 + math.sin(i * 0.20) * 7.0 - 1.0 for i in range(120)],
            "Close": [758.2 + math.sin(i * 0.20) * 6.5 for i in range(120)],
            "Volume": [450_000 for _ in range(120)],
        },
        index=idx_5m,
    )
    df_5m.iloc[-1, df_5m.columns.get_loc("Close")] = 763.0

    def fake_fetcher(sym, tf, extended=False):
        if tf == "1d":
            return df_1d, None
        if tf == "1m":
            return df_1m, None
        if tf == "5m":
            return df_5m, None
        raise AssertionError(f"unexpected tf={tf}")

    engine = OnDemandCacheEngine(cache_dir=str(tmp_path), chart_fetcher=fake_fetcher)
    # 1. Warm 1d cache first (populates _sr_ladder_cache["MU"] with wide daily R1/S1)
    st_1d, b_1d = engine.get_chart_bytes("MU", "1d")
    assert st_1d == 200
    sr_1d = json.loads(b_1d.decode("utf-8"))["sr_ladder"]
    assert sr_1d["tf"] == "1d"

    # 2. Intraday 1m and 5m must compute their own tight timeframe S/R rather than reusing daily cache
    st_1m, b_1m = engine.get_chart_bytes("MU", "1m", extended=True)
    st_5m, b_5m = engine.get_chart_bytes("MU", "5m", extended=True)
    assert st_1m == 200 and st_5m == 200
    doc_1m = json.loads(b_1m.decode("utf-8"))
    doc_5m = json.loads(b_5m.decode("utf-8"))
    sr_1m = doc_1m["sr_ladder"]
    sr_5m = doc_5m["sr_ladder"]

    assert sr_1m["tf"] == "1m"
    assert sr_5m["tf"] == "5m"
    c_1m = doc_1m["bars"][-1]["close"]
    c_5m = doc_5m["bars"][-1]["close"]
    assert sr_1m["r2"] > sr_1m["r1"] > c_1m > sr_1m["s1"] > sr_1m["s2"] > 0
    assert sr_5m["r2"] > sr_5m["r1"] > c_5m > sr_5m["s1"] > sr_5m["s2"] > 0
    assert sr_1m["buffer_pct"] < sr_1d["buffer_pct"]
    assert (sr_1m["r1"] - sr_1m["s1"]) < (sr_1d["r1"] - sr_1d["s1"])
    assert sr_1m != sr_5m and sr_1m != sr_1d
