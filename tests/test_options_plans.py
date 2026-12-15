# -*- coding: utf-8 -*-
import json
import threading
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from zenoview_options_hub import OptionsHubEngine, bs_price_and_greeks
from zenoview_options_plans import (
    OptionsPlanEngine,
    get_us_market_session,
)
from zenoview_readonly_server import create_zenoview_readonly_server


class _FixedClock:
    def __init__(self, ts: float) -> None:
        self._ts = ts

    def __call__(self) -> float:
        return self._ts

    def set(self, ts: float) -> None:
        self._ts = ts


def _make_ts_ny(y: int, m: int, d: int, hh: int, mm: int) -> float:
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/New_York")).timestamp()


class _MockYahooTicker:
    def __init__(self, spot: float, chains_by_exp: dict) -> None:
        self._spot = spot
        self._chains = chains_by_exp

    @property
    def options(self):
        return tuple(sorted(self._chains.keys()))

    @property
    def fast_info(self):
        return {"lastPrice": self._spot}

    def option_chain(self, expiry: str):
        calls, puts = self._chains[expiry]
        return SimpleNamespace(calls=list(calls), puts=list(puts))


def _write_bull_ctx(tmp_path, sym: str, spot: float, r1: float, r2: float, s1: float, sl: float, macro_light: str = "green", macro_banner: str = ""):
    (tmp_path / "zenoview_dashboard.json").write_text(
        json.dumps({
            "market_stance": {"light": macro_light, "banner_text": macro_banner},
            "universe": [{"symbol": sym, "price": spot, "stage": 2, "zeno_score": 82, "ema10": spot * 0.99, "sma50": spot * 0.94, "atr14": spot * 0.025}],
        }),
        encoding="utf-8",
    )
    (tmp_path / "latest_radar_snapshot.json").write_text(
        json.dumps({"tickers": {sym: {"is_bull_trend": True, "ema20": spot * 0.975}}}),
        encoding="utf-8",
    )
    (tmp_path / "daily_sr_anchors.json").write_text(
        json.dumps({"anchors": {sym: {"anchor_s1": s1, "anchor_s2": sl * 0.96, "anchor_sl": sl, "anchor_r1": r1, "anchor_r2": r2}}}),
        encoding="utf-8",
    )


def test_dte_guard_and_10_to_35_preference(tmp_path):
    # 美股常规盘中 2026-12-14 11:00 ET
    clock = _FixedClock(_make_ts_ny(2026, 12, 14, 11, 0))
    _write_bull_ctx(tmp_path, "NVDA", spot=130.0, r1=140.0, r2=150.0, s1=126.0, sl=124.0)

    # 场景 A：只有 < 7 DTE 的末日合约 -> 必须严格观望
    short_only = {
        "2026-12-16": (
            [{"contractSymbol": "NVDA_2D", "strike": 130.0, "bid": 2.4, "ask": 2.5, "lastPrice": 2.45, "impliedVolatility": 0.45, "openInterest": 5000, "volume": 1000}],
            [{"contractSymbol": "NVDA_2D_P", "strike": 130.0, "bid": 2.2, "ask": 2.3, "lastPrice": 2.25, "impliedVolatility": 0.45, "openInterest": 5000, "volume": 1000}],
        )
    }

    # 场景 B：同时有 2D, 18D, 45D -> 必须选中 18D (10-35 DTE) 且跳过 2D/45D
    multi_exps = {
        "2026-12-16": short_only["2026-12-16"],
        "2027-01-01": (
            [
                {"contractSymbol": "NVDA_18D_BAD_SPREAD", "strike": 130.0, "bid": 4.0, "ask": 5.5, "lastPrice": 4.7, "impliedVolatility": 0.45, "openInterest": 2000, "volume": 500},
                {"contractSymbol": "NVDA_18D_GOOD", "strike": 131.0, "bid": 4.65, "ask": 4.85, "lastPrice": 4.75, "impliedVolatility": 0.45, "openInterest": 2000, "volume": 500},
            ],
            [
                {"contractSymbol": "NVDA_18D_P", "strike": 130.0, "bid": 4.80, "ask": 5.00, "lastPrice": 4.90, "impliedVolatility": 0.45, "openInterest": 2000, "volume": 500},
            ],
        ),
        "2027-01-29": short_only["2026-12-16"],
    }

    state = {"chains": short_only}
    hub = OptionsHubEngine(
        cache_dir=str(tmp_path),
        clock=clock,
        yf_ticker_factory=lambda s: _MockYahooTicker(130.0, state["chains"]),
    )
    plans = OptionsPlanEngine(
        hub_engine=hub,
        cache_dir=str(tmp_path),
        clock=clock,
        earnings_fetcher=lambda s: None,
        enable_background_scanner=False,
    )

    st_a, doc_a = plans.build_single_plan("NVDA")
    assert st_a == 200
    assert doc_a["status"] == "watch"
    assert "< 7 DTE" in doc_a["watch_reason"]
    assert doc_a["primary_plan"] is None

    # 换新 hub 绕过 90s 缓存测场景 B
    hub_b = OptionsHubEngine(
        cache_dir=str(tmp_path),
        clock=clock,
        yf_ticker_factory=lambda s: _MockYahooTicker(130.0, multi_exps),
    )
    plans_b = OptionsPlanEngine(
        hub_engine=hub_b,
        cache_dir=str(tmp_path),
        clock=clock,
        earnings_fetcher=lambda s: None,
        enable_background_scanner=False,
    )
    st_b, doc_b = plans_b.build_single_plan("NVDA")
    assert st_b == 200
    assert doc_b["status"] == "plan"
    p = doc_b["primary_plan"]
    assert p["expiry"] == "2027-01-01"
    assert p["dte"] >= 10.0
    # 点差 > 12% 的 NVDA_18D_BAD_SPREAD 被严格拦截，选中 NVDA_18D_GOOD
    assert p["contract_symbol"] == "NVDA_18D_GOOD"
    assert p["spread_pct"] <= 12.0


def test_theta_deduction_rr_guard_and_earnings_warning(tmp_path):
    clock = _FixedClock(_make_ts_ny(2026, 12, 14, 11, 0))
    # 设置极大目标空间保证达标 vs 极窄空间验证 RR < 1.8 返回观望
    _write_bull_ctx(tmp_path, "MU", spot=100.0, r1=108.0, r2=116.0, s1=96.0, sl=94.0)

    good_chain = {
        "2027-01-01": (
            [{"contractSymbol": "MU_C100", "strike": 100.0, "bid": 3.80, "ask": 3.90, "lastPrice": 3.85, "impliedVolatility": 0.42, "openInterest": 1500, "volume": 300}],
            [{"contractSymbol": "MU_P100", "strike": 100.0, "bid": 3.60, "ask": 3.70, "lastPrice": 3.65, "impliedVolatility": 0.42, "openInterest": 1500, "volume": 300}],
        )
    }
    # 临近 3 天后财报
    ed = datetime.fromtimestamp(clock() + 3 * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    hub = OptionsHubEngine(cache_dir=str(tmp_path), clock=clock, yf_ticker_factory=lambda s: _MockYahooTicker(100.0, good_chain))
    plans = OptionsPlanEngine(
        hub_engine=hub,
        cache_dir=str(tmp_path),
        clock=clock,
        earnings_fetcher=lambda s: {"earnings_date": ed},
        enable_background_scanner=False,
    )
    st, doc = plans.build_single_plan("MU")
    assert st == 200
    assert doc["status"] == "plan"
    assert doc["earnings_warning"]["within_7d"] is True
    assert "临近财报" in doc["earnings_warning"]["badge"]

    p = doc["primary_plan"]
    assert p["t1_theta_days"] >= 2.0
    assert p["t2_theta_days"] >= 4.0
    # T2 价格必须严格低于“0 时间损耗”测算出的 BS 价
    zero_decay_t2 = bs_price_and_greeks(p["spot_t2"], p["strike"], p["dte"] / 365.0, 0.42, "C", r=0.042)["price"]
    assert p["opt_t2_price"] < zero_decay_t2
    assert p["rr_t1"] >= 1.2
    assert p["rr_blended"] >= 1.8
    assert p["asset_noun"] == "正股"
    assert p["min_qty"] == 1
    assert any("盈亏平衡价" in r and "正股" in r for r in p["reasons"])
    assert not any("Theta 验证" in r for r in p["reasons"])

    # 边界测试：T1 盈亏比 < 1.2 时即使 T2 很高也必须拦截进入 watch
    _write_bull_ctx(tmp_path, "MU", spot=100.0, r1=102.0, r2=110.0, s1=96.0, sl=94.0, macro_light="red", macro_banner="市场调整中 · 防守为主")
    t1_weak_chain = {
        "2027-01-01": (
            [{"contractSymbol": "MU_T1_WEAK", "strike": 100.0, "bid": 4.2, "ask": 4.3, "lastPrice": 4.25, "impliedVolatility": 0.42, "openInterest": 1500, "volume": 300}],
            [],
        )
    }
    hub_weak = OptionsHubEngine(cache_dir=str(tmp_path), clock=clock, yf_ticker_factory=lambda s: _MockYahooTicker(100.0, t1_weak_chain))
    plans_weak = OptionsPlanEngine(hub_engine=hub_weak, cache_dir=str(tmp_path), clock=clock, earnings_fetcher=lambda s: None)
    st_w, doc_w = plans_weak.build_single_plan("MU")
    assert st_w == 200
    assert doc_w["status"] == "watch"
    assert "T1" in doc_w["watch_reason"]

    # 宏观红灯下 CALL 必须打标 ⚠️ 大盘偏弱 · 轻仓试探
    _write_bull_ctx(tmp_path, "AAPL", spot=100.0, r1=108.0, r2=116.0, s1=96.0, sl=94.0, macro_light="red", macro_banner="市场调整中 · 防守为主")
    hub_red = OptionsHubEngine(cache_dir=str(tmp_path), clock=clock, yf_ticker_factory=lambda s: _MockYahooTicker(100.0, good_chain))
    plans_red = OptionsPlanEngine(hub_engine=hub_red, cache_dir=str(tmp_path), clock=clock, earnings_fetcher=lambda s: None)
    st_r, doc_r = plans_red.build_single_plan("AAPL")
    assert st_r == 200
    assert doc_r["status"] == "plan"
    assert "大盘偏弱" in doc_r["primary_plan"]["macro_warning"]


def test_binance_dynamic_unit_and_us_closed_feed_sorting(tmp_path):
    # 周六休市时间：2026-12-12 12:00 ET
    sat_ts = _make_ts_ny(2026, 12, 12, 12, 0)
    clock = _FixedClock(sat_ts)
    sess, is_closed, badge = get_us_market_session(sat_ts)
    assert sess == "CLOSED" and is_closed is True and "休市" in badge

    _write_bull_ctx(tmp_path, "NVDA", spot=130.0, r1=145.0, r2=160.0, s1=125.0, sl=123.0)
    exp_ms_long = int((sat_ts + 16 * 86400) * 1000)
    exp_ms_short = int((sat_ts + 2 * 86400) * 1000)

    ex_info = {
        "optionSymbols": [
            {"symbol": "BTC-261228-47000-C", "underlying": "BTCUSDT", "side": "CALL", "strikePrice": "47000", "unit": 1, "expiryDate": exp_ms_long, "status": "TRADING"},
            {"symbol": "ETH-261228-1500-C", "underlying": "ETHUSDT", "side": "CALL", "strikePrice": "1500", "unit": 1, "expiryDate": exp_ms_long, "status": "TRADING"},
            {"symbol": "SOL-261228-60-C", "underlying": "SOLUSDT", "side": "CALL", "strikePrice": "60", "unit": 1, "expiryDate": exp_ms_long, "status": "TRADING"},
            # XAU 仅 2 DTE (<7 DTE) -> 必须入观望区
            {"symbol": "XAU-261214-3650-C", "underlying": "XAUUSDT", "side": "CALL", "strikePrice": "3650", "unit": 1, "expiryDate": exp_ms_short, "status": "TRADING"},
            {"symbol": "XAG-261214-42-C", "underlying": "XAGUSDT", "side": "CALL", "strikePrice": "42", "unit": 1, "expiryDate": exp_ms_short, "status": "TRADING"},
        ]
    }
    marks = [
        {"symbol": "BTC-261228-47000-C", "markPrice": "1800", "markIV": "0.55", "delta": "0.52", "gamma": "0.00008", "theta": "-55", "vega": "35"},
        {"symbol": "ETH-261228-1500-C", "markPrice": "75", "markIV": "0.65", "delta": "0.50", "gamma": "0.002", "theta": "-2.5", "vega": "1.2"},
        {"symbol": "SOL-261228-60-C", "markPrice": "3.0", "markIV": "0.75", "delta": "0.48", "gamma": "0.04", "theta": "-0.1", "vega": "0.05"},
        {"symbol": "XAU-261214-3650-C", "markPrice": "40", "markIV": "0.30", "delta": "0.55", "gamma": "0.005", "theta": "-3", "vega": "0.5"},
        {"symbol": "XAG-261214-42-C", "markPrice": "1.0", "markIV": "0.40", "delta": "0.50", "gamma": "0.1", "theta": "-0.1", "vega": "0.02"},
    ]
    tickers = [
        {"symbol": "BTC-261228-47000-C", "bidPrice": "1780", "askPrice": "1820", "lastPrice": "1800", "volume": "20"},
        {"symbol": "ETH-261228-1500-C", "bidPrice": "74", "askPrice": "76", "lastPrice": "75", "volume": "50"},
        {"symbol": "SOL-261228-60-C", "bidPrice": "2.9", "askPrice": "3.1", "lastPrice": "3.0", "volume": "100"},
        {"symbol": "XAU-261214-3650-C", "bidPrice": "39", "askPrice": "41", "lastPrice": "40", "volume": "5"},
        {"symbol": "XAG-261214-42-C", "bidPrice": "0.95", "askPrice": "1.05", "lastPrice": "1.0", "volume": "5"},
    ]

    def fake_get(url: str):
        if "/exchangeInfo" in url:
            return ex_info
        if "/mark" in url:
            return marks
        if "/ticker" in url:
            return tickers
        if "/index?underlying=BTCUSDT" in url:
            return {"indexPrice": "47000"}
        if "/index?underlying=ETHUSDT" in url:
            return {"indexPrice": "1500"}
        if "/index?underlying=SOLUSDT" in url:
            return {"indexPrice": "59"}
        if "/index?underlying=XAUUSDT" in url:
            return {"indexPrice": "3650"}
        if "/index?underlying=XAGUSDT" in url:
            return {"indexPrice": "42"}
        if "/openInterest" in url:
            return [
                {"symbol": "BTC-261228-47000-C", "sumOpenInterest": "50"},
                {"symbol": "ETH-261228-1500-C", "sumOpenInterest": "200"},
                {"symbol": "SOL-261228-60-C", "sumOpenInterest": "1200"},
                {"symbol": "XAU-261214-3650-C", "sumOpenInterest": "10"},
                {"symbol": "XAG-261214-42-C", "sumOpenInterest": "10"},
            ]
        raise ValueError(url)

    def fake_klines(sym: str):
        base_px = {"BTCUSDT": 47000.0, "ETHUSDT": 1500.0, "SOLUSDT": 59.0}.get(sym, 0.0)
        if base_px <= 0:
            return []
        # 温和多头斜率 + 大空间
        return [{"high": base_px * (0.88 + 0.006 * i), "low": base_px * (0.84 + 0.005 * i), "close": base_px * (0.86 + 0.0055 * i)} for i in range(25)]

    us_chain = {
        "2027-01-01": (
            [{"contractSymbol": "NVDA_C130", "strike": 130.0, "bid": 5.0, "ask": 5.2, "lastPrice": 5.1, "impliedVolatility": 0.45, "openInterest": 5000, "volume": 800}],
            [],
        )
    }
    hub = OptionsHubEngine(
        cache_dir=str(tmp_path),
        clock=clock,
        http_get_json=fake_get,
        yf_ticker_factory=lambda s: _MockYahooTicker(130.0, us_chain) if s == "NVDA" else _MockYahooTicker(100.0, {}),
    )
    plans_eng = OptionsPlanEngine(
        hub_engine=hub,
        cache_dir=str(tmp_path),
        clock=clock,
        earnings_fetcher=lambda s: None,
        klines_fetcher=fake_klines,
        enable_background_scanner=False,
    )

    st, feed = plans_eng.get_feed()
    assert st == 200
    assert feed["us_market_closed"] is True
    assert len(feed["plans"]) >= 2

    # 休市排序验证：全部 is_realtime=True（币安 0 延迟）必须排在所有美股推演卡前面
    rt_flags = [bool(p["is_realtime"]) for p in feed["plans"]]
    if False in rt_flags and True in rt_flags:
        first_us_idx = rt_flags.index(False)
        assert all(rt_flags[:first_us_idx])
        assert not any(rt_flags[first_us_idx:])

    # 币安卡片文案必须用「现货」而非「正股」，且千分位与 min_qty 正确
    btc_cards = [p for p in feed["plans"] if p["symbol"] == "BTCUSDT"]
    assert btc_cards
    bc = btc_cards[0]
    assert bc["asset_noun"] == "现货"
    assert "现货" in bc["trigger_text"] and "正股" not in bc["trigger_text"]
    assert "," in bc["trigger_text"]
    assert any("现货" in r and "," in r and "正股" not in r for r in bc["reasons"])
    assert bc["min_qty"] == 0.01

    # 美股卡片必须明确标注休市静态推演
    us_cards = [p for p in feed["plans"] if not p["is_realtime"]]
    assert us_cards and "休市" in us_cards[0]["market_status_badge"]
    assert us_cards[0]["asset_noun"] == "正股"
    # XAUUSDT 因仅 2 DTE 必须进入 watch_list
    assert any(w["symbol"] == "XAUUSDT" and "< 7 DTE" in w["reason"] for w in feed["watch_list"])


def test_http_feed_and_plan_routes(tmp_path):
    clock = _FixedClock(_make_ts_ny(2026, 12, 14, 11, 0))
    _write_bull_ctx(tmp_path, "NVDA", spot=130.0, r1=145.0, r2=160.0, s1=125.0, sl=123.0)
    us_chain = {
        "2027-01-01": (
            [{"contractSymbol": "NVDA_C130", "strike": 130.0, "bid": 5.0, "ask": 5.2, "lastPrice": 5.1, "impliedVolatility": 0.45, "openInterest": 5000, "volume": 800}],
            [],
        )
    }
    hub = OptionsHubEngine(
        cache_dir=str(tmp_path),
        clock=clock,
        http_get_json=lambda u: {"optionSymbols": []} if "exchangeInfo" in u else [],
        yf_ticker_factory=lambda s: _MockYahooTicker(130.0, us_chain) if s == "NVDA" else _MockYahooTicker(100.0, {}),
    )
    plans_eng = OptionsPlanEngine(
        hub_engine=hub,
        cache_dir=str(tmp_path),
        clock=clock,
        earnings_fetcher=lambda s: None,
        klines_fetcher=lambda s: [],
        enable_background_scanner=False,
    )
    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        auth_required=False,
        options_hub_engine=hub,
        options_plan_engine=plans_eng,
    )
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        for ep in ("/api/options_hub/feed", "/api/options_hub/plan?symbol=NVDA"):
            req = urllib.request.Request(f"{base}{ep}", method="OPTIONS", headers={"Origin": "https://zenoview.app"})
            with urllib.request.urlopen(req, timeout=5) as r:
                assert r.status == 204
        with urllib.request.urlopen(f"{base}/api/options_hub/feed", timeout=10) as r:
            assert r.status == 200
            fd = json.loads(r.read().decode("utf-8"))
            assert fd["ok"] is True
        with urllib.request.urlopen(f"{base}/api/options_hub/plan?symbol=NVDA", timeout=10) as r:
            assert r.status == 200
            pd_doc = json.loads(r.read().decode("utf-8"))
            assert pd_doc["ok"] is True and pd_doc["status"] == "plan"
    finally:
        srv.shutdown()
        srv.server_close()


def test_hedge_call_trigger_above_spot_and_hard_stop_syncs_spot_stop(tmp_path):
    clock = _FixedClock(_make_ts_ny(2026, 12, 15, 11, 0))
    spot = 631.45
    (tmp_path / "zenoview_dashboard.json").write_text(
        json.dumps({
            "market_stance": {"light": "red", "banner_text": "市场调整中 · 防守为主"},
            "universe": [{"symbol": "QQQ", "price": spot, "stage": 4, "zeno_score": 75, "ema10": 635.0, "sma50": 642.0, "atr14": 10.5}],
        }),
        encoding="utf-8",
    )
    (tmp_path / "latest_radar_snapshot.json").write_text(
        json.dumps({"tickers": {"QQQ": {"is_bull_trend": False, "ema20": 637.0}}}),
        encoding="utf-8",
    )
    (tmp_path / "daily_sr_anchors.json").write_text(
        json.dumps({"anchors": {"QQQ": {"anchor_s1": 612.0, "anchor_s2": 598.0, "anchor_sl": 605.0, "anchor_r1": 637.0, "anchor_r2": 655.0}}}),
        encoding="utf-8",
    )

    c_mid = bs_price_and_greeks(spot, 643.0, 16.0 / 365.0, 0.27, "C", r=0.042)["price"]
    p_mid = bs_price_and_greeks(spot, 634.0, 16.0 / 365.0, 0.29, "P", r=0.042)["price"]
    chains = {
        "2026-12-31": (
            [{"contractSymbol": "QQQ_C643", "strike": 643.0, "bid": round(c_mid - 0.1, 2), "ask": round(c_mid + 0.1, 2), "lastPrice": round(c_mid, 2), "impliedVolatility": 0.27, "openInterest": 15000, "volume": 2000}],
            [{"contractSymbol": "QQQ_P634", "strike": 634.0, "bid": round(p_mid - 0.1, 2), "ask": round(p_mid + 0.1, 2), "lastPrice": round(p_mid, 2), "impliedVolatility": 0.29, "openInterest": 18000, "volume": 2500}],
        )
    }
    hub = OptionsHubEngine(
        cache_dir=str(tmp_path),
        clock=clock,
        yf_ticker_factory=lambda s: _MockYahooTicker(spot, chains),
    )
    plans = OptionsPlanEngine(
        hub_engine=hub,
        cache_dir=str(tmp_path),
        clock=clock,
        earnings_fetcher=lambda s: None,
        enable_background_scanner=False,
    )
    st, doc = plans.build_single_plan("QQQ")
    assert st == 200
    assert doc["status"] == "plan"
    p = doc["primary_plan"]
    assert p["direction"] == "PUT"

    h = doc.get("hedge_plan")
    if h is not None:
        assert h["direction"] == "CALL"
        assert "逆势" in h["trigger_text"]
        import re
        m = re.search(r"([0-9,]+\.[0-9]+)", h["trigger_text"])
        assert m is not None
        trigger_px = float(m.group(1).replace(",", ""))
        assert trigger_px > spot
        assert h["spot_stop"] > 612.0
        assert p["rr_blended"] >= h["rr_blended"] - 0.15
