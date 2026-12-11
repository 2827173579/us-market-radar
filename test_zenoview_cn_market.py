# -*- coding: utf-8 -*-
import json
import os
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = ROOT_DIR / "web-terminal" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from zenoview_cn_universe import (
    cn_pinyin_initials,
    is_cn_etf_symbol,
    normalize_cn_symbol,
    to_tencent_symbol,
)
from zenoview_ondemand_cache import (
    OnDemandCacheEngine,
    _clean_cn_intraday_auction_volumes,
    is_cn_market_open_cst,
    validate_symbol,
)
from zenoview_readonly_server import create_zenoview_readonly_server
from zenoview_v2_engine import compute_daily_indicators


def _make_cn_df(days: int = 260, start: float = 100.0, drift: float = 0.002) -> pd.DataFrame:
    rng = np.random.default_rng(123)
    dates = pd.bdate_range("2025-11-01", periods=days)
    rets = rng.normal(drift, 0.014, size=days)
    closes = start * np.cumprod(1.0 + rets)
    opens = closes * (1.0 + rng.normal(0.0, 0.004, size=days))
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.002, 0.015, size=days))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.002, 0.015, size=days))
    vols = rng.uniform(1_000_000, 3_500_000, size=days)
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=dates,
    )


def test_cn_symbol_normalization_etf_and_pinyin() -> None:
    assert normalize_cn_symbol("600519") == "600519.SS"
    assert normalize_cn_symbol("300750") == "300750.SZ"
    assert normalize_cn_symbol("588200") == "588200.SS"
    assert normalize_cn_symbol("159995") == "159995.SZ"
    assert normalize_cn_symbol("920000") == "920000.BJ"
    assert normalize_cn_symbol("sh600519") == "600519.SS"
    assert to_tencent_symbol("600519.SS") == "sh600519"
    assert to_tencent_symbol("300750.SZ") == "sz300750"

    assert is_cn_etf_symbol("588200.SS") is True
    assert is_cn_etf_symbol("159995.SZ") is True
    assert is_cn_etf_symbol("600519.SS") is False
    assert is_cn_etf_symbol("000300.SS") is False

    # validate_symbol 保留现有 APAC 指数白名单，同时规范 6 位 A 股代码
    assert validate_symbol("000688") == "000688"
    assert validate_symbol("399006") == "399006"
    assert validate_symbol("600519") == "600519.SS"
    assert validate_symbol("300750.SZ") == "300750.SZ"

    # 纯 Python 零依赖拼音首字母（含多音字）
    assert cn_pinyin_initials("贵州茅台") == "gzmt"
    assert cn_pinyin_initials("宁德时代") == "ndsd"
    assert cn_pinyin_initials("招商银行") == "zsyh"
    assert cn_pinyin_initials("科创芯片ETF") == "kcxpetf"


def test_cn_intraday_lunch_and_auction_smoothing() -> None:
    idx = pd.DatetimeIndex([
        pd.Timestamp("2026-12-10 09:30"),
        pd.Timestamp("2026-12-10 09:35"),
        pd.Timestamp("2026-12-10 10:00"),
        pd.Timestamp("2026-12-10 10:30"),
        pd.Timestamp("2026-12-10 11:00"),
        pd.Timestamp("2026-12-10 11:30"),
        pd.Timestamp("2026-12-10 13:00"),
        pd.Timestamp("2026-12-10 14:55"),
    ])
    df = pd.DataFrame(
        {
            "open": [10.0] * len(idx),
            "high": [10.2] * len(idx),
            "low": [9.9] * len(idx),
            "close": [10.1] * len(idx),
            # 09:30 竞价脉冲达到中位量 20 倍
            "volume": [2_000_000.0, 100_000.0, 95_000.0, 110_000.0, 105_000.0, 100_000.0, 98_000.0, 1_500_000.0],
        },
        index=idx,
    )
    cleaned = _clean_cn_intraday_auction_volumes(df)
    med = float(df["volume"].iloc[1:7].median())
    assert float(cleaned["volume"].iloc[0]) <= 3.05 * med
    assert float(cleaned["volume"].iloc[-1]) <= 3.05 * med


def test_cn_quotes_strict_cst_hibernation_zero_http() -> None:
    # 2026-12-11 08:00 CST (UTC+8) -> 盘前未开盘 -> 休眠
    # 2026-12-11 10:30 CST -> 早盘交易中 -> 放行
    # 2026-12-11 12:15 CST -> 午休 -> 休眠
    # 2026-12-11 15:30 CST -> 收盘后 -> 休眠
    # 2026-12-12 10:30 CST (周六) -> 周末 -> 休眠
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    cst = ZoneInfo("Asia/Shanghai")
    ts_pre = datetime(2026, 12, 11, 8, 0, tzinfo=cst).astimezone(timezone.utc).timestamp()
    ts_open = datetime(2026, 12, 11, 10, 30, tzinfo=cst).astimezone(timezone.utc).timestamp()
    ts_lunch = datetime(2026, 12, 11, 12, 15, tzinfo=cst).astimezone(timezone.utc).timestamp()
    ts_closed = datetime(2026, 12, 11, 15, 30, tzinfo=cst).astimezone(timezone.utc).timestamp()
    ts_sat = datetime(2026, 12, 12, 10, 30, tzinfo=cst).astimezone(timezone.utc).timestamp()

    assert is_cn_market_open_cst(ts_pre) is False
    assert is_cn_market_open_cst(ts_open) is True
    assert is_cn_market_open_cst(ts_lunch) is False
    assert is_cn_market_open_cst(ts_closed) is False
    assert is_cn_market_open_cst(ts_sat) is False

    with tempfile.TemporaryDirectory() as td:
        eng = OnDemandCacheEngine(cache_dir=td)
        http_calls = []

        def fake_fetcher(syms):
            http_calls.append(list(syms))
            return {
                "600519.SS": {
                    "symbol": "600519.SS",
                    "name": "贵州茅台",
                    "p": 1533.41,
                    "c": 1.25,
                    "currency": "CNY",
                    "decimals": 2,
                    "is_etf": False,
                }
            }

        # 闭市休眠期间，即使强制传 fake_fetcher 也绝不触发外部网络
        st_closed, body_closed = eng.get_cn_quotes_bytes("600519.SS", now_utc=ts_closed, cn_fetcher=fake_fetcher)
        assert st_closed == 200
        assert len(http_calls) == 0
        doc_closed = json.loads(body_closed.decode("utf-8"))
        assert doc_closed["hibernated"] is True
        assert doc_closed["market_status"] == "CLOSED"

        # 交易时段内，触发一次拉取并缓存到闭市兜底
        st_open, body_open = eng.get_cn_quotes_bytes("600519.SS", now_utc=ts_open, cn_fetcher=fake_fetcher)
        assert st_open == 200
        assert len(http_calls) == 1
        doc_open = json.loads(body_open.decode("utf-8"))
        assert doc_open["market_status"] == "OPEN"
        assert doc_open["quotes"]["600519.SS"]["p"] == 1533.41


def test_cn_server_chart_etf_decimals_options_short_circuit_and_ai() -> None:
    with tempfile.TemporaryDirectory() as td:
        df_etf = _make_cn_df(days=260, start=1.123, drift=0.002)
        bench_df = _make_cn_df(days=260, start=3800.0, drift=0.0008)

        with open(os.path.join(td, "apac_ml_predictions.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "updated_at": "2026-12-11T07:00:00Z",
                    "by_ticker": {
                        "588200": {
                            "calibrated_win_rate_pct": 63.5,
                            "calibrated_short_win_rate_pct": 28.0,
                            "target_profit_price": 1.324,
                            "target_profit_pct": 12.5,
                            "stop_loss_price": 1.089,
                            "stop_loss_pct": 5.2,
                            "sector_cn": "半导体",
                        }
                    },
                },
                f,
            )

        def fake_chart_fetcher(sym: str, tf: str):
            if tf in ("1d", "1w"):
                return df_etf.copy(), bench_df["Close"]
            intra_idx = pd.DatetimeIndex([
                pd.Timestamp("2026-12-10 09:35"),
                pd.Timestamp("2026-12-10 09:40"),
                pd.Timestamp("2026-12-10 13:05"),
            ])
            idf = pd.DataFrame(
                {
                    "Open": [1.120, 1.125, 1.130],
                    "High": [1.128, 1.132, 1.136],
                    "Low": [1.118, 1.122, 1.128],
                    "Close": [1.125, 1.131, 1.134],
                    "Volume": [12_000_000.0, 1_500_000.0, 1_800_000.0],
                },
                index=intra_idx,
            )
            return idf, None

        eng = OnDemandCacheEngine(cache_dir=td, chart_fetcher=fake_chart_fetcher)
        srv = create_zenoview_readonly_server(
            host="127.0.0.1",
            port=0,
            cache_dir=td,
            ondemand_engine=eng,
            auth_required=False,
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            # 1) CN ETF 日线保留 3 位小数与人民币口径
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=588200.SS&tf=1d", timeout=5) as r:
                d1 = json.loads(r.read().decode("utf-8"))
            assert d1["meta"]["currency"] == "CNY"
            assert d1["meta"]["decimals"] == 3
            assert d1["meta"]["market"] == "CN"
            assert d1["has_options"] is False
            assert len(d1["bars"]) > 100
            assert isinstance(d1["sr_ladder"]["s1"], float)

            # 2) CN 分时仅返回净量与水平位、0 买卖信号
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/chart?symbol=588200.SS&tf=5m", timeout=5) as r:
                m5 = json.loads(r.read().decode("utf-8"))
            assert m5["signals"] == []
            assert m5["signal_daily_only"] is True
            assert m5["meta"]["decimals"] == 3
            assert all(b["signal"] is None for b in m5["bars"])

            # 3) CN 期权墙短路，不消耗外网请求
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/options_wall?symbol=588200.SS", timeout=5) as r:
                ow = json.loads(r.read().decode("utf-8"))
            assert ow["has_options"] is False and ow["status"] == "not_applicable"

            # 4) 只读 AI 接口复用 apac_ml_predictions.json
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ai_prediction?symbol=588200.SS", timeout=5) as r:
                ai = json.loads(r.read().decode("utf-8"))
            assert ai["covered"] is True
            assert ai["long_win_rate"] == 63.5
            assert ai["long_target"] == 1.324
        finally:
            srv.shutdown()
            srv.server_close()


def test_cn_zero_lookahead_prefix_truncation_blind_test() -> None:
    """对模拟 600519.SS 与 300750.SZ 执行物理截断与未来毒化零未来因子盲测。"""
    bench_df = _make_cn_df(days=280, start=3800.0, drift=0.0007)
    for sym, start_px in (("600519.SS", 1500.0), ("300750.SZ", 220.0)):
        df = _make_cn_df(days=280, start=start_px, drift=0.0022)
        df.iloc[180:188, df.columns.get_loc("Close")] *= 1.14
        df.iloc[180:188, df.columns.get_loc("High")] *= 1.15
        df.iloc[180:188, df.columns.get_loc("Volume")] *= 3.1

        full = compute_daily_indicators(df, spy_close=bench_df["Close"], include_bars=True, symbol=sym)
        assert full is not None
        full_by_day = {b["time"]: b for b in full["bars"]}

        for cut_idx in (190, 215, 240, 255):
            cut_date = df.index[cut_idx].strftime("%Y-%m-%d")
            # A. 物理截断
            df_cut = df.iloc[: cut_idx + 1].copy()
            b_cut = bench_df["Close"].iloc[: cut_idx + 1].copy()
            res_cut = compute_daily_indicators(df_cut, spy_close=b_cut, include_bars=True, symbol=sym)
            assert res_cut is not None
            cut_by_day = {b["time"]: b for b in res_cut["bars"]}

            # B. 未来 K 线极端毒化（x10 暴涨）
            df_poison = df.copy()
            df_poison.iloc[cut_idx + 1 :, df_poison.columns.get_loc("Close")] *= 10.0
            df_poison.iloc[cut_idx + 1 :, df_poison.columns.get_loc("High")] *= 10.0
            res_poison = compute_daily_indicators(df_poison, spy_close=bench_df["Close"], include_bars=True, symbol=sym)
            assert res_poison is not None
            poison_by_day = {b["time"]: b for b in res_poison["bars"]}

            assert cut_date in full_by_day and cut_date in cut_by_day and cut_date in poison_by_day
            for k in ("signal", "ema10", "ema20", "ema50", "ema200", "vol_color", "health_bands", "checkup"):
                assert full_by_day[cut_date][k] == cut_by_day[cut_date][k]
                assert full_by_day[cut_date][k] == poison_by_day[cut_date][k]


def test_bare_apac_cn_etf_routes_to_tencent_qfq(monkeypatch) -> None:
    """裸 6 位亚太 A 股 ETF (159562 / 588170) 必须走腾讯 qfq 主源且保留 3 位人民币小数，不误走 Yahoo 复权脏柱。"""
    import yfinance as yf
    import zenoview_ondemand_cache as oc

    tencent_calls = []
    yf_calls = []

    def fake_tencent_daily(cn_sym: str, limit: int = 400, timeout: float = 7.5):
        tencent_calls.append(cn_sym)
        return _make_cn_df(days=260, start=1.200, drift=0.001), "MockETF"

    def fail_if_yf_called(*args, **kwargs):
        yf_calls.append((args, kwargs))
        raise AssertionError("yf.download should not be called when Tencent qfq returns >= 25 bars")

    monkeypatch.setattr(oc, "_fetch_cn_tencent_daily_df", fake_tencent_daily)
    monkeypatch.setattr(oc, "_get_cached_hs300_close", lambda *a, **kw: _make_cn_df(days=260, start=3800.0, drift=0.0005)["Close"])
    monkeypatch.setattr(yf, "download", fail_if_yf_called)

    for bare_code, expected_canon in (("159562", "159562.SZ"), ("588170", "588170.SS")):
        df_out, bench = oc._default_chart_fetcher(bare_code, "1d")
        assert len(df_out) == 260
        assert bench is not None
        assert expected_canon in tencent_calls
    assert yf_calls == []

    with tempfile.TemporaryDirectory() as td:
        eng = oc.OnDemandCacheEngine(
            cache_dir=td,
            chart_fetcher=lambda s, tf: oc._default_chart_fetcher(s, tf),
        )
        status, body = eng.get_chart_bytes("159562", "1d")
        assert status == 200
        doc = json.loads(body.decode("utf-8"))
        assert doc["symbol"] == "159562"
        assert doc["meta"]["currency"] == "CNY"
        assert doc["meta"]["decimals"] == 3
        assert len(doc["bars"]) > 100


def test_cn_v32b_strict_buy_trim_sell_order() -> None:
    """验证 v3.2b 引擎主源与母仓镜像 SHA256 一致，且 A 股日线严格保持 BUY -> TRIM -> SELL 闭环无倒挂。"""
    import hashlib
    ws_dir = os.path.dirname(os.path.abspath(__file__))
    root_eng = os.path.join(ws_dir, "zenoview_v2_engine.py")
    web_eng = os.path.join(ws_dir, "web-terminal", "scripts", "zenoview_v2_engine.py")
    h1 = hashlib.sha256(open(root_eng, "rb").read()).hexdigest()
    h2 = hashlib.sha256(open(web_eng, "rb").read()).hexdigest()
    assert h1 == h2, f"Engine mirror drift detected: {h1} != {h2}"

    bench_df = _make_cn_df(days=280, start=3800.0, drift=0.0005)
    df = _make_cn_df(days=280, start=1.200, drift=0.0020)
    df.iloc[180:188, df.columns.get_loc("Close")] *= 1.16
    df.iloc[180:188, df.columns.get_loc("High")] *= 1.18
    df.iloc[180:188, df.columns.get_loc("Volume")] *= 3.5

    res = compute_daily_indicators(df, spy_close=bench_df["Close"], include_bars=True, symbol="588200.SS")
    assert res is not None
    in_pos = False
    for b in res["bars"]:
        sig = b.get("signal")
        if sig == "BUY":
            in_pos = True
        elif sig == "TRIM":
            assert in_pos, f"TRIM before BUY detected on {b['time']}"
        elif sig == "SELL":
            in_pos = False
