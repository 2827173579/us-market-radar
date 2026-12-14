# -*- coding: utf-8 -*-
import json
import math
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from zenoview_options_hub import (
    OptionsHubEngine,
    bs_price_and_greeks,
    resolve_options_symbol,
)
from zenoview_readonly_server import create_zenoview_readonly_server


class _FakeClock:
    def __init__(self, initial: float = 1797276000.0) -> None:
        self._t = initial
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._t

    def advance(self, sec: float) -> float:
        with self._lock:
            self._t += sec
            return self._t


class _FakeYahooTicker:
    def __init__(self, spot: float, expirations, chains_by_exp, call_counter=None) -> None:
        self._spot = spot
        self._exps = list(expirations)
        self._chains = chains_by_exp
        self._counter = call_counter

    @property
    def options(self):
        return tuple(self._exps)

    @property
    def fast_info(self):
        return {"lastPrice": self._spot}

    def option_chain(self, expiry: str):
        if self._counter is not None:
            self._counter["chain"] = self._counter.get("chain", 0) + 1
            time.sleep(0.02)
        c_rows, p_rows = self._chains[expiry]
        return SimpleNamespace(calls=list(c_rows), puts=list(p_rows))


def test_bs_math_call_put_parity_and_greeks():
    s, k, t, iv, r = 500.0, 505.0, 30.0 / 365.0, 0.25, 0.042
    c = bs_price_and_greeks(s, k, t, iv, "C", r=r)
    p = bs_price_and_greeks(s, k, t, iv, "P", r=r)

    # Put-Call Parity: C - P = S - K * exp(-rT)
    rhs = s - k * math.exp(-r * t)
    assert abs((c["price"] - p["price"]) - rhs) < 1e-6
    assert 0.0 < c["delta"] < 1.0
    assert -1.0 < p["delta"] < 0.0
    assert abs((c["delta"] - p["delta"]) - 1.0) < 1e-6
    assert abs(c["gamma"] - p["gamma"]) < 1e-9 and c["gamma"] > 0.0
    assert c["theta"] < 0.0 and p["theta"] < 0.0
    assert abs(c["vega"] - p["vega"]) < 1e-9 and c["vega"] > 0.0

    # 极小 DTE 边界无 NaN/Inf
    tiny = bs_price_and_greeks(100.0, 100.0, 0.0, 0.4, "C", r=0.0)
    assert all(math.isfinite(v) for v in tiny.values())


def test_symbol_resolution_aliases_and_rejections():
    assert resolve_options_symbol("btc") == ("BTCUSDT", "binance", None)
    assert resolve_options_symbol("BTC-USD") == ("BTCUSDT", "binance", None)
    assert resolve_options_symbol("xau") == ("XAUUSDT", "binance", None)
    assert resolve_options_symbol("silver") == ("XAGUSDT", "binance", None)
    assert resolve_options_symbol("spx") == ("^SPX", "yahoo", None)
    assert resolve_options_symbol("NVDA") == ("NVDA", "yahoo", None)
    assert resolve_options_symbol("600519.SS")[2] == "unsupported_market"
    assert resolve_options_symbol("../etc")[2] == "invalid_symbol"


def test_binance_dynamic_unit_gex_and_max_pain(tmp_path):
    clock = _FakeClock(1797276000.0)
    exp_ms = int((clock() + 5 * 86400) * 1000)

    ex_info = {
        "optionSymbols": [
            {
                "symbol": "DOGE-261220-0.04-P",
                "underlying": "DOGEUSDT",
                "side": "PUT",
                "strikePrice": "0.04",
                "unit": 1000,
                "expiryDate": exp_ms,
                "status": "TRADING",
            },
            {
                "symbol": "DOGE-261220-0.05-C",
                "underlying": "DOGEUSDT",
                "side": "CALL",
                "strikePrice": "0.05",
                "unit": 1000,
                "expiryDate": exp_ms,
                "status": "TRADING",
            },
            {
                "symbol": "BTC-261220-50000-C",
                "underlying": "BTCUSDT",
                "side": "CALL",
                "strikePrice": "50000",
                "unit": 1,
                "expiryDate": exp_ms,
                "status": "TRADING",
            },
        ]
    }
    marks = [
        {"symbol": "DOGE-261220-0.04-P", "markPrice": "1.2", "markIV": "0.85", "delta": "-0.15", "gamma": "12.0", "theta": "-0.0001", "vega": "0.00002"},
        {"symbol": "DOGE-261220-0.05-C", "markPrice": "2.4", "markIV": "0.80", "delta": "0.55", "gamma": "20.0", "theta": "-0.0002", "vega": "0.00003"},
        {"symbol": "BTC-261220-50000-C", "markPrice": "1500", "markIV": "0.60", "delta": "0.45", "gamma": "0.00002", "theta": "-15.0", "vega": "20.0"},
    ]
    tickers = [
        {"symbol": "DOGE-261220-0.04-P", "bidPrice": "1.1", "askPrice": "1.3", "lastPrice": "1.2", "volume": "500"},
        {"symbol": "DOGE-261220-0.05-C", "bidPrice": "2.3", "askPrice": "2.5", "lastPrice": "2.4", "volume": "1000"},
        {"symbol": "BTC-261220-50000-C", "bidPrice": "1480", "askPrice": "1520", "lastPrice": "1500", "volume": "12"},
    ]

    def fake_get(url: str):
        if "/exchangeInfo" in url:
            return ex_info
        if "/mark" in url:
            return marks
        if "/ticker" in url:
            return tickers
        if "/index?underlying=DOGEUSDT" in url:
            return {"indexPrice": "0.05"}
        if "/index?underlying=BTCUSDT" in url:
            return {"indexPrice": "50000"}
        if "/openInterest?underlyingAsset=DOGE" in url:
            # sumOpenInterest 已是 DOGE 币数: 20,000 DOGE = 20 张 (unit=1000)
            return [
                {"symbol": "DOGE-261220-0.04-P", "sumOpenInterest": "10000"},
                {"symbol": "DOGE-261220-0.05-C", "sumOpenInterest": "20000"},
            ]
        if "/openInterest?underlyingAsset=BTC" in url:
            return [{"symbol": "BTC-261220-50000-C", "sumOpenInterest": "100"}]
        raise ValueError(f"Unexpected URL: {url}")

    engine = OptionsHubEngine(cache_dir=str(tmp_path), clock=clock, http_get_json=fake_get)
    status, doc = engine.get_options_hub("DOGEUSDT")
    assert status == 200
    assert doc["contract_multiplier"] == 1000
    assert doc["price_quote_basis"] == "per_contract"
    assert doc["meta"]["is_realtime"] is True

    by_csym = {c["contract_symbol"]: c for c in doc["contracts"]}
    c_call = by_csym["DOGE-261220-0.05-C"]
    assert c_call["oi"] == 20.0  # 20000 / 1000
    assert c_call["oi_underlying"] == 20000.0
    # Call GEX = +(20 * 1000 * 20.0) * 0.05^2 * 0.01 = +10.0 USD (绝不会误乘1000变成10000)
    assert abs(c_call["gex"] - 10.0) < 1e-4

    c_put = by_csym["DOGE-261220-0.04-P"]
    assert c_put["oi"] == 10.0
    # Put GEX = -(10 * 1000 * 12.0) * 0.05^2 * 0.01 = -3.0 USD
    assert abs(c_put["gex"] - (-3.0)) < 1e-4
    assert abs(doc["summary"]["net_gex_total"] - 7.0) < 1e-4

    # Max Pain: P=0.04 => loss=0; P=0.05 => loss=0.01*10000=100 -> best is 0.04? Wait: at P=0.05 call loss=0 put loss=0! Both 0 at 0.04..0.05 -> P=0.04 loss=0, P=0.05 loss=0 => min is 0.04
    assert doc["summary"]["max_pain"] in (0.04, 0.05)


def test_yahoo_bs_recalc_gamma_flip_and_dirty_zero_fallback(tmp_path):
    clock = _FakeClock(1797276000.0)
    live_file = tmp_path / "live_quotes.json"
    live_file.write_text(json.dumps({"q": {"SPY": {"p": 500.0}}}), encoding="utf-8")

    exp = "2026-12-24"
    good_calls = [
        {"contractSymbol": "SPY_C510", "strike": 510.0, "bid": 2.0, "ask": 2.2, "lastPrice": 2.1, "impliedVolatility": 0.22, "openInterest": 5000, "volume": 800},
        {"contractSymbol": "SPY_C500", "strike": 500.0, "bid": 5.8, "ask": 6.0, "lastPrice": 5.9, "impliedVolatility": 0.20, "openInterest": 2000, "volume": 500},
    ]
    good_puts = [
        {"contractSymbol": "SPY_P490", "strike": 490.0, "bid": 2.4, "ask": 2.6, "lastPrice": 2.5, "impliedVolatility": 0.25, "openInterest": 7000, "volume": 900},
        {"contractSymbol": "SPY_P500", "strike": 500.0, "bid": 5.5, "ask": 5.7, "lastPrice": 5.6, "impliedVolatility": 0.21, "openInterest": 1500, "volume": 400},
    ]

    state = {"dirty": False}

    def factory(sym: str):
        if not state["dirty"]:
            return _FakeYahooTicker(495.0, [exp], {exp: (good_calls, good_puts)})
        dirty_calls = [dict(r, bid=0.0, ask=0.0, lastPrice=0.0, openInterest=0, impliedVolatility=0.0001) for r in good_calls]
        dirty_puts = [dict(r, bid=0.0, ask=0.0, lastPrice=0.0, openInterest=0, impliedVolatility=0.0001) for r in good_puts]
        return _FakeYahooTicker(495.0, [exp], {exp: (dirty_calls, dirty_puts)})

    engine = OptionsHubEngine(cache_dir=str(tmp_path), clock=clock, yf_ticker_factory=factory)

    # 1. 首次有效链：使用 live_quotes 中的实时 spot=500.0 而非 yf 延迟 spot=495.0
    st1, doc1 = engine.get_options_hub("SPY")
    assert st1 == 200
    assert doc1["spot"] == 500.0
    assert doc1["spot_source"] == "live_quotes"
    assert doc1["contract_multiplier"] == 100
    assert doc1["price_quote_basis"] == "per_unit"
    assert doc1["meta"]["is_realtime"] is False
    assert doc1["meta"]["snapshot_fallback"] is False
    assert doc1["summary"]["call_wall"] == 510.0
    assert doc1["summary"]["put_wall"] == 490.0
    # 510 Call OI (+5000) vs 490 Put OI (-7000) => Gamma Flip 必然落在 490~510 之间
    assert doc1["summary"]["gamma_flip"] is not None
    assert 490.0 <= doc1["summary"]["gamma_flip"] <= 510.0

    # 2. 缓存过期后，Yahoo 返回盘前全 0 脏数据，但正股 live_quotes 更新到 505.0 -> 启用快照兜底并按 505.0 重算
    clock.advance(95.0)
    state["dirty"] = True
    live_file.write_text(json.dumps({"q": {"SPY": {"p": 505.0}}}), encoding="utf-8")

    st2, raw_bytes2 = engine.get_options_hub_bytes("SPY")
    assert st2 == 200
    assert b"NaN" not in raw_bytes2 and b"Infinity" not in raw_bytes2
    doc2 = json.loads(raw_bytes2.decode("utf-8"))
    assert doc2["meta"]["snapshot_fallback"] is True
    assert doc2["meta"]["snapshot_at_utc"] is not None
    assert doc2["spot"] == 505.0
    assert doc2["summary"]["call_wall"] == 510.0
    assert doc2["summary"]["put_wall"] == 490.0


def test_single_flight_and_ttl_expiry(tmp_path):
    clock = _FakeClock(1797276000.0)
    counts = {"chain": 0, "mark": 0, "oi": 0}
    exp = "2026-12-24"
    exp_ms = int((clock() + 5 * 86400) * 1000)

    def yahoo_factory(sym: str):
        return _FakeYahooTicker(
            180.0,
            [exp],
            {exp: ([{"contractSymbol": "NVDA_C", "strike": 180.0, "bid": 4.0, "ask": 4.2, "lastPrice": 4.1, "impliedVolatility": 0.45, "openInterest": 3000, "volume": 100}], [{"contractSymbol": "NVDA_P", "strike": 180.0, "bid": 3.8, "ask": 4.0, "lastPrice": 3.9, "impliedVolatility": 0.45, "openInterest": 2000, "volume": 80}])},
            call_counter=counts,
        )

    def fake_get(url: str):
        if "/exchangeInfo" in url:
            return {"optionSymbols": [{"symbol": "BTC-261220-50000-C", "underlying": "BTCUSDT", "side": "CALL", "strikePrice": "50000", "unit": 1, "expiryDate": exp_ms, "status": "TRADING"}]}
        if "/mark" in url:
            counts["mark"] += 1
            return [{"symbol": "BTC-261220-50000-C", "markPrice": "1200", "markIV": "0.55", "delta": "0.5", "gamma": "0.00003", "theta": "-10", "vega": "15"}]
        if "/ticker" in url:
            return [{"symbol": "BTC-261220-50000-C", "bidPrice": "1180", "askPrice": "1220", "lastPrice": "1200", "volume": "5"}]
        if "/index" in url:
            return {"indexPrice": "50000"}
        if "/openInterest" in url:
            counts["oi"] += 1
            return [{"symbol": "BTC-261220-50000-C", "sumOpenInterest": "50"}]
        raise ValueError(url)

    engine = OptionsHubEngine(cache_dir=str(tmp_path), clock=clock, http_get_json=fake_get, yf_ticker_factory=yahoo_factory)

    # 8 线程并发请求同一只 NVDA，Single-Flight 仅放行 1 次上游抓取
    results = []
    threads = [threading.Thread(target=lambda: results.append(engine.get_options_hub("NVDA")[0])) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200] * 8
    assert counts["chain"] == 1

    # 90s 内命中缓存，过 91s 后刷新
    clock.advance(60.0)
    assert engine.get_options_hub("NVDA")[0] == 200
    assert counts["chain"] == 1
    clock.advance(31.0)
    assert engine.get_options_hub("NVDA")[0] == 200
    assert counts["chain"] == 2

    # Binance mark TTL=10s vs OI TTL=60s
    assert engine.get_options_hub("BTCUSDT")[0] == 200
    assert (counts["mark"], counts["oi"]) == (1, 1)
    clock.advance(12.0)
    assert engine.get_options_hub("BTCUSDT")[0] == 200
    assert (counts["mark"], counts["oi"]) == (2, 1)
    clock.advance(50.0)
    assert engine.get_options_hub("BTCUSDT")[0] == 200
    assert (counts["mark"], counts["oi"]) == (3, 2)


def test_http_server_options_hub_integration(tmp_path):
    clock = _FakeClock(1797276000.0)
    exp = "2026-12-24"
    exp_ms = int((clock() + 5 * 86400) * 1000)

    def yahoo_factory(sym: str):
        return _FakeYahooTicker(
            500.0,
            [exp],
            {exp: ([{"contractSymbol": f"{sym}_C", "strike": 500.0, "bid": 4.0, "ask": 4.2, "lastPrice": 4.1, "impliedVolatility": 0.25, "openInterest": 4000, "volume": 100}], [{"contractSymbol": f"{sym}_P", "strike": 500.0, "bid": 3.8, "ask": 4.0, "lastPrice": 3.9, "impliedVolatility": 0.25, "openInterest": 3000, "volume": 90}])},
        )

    def fake_get(url: str):
        if "/exchangeInfo" in url:
            return {"optionSymbols": [{"symbol": "XAU-261220-3600-C", "underlying": "XAUUSDT", "side": "CALL", "strikePrice": "3600", "unit": 1, "expiryDate": exp_ms, "status": "TRADING"}]}
        if "/mark" in url:
            return [{"symbol": "XAU-261220-3600-C", "markPrice": "80", "markIV": "0.30", "delta": "0.55", "gamma": "0.004", "theta": "-1.2", "vega": "0.4"}]
        if "/ticker" in url:
            return [{"symbol": "XAU-261220-3600-C", "bidPrice": "78", "askPrice": "82", "lastPrice": "80", "volume": "3"}]
        if "/index" in url:
            return {"indexPrice": "3650"}
        if "/openInterest" in url:
            return [{"symbol": "XAU-261220-3600-C", "sumOpenInterest": "25"}]
        raise ValueError(url)

    hub = OptionsHubEngine(cache_dir=str(tmp_path), clock=clock, http_get_json=fake_get, yf_ticker_factory=yahoo_factory)
    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        auth_required=False,
        options_hub_engine=hub,
    )
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # CORS OPTIONS 204
        req_opt = urllib.request.Request(f"{base}/api/options_hub?symbol=SPY", method="OPTIONS", headers={"Origin": "https://zenoview.app"})
        with urllib.request.urlopen(req_opt, timeout=5) as resp:
            assert resp.status == 204
            assert resp.headers.get("Access-Control-Allow-Origin") == "https://zenoview.app"

        # Universe 200
        with urllib.request.urlopen(f"{base}/api/options_hub/universe", timeout=5) as resp:
            assert resp.status == 200
            u = json.loads(resp.read().decode("utf-8"))
            assert any(x["symbol"] == "XAUUSDT" for x in u["commodity"])

        # SPY & XAUUSDT 200
        for sym, rt in (("SPY", False), ("XAUUSDT", True)):
            with urllib.request.urlopen(f"{base}/api/options_hub?symbol={sym}", timeout=5) as resp:
                assert resp.status == 200
                d = json.loads(resp.read().decode("utf-8"))
                assert d["ok"] is True
                assert d["meta"]["is_realtime"] is rt

        # A 股代码 400
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base}/api/options_hub?symbol=600519.SS", timeout=5)
        assert exc_info.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()
