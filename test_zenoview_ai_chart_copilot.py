# -*- coding: utf-8 -*-
import json
import os
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, List

import pytest

from zenoview_ai_chart_copilot import (
    AiChartCopilotEngine,
    detect_chart_structures,
    sanitize_copilot_output,
    validate_byok_base_url,
)
from zenoview_readonly_server import create_zenoview_readonly_server


def _sample_bars(n: int = 35) -> List[Dict[str, Any]]:
    bars: List[Dict[str, Any]] = []
    px = 100.0
    for i in range(n):
        if i == 25:
            # 构造一个明显未被回补的看涨 FVG 跳空缺口：bar[23].high < bar[25].low，后续低点保持在缺口上方
            o = px + 4.5
            h = px + 7.0
            l = px + 4.0
            c = px + 6.5
        else:
            o = px
            h = px + 1.4
            l = px - 0.8
            c = px + 0.6
        bars.append(
            {
                "time": f"2026-11-{(i % 28) + 1:02d}",
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": 1000000 + i * 10000,
                "ema10": round(c - 1.5, 2),
                "ema20": round(c - 3.0, 2),
                "ema50": round(c - 6.0, 2),
                "signal": "BUY" if i == 25 else None,
            }
        )
        px = c
    return bars


def test_detect_chart_structures_finds_unfilled_bullish_fvg():
    bars = _sample_bars(35)
    out = detect_chart_structures(bars, sr_ladder={"r1": 140.0, "s1": 115.0})
    fvgs = out["fvgs"]
    assert len(fvgs) >= 1
    assert any(z["kind"] == "bullish_fvg" and z["top"] > z["bottom"] for z in fvgs)
    assert len(out["liquidity_lines"]) >= 1


def test_sanitize_copilot_output_clamps_inverted_and_enforces_macro_lock():
    bad_raw = {
        "bias": "bullish",
        "headline": "直接抄底测试",
        "analysis": "测试结构复盘",
        "key_points": ["要点1"],
        "risk_warning": "正常",
        "trade_plan": {"side": "long", "entry": 120.0, "stop": 130.0, "target": 90.0, "label": "坏单"},
        "zones": [{"kind": "bullish_fvg", "label": "超界", "top": 9999.0, "bottom": 1.0}],
        "liquidity_lines": [{"kind": "buyside_liquidity", "label": "越界", "price": 9999.0}],
        "projected_path": [{"bar_offset": 99, "price": 9999.0}],
    }
    sr = {"r2": 145.0, "r1": 132.0, "s1": 112.0, "sl": 108.0, "s2": 102.0}
    det = detect_chart_structures(_sample_bars(35), sr_ladder=sr)
    clean = sanitize_copilot_output(
        bad_raw,
        symbol="NVDA",
        last_close=120.0,
        sr_ladder=sr,
        detected_structures=det,
        macro_risk_locked=True,
    )
    assert clean["bias"] == "neutral"
    assert "普跌" in clean["risk_warning"]
    tp = clean["overlays"]["trade_plan"]
    assert tp["target"] > tp["entry"] > tp["stop"]
    assert tp["rr"] > 0
    assert len(clean["overlays"]["zones"]) >= 1
    assert len(clean["overlays"]["projected_path"]) >= 2


def test_copilot_quota_cache_and_refund_on_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-secret-do-not-leak")
    calls = {"n": 0, "fail": False}

    def fake_post(url, headers, payload, timeout):
        calls["n"] += 1
        if calls["fail"]:
            return 500, "internal error"
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bullish",
                                        "headline": "站稳均线，关注 R1 突破",
                                        "analysis": "多头结构清晰",
                                        "key_points": ["站稳10EMA"],
                                        "risk_warning": "跌破SL离场",
                                        "trade_plan": {
                                            "side": "long",
                                            "entry": 122.0,
                                            "stop": 114.0,
                                            "target": 138.0,
                                            "label": "回踩低吸",
                                        },
                                        "zones": [],
                                        "liquidity_lines": [],
                                        "projected_path": [],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        )

    copilot = AiChartCopilotEngine(
        cache_dir=str(tmp_path),
        daily_limit=2,
        cache_ttl_sec=600,
        http_post_fn=fake_post,
    )
    chart_payload = {
        "symbol": "NVDA",
        "tf": "1d",
        "bars": _sample_bars(35),
        "sr_ladder": {"r2": 145.0, "r1": 132.0, "s1": 114.0, "sl": 110.0, "s2": 104.0},
        "meta": {"stage": 2, "zeno_score": 82, "market": "US"},
    }

    # 1. 上游失败时退还额度
    calls["fail"] = True
    st, err_doc = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="trade_plan",
        user_prompt="",
        user_id="user_a",
        chart_payload=chart_payload,
    )
    assert st == 502
    assert err_doc["remaining_quota"] == 2

    # 2. 首次成功扣 1 次
    calls["fail"] = False
    st1, ok1 = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="trade_plan",
        user_prompt="",
        user_id="user_a",
        chart_payload=chart_payload,
    )
    assert st1 == 200
    assert ok1["cached"] is False
    assert ok1["remaining_quota"] == 1
    assert "ds-test-secret" not in json.dumps(ok1)

    # 3. 同参数命中缓存不扣次
    st2, ok2 = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="trade_plan",
        user_prompt="",
        user_id="user_a",
        chart_payload=chart_payload,
    )
    assert st2 == 200
    assert ok2["cached"] is True
    assert ok2["remaining_quota"] == 1
    assert calls["n"] == 2  # 1 failed + 1 ok

    # 4. 第二次不同问题扣完第 2 次
    st3, ok3 = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="custom",
        user_prompt="现在能追吗？",
        user_id="user_a",
        chart_payload=chart_payload,
    )
    assert st3 == 200
    assert ok3["remaining_quota"] == 0

    # 5. 第 3 次被 429 拦截
    st4, lim_doc = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="custom",
        user_prompt="再问一次",
        user_id="user_a",
        chart_payload=chart_payload,
    )
    assert st4 == 429
    assert lim_doc["error"] == "daily_quota_exceeded"


class _DummyOnDemandEngine:
    def __init__(self, payload: Dict[str, Any]):
        self._bytes = json.dumps(payload).encode("utf-8")

    def get_chart_bytes(self, sym: str, tf: str):
        return 200, self._bytes

    def get_options_wall_bytes(self, sym: str):
        return 200, b'{"symbol":"NVDA","has_options":false}'


class _DummyVerifier:
    def verify(self, token: str):
        if token == "valid-token":
            return True, {"sub": "uid-123", "aud": "authenticated"}
        if token == "vip-token":
            return True, {"sub": "uid-vip-001", "email": "A18669358277@gmail.com", "aud": "authenticated"}
        return False, None


def test_http_server_post_ai_chart_plan_auth_and_routing(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    payload = {
        "symbol": "NVDA",
        "tf": "1d",
        "bars": _sample_bars(35),
        "sr_ladder": {"r2": 145.0, "r1": 132.0, "s1": 114.0, "sl": 110.0, "s2": 104.0},
        "meta": {"stage": 2, "zeno_score": 80, "market": "US"},
    }
    copilot = AiChartCopilotEngine(
        cache_dir=str(tmp_path),
        http_post_fn=lambda url, hdrs, body, to: (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bullish",
                                        "headline": "结构健康",
                                        "analysis": "顺势持有",
                                        "key_points": ["站稳均线"],
                                        "risk_warning": "守住SL",
                                        "trade_plan": {
                                            "side": "long",
                                            "entry": 122.0,
                                            "stop": 112.0,
                                            "target": 136.0,
                                            "label": "多单计划",
                                        },
                                        "zones": [],
                                        "liquidity_lines": [],
                                        "projected_path": [],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        ),
    )
    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        ondemand_engine=_DummyOnDemandEngine(payload),
        jwt_verifier=_DummyVerifier(),
        ai_copilot_engine=copilot,
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    try:
        # 非 ai_chart_plan POST 必须返回 405
        req405 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/chart",
            data=b"{}",
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req405, timeout=5)
        assert exc_info.value.code == 405

        # 带 CF-Connecting-IP 模拟外网游客无 Token -> 401
        req401 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/ai_chart_plan",
            data=json.dumps({"symbol": "NVDA", "tf": "1d"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "CF-Connecting-IP": "1.2.3.4"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc401:
            urllib.request.urlopen(req401, timeout=5)
        assert exc401.value.code == 401

        # 带合法 Bearer Token 外网请求 -> 200 + 完整结构画图 JSON
        req200 = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/ai_chart_plan",
            data=json.dumps({"symbol": "NVDA", "tf": "1d", "mode": "trade_plan"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "CF-Connecting-IP": "1.2.3.4",
                "Authorization": "Bearer valid-token",
            },
            method="POST",
        )
        with urllib.request.urlopen(req200, timeout=5) as resp:
            assert resp.status == 200
            doc = json.loads(resp.read().decode("utf-8"))
            assert doc["symbol"] == "NVDA"
            assert doc["overlays"]["trade_plan"]["rr"] > 0
            assert len(doc["overlays"]["zones"]) >= 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_intraday_5m_structure_and_tight_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-5m-key")
    base_ts = 1796900400
    bars_5m: List[Dict[str, Any]] = []
    px = 33.50
    for i in range(40):
        if i == 28:
            # 5m 看涨 FVG：间距约 0.25 (~0.7%)，大于 5m 阈值 0.10%
            o = px + 0.18
            h = px + 0.36
            l = px + 0.15
            c = px + 0.32
        else:
            o = px
            h = px + 0.08
            l = px - 0.06
            c = px + 0.02
        bars_5m.append(
            {
                "time": base_ts + i * 300,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": 250000 + i * 1000,
                "vwap": round(c - 0.05, 2),
            }
        )
        px = c

    det = detect_chart_structures(
        bars_5m,
        sr_ladder={"r2": 47.15, "r1": 36.66, "s1": 30.45, "sl": 28.62, "s2": 19.88},
        tf="5m",
    )
    assert any(z["kind"] == "bullish_fvg" and z["start_time"].isdigit() for z in det["fvgs"])

    # 故意喂超远日线止盈止损，验证 5m 清洗会收敛回分时紧致区间
    bad_daily_scale = {
        "bias": "bullish",
        "headline": "误用了日线远距离目标",
        "analysis": "测试 5m 收敛",
        "key_points": ["VWAP 支撑"],
        "risk_warning": "短线止损",
        "trade_plan": {"side": "long", "entry": 34.4, "stop": 19.0, "target": 60.0, "label": "越界日线"},
        "zones": [{"kind": "resistance", "label": "远日线R2", "top": 52.0, "bottom": 49.0}],
        "liquidity_lines": [{"kind": "buyside_liquidity", "label": "远日线", "price": 55.0}],
        "projected_path": [],
    }
    clean = sanitize_copilot_output(
        bad_daily_scale,
        symbol="SOXL",
        last_close=bars_5m[-1]["close"],
        sr_ladder={"r2": 47.15, "r1": 36.66, "s1": 30.45, "sl": 28.62, "s2": 19.88},
        detected_structures=det,
        bars=bars_5m,
        tf="5m",
    )
    tp = clean["overlays"]["trade_plan"]
    assert tp["target"] < bars_5m[-1]["close"] * 1.20
    assert tp["stop"] > bars_5m[-1]["close"] * 0.85
    assert tp["target"] > tp["entry"] > tp["stop"]
    assert all(z["top"] < bars_5m[-1]["close"] * 1.30 for z in clean["overlays"]["zones"])

    captured_ctx: Dict[str, Any] = {}

    def fake_post(url, headers, payload, timeout):
        captured_ctx["user"] = payload["messages"][1]["content"]
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bullish",
                                        "headline": "5分钟回踩VWAP企稳",
                                        "analysis": "分时放量站稳均价线，看向上沿流动性",
                                        "key_points": ["守住VWAP", "5m FVG支撑有效"],
                                        "risk_warning": "跌破分时前低止损",
                                        "trade_plan": {
                                            "side": "long",
                                            "entry": round(bars_5m[-1]["close"], 2),
                                            "stop": round(bars_5m[-1]["close"] - 0.35, 2),
                                            "target": round(bars_5m[-1]["close"] + 0.75, 2),
                                            "label": "5m顺势低吸",
                                        },
                                        "zones": [],
                                        "liquidity_lines": [],
                                        "projected_path": [],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        )

    copilot = AiChartCopilotEngine(cache_dir=str(tmp_path), http_post_fn=fake_post)
    st, doc = copilot.analyze(
        symbol="SOXL",
        tf="5m",
        mode="trade_plan",
        user_prompt="",
        user_id="uid-5m",
        chart_payload={
            "symbol": "SOXL",
            "tf": "5m",
            "bars": bars_5m,
            "intraday_levels": {"vwap": 33.9, "pdh": 37.35, "pdl": 30.45},
            "sr_ladder": {"r2": 47.15, "r1": 36.66, "s1": 30.45, "sl": 28.62, "s2": 19.88},
            "meta": {"stage": 1, "zeno_score": 50, "market": "US"},
        },
    )
    assert st == 200
    assert doc["tf"] == "5m"
    assert '"is_intraday":true' in captured_ctx["user"]
    assert '"vwap":33.9' in captured_ctx["user"]
    assert '"pdh":37.35' in captured_ctx["user"]
    assert '"pdl":30.45' in captured_ctx["user"]


def test_unlimited_email_whitelist_bypasses_daily_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-vip")

    def fake_post(url, headers, payload, timeout):
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bullish",
                                        "headline": "白名单无限测试",
                                        "analysis": "顺势持有",
                                        "key_points": ["要点1"],
                                        "risk_warning": "守止损",
                                        "trade_plan": {
                                            "side": "long",
                                            "entry": 122.0,
                                            "stop": 114.0,
                                            "target": 138.0,
                                            "label": "多单",
                                        },
                                        "zones": [],
                                        "liquidity_lines": [],
                                        "projected_path": [],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        )

    copilot = AiChartCopilotEngine(
        cache_dir=str(tmp_path),
        daily_limit=1,
        http_post_fn=fake_post,
    )
    chart_payload = {
        "symbol": "AVGO",
        "tf": "5m",
        "bars": _sample_bars(35),
        "sr_ladder": {"r2": 145.0, "r1": 132.0, "s1": 114.0, "sl": 110.0, "s2": 104.0},
        "meta": {"stage": 2, "zeno_score": 80, "market": "US"},
    }

    for idx in range(3):
        st, doc = copilot.analyze(
            symbol="AVGO",
            tf="5m",
            mode="custom",
            user_prompt=f"测试问题 {idx}",
            user_id="uid-sub-random-uuid",
            user_email="A18669358277@gmail.com",
            chart_payload=chart_payload,
        )
        assert st == 200
        assert doc["remaining_quota"] == 999
        assert doc["daily_limit"] == 999
        assert doc["unlimited"] is True

    for vip_email in ("letitbee5145@gmail.com", "LiChaonNan@gmail.com", "XXXVIC333@gmail.com"):
        assert copilot._is_unlimited("uid-any", vip_email) is True
    assert copilot._is_unlimited("uid-any", "normal-user@gmail.com") is False

    # HTTP 路由也验证带 email claim 的 JWT 直接识别白名单
    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        ondemand_engine=_DummyOnDemandEngine(chart_payload),
        jwt_verifier=_DummyVerifier(),
        ai_copilot_engine=copilot,
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/ai_chart_plan",
            data=json.dumps({"symbol": "AVGO", "tf": "5m", "mode": "custom", "prompt": "HTTP 白名单校验"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "CF-Connecting-IP": "1.2.3.4",
                "Authorization": "Bearer vip-token",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            http_doc = json.loads(resp.read().decode("utf-8"))
            assert http_doc["unlimited"] is True
            assert http_doc["remaining_quota"] == 999
            assert http_doc["daily_limit"] == 999
    finally:
        srv.shutdown()
        srv.server_close()


def test_byok_supports_anthropic_gemini_openrouter_and_bypasses_quota(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    observed_calls: List[Dict[str, Any]] = []

    sample_json_str = json.dumps(
        {
            "bias": "bullish",
            "headline": "BYOK 多模型结构解析",
            "analysis": "结构完整，回踩关注支撑",
            "key_points": ["要点A"],
            "risk_warning": "严格止损",
            "trade_plan": {
                "side": "long",
                "entry": 122.0,
                "stop": 114.0,
                "target": 138.0,
                "label": "BYOK计划",
            },
            "zones": [],
            "liquidity_lines": [],
            "projected_path": [],
        }
    )

    def fake_post(url, headers, payload, timeout):
        observed_calls.append({"url": url, "headers": headers, "payload": payload})
        if "anthropic.com" in url:
            return 200, json.dumps({"content": [{"type": "text", "text": sample_json_str}]})
        if "generativelanguage.googleapis.com" in url:
            return 200, json.dumps({"candidates": [{"content": {"parts": [{"text": sample_json_str}]}}]})
        return 200, json.dumps({"choices": [{"message": {"content": sample_json_str}}]})

    copilot = AiChartCopilotEngine(cache_dir=str(tmp_path), daily_limit=1, http_post_fn=fake_post)
    chart_payload = {
        "symbol": "NVDA",
        "tf": "1d",
        "bars": _sample_bars(35),
        "sr_ladder": {"r2": 145.0, "r1": 132.0, "s1": 114.0, "sl": 110.0, "s2": 104.0},
        "meta": {"stage": 2, "zeno_score": 82, "market": "US"},
    }

    # 1) Anthropic Claude
    st_c, doc_c = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="trade_plan",
        user_prompt="",
        user_id="regular-user-1",
        chart_payload=chart_payload,
        byok={"provider": "anthropic", "api_key": "sk-ant-secret-999", "model": "claude-sonnet-4-20250514"},
    )
    assert st_c == 200
    assert doc_c["using_byok"] is True
    assert doc_c["unlimited"] is True
    assert doc_c["remaining_quota"] == 999
    assert "sk-ant-secret-999" not in json.dumps(doc_c)
    assert observed_calls[-1]["headers"]["x-api-key"] == "sk-ant-secret-999"

    # 2) Google Gemini
    st_g, doc_g = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="trade_plan",
        user_prompt="",
        user_id="regular-user-1",
        chart_payload=chart_payload,
        byok={"provider": "gemini", "api_key": "AIza-secret-888", "model": "gemini-2.5-flash"},
    )
    assert st_g == 200
    assert doc_g["using_byok"] is True
    assert "AIza-secret-888" not in json.dumps(doc_g)
    assert ":generateContent" in observed_calls[-1]["url"]
    assert observed_calls[-1]["headers"]["x-goog-api-key"] == "AIza-secret-888"

    # 3) OpenRouter
    st_o, doc_o = copilot.analyze(
        symbol="NVDA",
        tf="1d",
        mode="trade_plan",
        user_prompt="",
        user_id="regular-user-1",
        chart_payload=chart_payload,
        byok={"provider": "openrouter", "api_key": "sk-or-v1-secret-777", "model": "deepseek/deepseek-chat"},
    )
    assert st_o == 200
    assert doc_o["using_byok"] is True
    assert "sk-or-v1-secret-777" not in json.dumps(doc_o)
    assert observed_calls[-1]["headers"]["HTTP-Referer"] == "https://zenoview.app"

    # 4) 验证普通未绑 BYOK 请求额度仅 1 次，且 429 提示包含 Discord 群主 / 赞助 / 白名单文案
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-server-fallback")
    st_free1, _ = copilot.analyze(
        symbol="NVDA", tf="1d", mode="trade_plan", user_prompt="", user_id="regular-user-2", chart_payload=chart_payload
    )
    assert st_free1 == 200
    st_free2, doc_429 = copilot.analyze(
        symbol="NVDA", tf="1d", mode="custom", user_prompt="再试一次", user_id="regular-user-2", chart_payload=chart_payload
    )
    assert st_free2 == 429
    assert doc_429["error"] == "daily_quota_exceeded"
    assert "Discord" in doc_429["message"] and "群主" in doc_429["message"] and "白名单" in doc_429["message"]

    # 5) 游客即使传了 byok，外网 HTTP 路由仍必须 401 拦截
    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        ondemand_engine=_DummyOnDemandEngine(chart_payload),
        jwt_verifier=_DummyVerifier(),
        ai_copilot_engine=copilot,
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    try:
        req_guest = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/ai_chart_plan",
            data=json.dumps({
                "symbol": "NVDA",
                "tf": "1d",
                "byok": {"provider": "openai", "api_key": "sk-guest-key"},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "CF-Connecting-IP": "1.2.3.4"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc401:
            urllib.request.urlopen(req_guest, timeout=5)
        assert exc401.value.code == 401
    finally:
        srv.shutdown()
        srv.server_close()


def test_byok_ssrf_blocks_private_and_http_urls():
    import socket as _socket

    for bad_url in (
        "http://api.openai.com/v1",
        "https://127.0.0.1/v1",
        "https://localhost/v1",
        "https://169.254.169.254/latest/meta-data",
        "https://user:pass@api.openai.com/v1",
        "https://metadata.google.internal/v1",
    ):
        ok, _, _ = validate_byok_base_url(bad_url)
        assert ok is False, f"Expected SSRF rejection for {bad_url}"

    # DNS 解析返回私网 IP 也必须拦截
    ok_priv, _, _ = validate_byok_base_url(
        "https://evil-relay.example.com/v1",
        resolve_fn=lambda h, p, type=None: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))],
    )
    assert ok_priv is False

    # 合法公网 DNS 解析允许通过并自动补齐 /chat/completions
    ok_pub, norm_url, err = validate_byok_base_url(
        "https://relay.example.com/v1",
        resolve_fn=lambda h, p, type=None: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    assert ok_pub is True, err
    assert norm_url == "https://relay.example.com/v1/chat/completions"


def test_dynamic_ai_whitelist_and_admin_http_endpoints(tmp_path):
    """验证 AI 画图动态白名单持久化免重启生效、管理员 JWT 鉴权隔离以及桌面助手邮箱提取正则。"""
    from tools.zenoview_whitelist_manager import extract_emails_from_text

    extracted = extract_emails_from_text(
        "banyan: 白名单 yz9863664@Gmail.com😂\nAlbatio: cyan495jp@gmail.com, YZ9863664@gmail.com"
    )
    assert extracted == ["yz9863664@gmail.com", "cyan495jp@gmail.com"]

    eng = AiChartCopilotEngine(cache_dir=str(tmp_path), daily_limit=3)
    assert eng.get_remaining_quota("u-new", "newbie@example.com") == 3

    snap = eng.add_unlimited_emails(["Newbie@Example.com", "invalid-email"], note="赞助支持")
    assert snap["added"] == 1
    assert eng.get_remaining_quota("u-new", "newbie@example.com") == 999

    # Built-in email cannot be disabled/deleted
    ok_builtin, _ = eng.set_unlimited_email_active("a18669358277@gmail.com", False)
    assert ok_builtin is False

    # Toggling dynamic email works immediately
    ok_off, _ = eng.set_unlimited_email_active("newbie@example.com", False)
    assert ok_off is True
    assert eng.get_remaining_quota("u-new", "newbie@example.com") == 3

    class _FakeVerifier:
        def verify(self, token: str):
            if token == "admin-tok":
                return True, {"sub": "adm-1", "email": "a18669358277@gmail.com"}
            if token == "user-tok":
                return True, {"sub": "usr-2", "email": "other@example.com"}
            return False, None

    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        auth_required=False,
        jwt_verifier=_FakeVerifier(),
        ai_copilot_engine=eng,
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Remote non-admin -> 403
        req_user = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/admin/ai_whitelist",
            headers={"Authorization": "Bearer user-tok", "CF-Connecting-IP": "1.2.3.4"},
            method="GET",
        )
        with pytest.raises(urllib.error.HTTPError) as exc403:
            urllib.request.urlopen(req_user, timeout=5)
        assert exc403.value.code == 403

        # Remote admin GET + POST add -> 200
        req_adm_post = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/admin/ai_whitelist",
            data=json.dumps({"action": "add", "emails": ["VIP@Example.com"], "note": "网页后台"}).encode("utf-8"),
            headers={
                "Authorization": "Bearer admin-tok",
                "Content-Type": "application/json",
                "CF-Connecting-IP": "1.2.3.4",
            },
            method="POST",
        )
        with urllib.request.urlopen(req_adm_post, timeout=5) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
        assert doc["ok"] is True
        assert any(r["email"] == "vip@example.com" and r["is_active"] is True for r in doc["items"])

        # Local loopback GET -> 200 without Bearer token
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/admin/ai_whitelist", timeout=5) as resp2:
            doc2 = json.loads(resp2.read().decode("utf-8"))
        assert any(r["email"] == "vip@example.com" for r in doc2["items"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_copilot_rejects_already_broken_stop_and_passes_extended_hours_context(tmp_path):
    bars = _sample_bars(35)
    for i, b in enumerate(bars):
        b["time"] = f"2026-12-15 08:{20 + i:02d}"
        b["session"] = "PRE"
    last_close = bars[-1]["close"]
    sr = {"r2": 145.0, "r1": 132.0, "s1": 114.0, "sl": 110.0, "s2": 104.0}
    det = detect_chart_structures(bars, sr_ladder=sr)

    # 1. 模型把做空止损画在现价下方 (stop < last_close) 时必须强制回退为 stop > last_close
    bad_short = {
        "bias": "bearish",
        "headline": "旧收盘价空单误判",
        "analysis": "测试拦截已被现价击穿的止损",
        "trade_plan": {"side": "short", "entry": last_close - 1.5, "stop": last_close - 0.5, "target": last_close - 3.5},
    }
    clean_short = sanitize_copilot_output(
        bad_short,
        symbol="SNDK",
        last_close=last_close,
        sr_ladder=sr,
        detected_structures=det,
        tf="1m",
        bars=bars,
    )
    tp_s = clean_short["overlays"]["trade_plan"]
    assert tp_s["side"] == "short"
    assert tp_s["target"] < tp_s["entry"] < tp_s["stop"]
    assert tp_s["stop"] > last_close

    # 2. 模型把做多止损画在现价上方 (stop > last_close) 时必须强制回退为 stop < last_close
    bad_long = {
        "bias": "bullish",
        "headline": "多单止损高于现价错误",
        "analysis": "测试拦截高于现价的多单止损",
        "trade_plan": {"side": "long", "entry": last_close + 1.5, "stop": last_close + 0.5, "target": last_close + 3.5},
    }
    clean_long = sanitize_copilot_output(
        bad_long,
        symbol="SNDK",
        last_close=last_close,
        sr_ladder=sr,
        detected_structures=det,
        tf="1m",
        bars=bars,
    )
    tp_l = clean_long["overlays"]["trade_plan"]
    assert tp_l["side"] == "long"
    assert tp_l["target"] > tp_l["entry"] > tp_l["stop"]
    assert tp_l["stop"] < last_close

    # 3. extended_hours=True 图表上下文应透传到 DeepSeek 上下文 JSON 中
    captured_payloads = []

    def fake_post(url: str, hdrs: Dict[str, str], body: Dict[str, Any], to: float):
        captured_payloads.append(body)
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bullish",
                                        "headline": "盘前结构跟进",
                                        "analysis": "测试盘前上下文",
                                        "key_points": ["要点1"],
                                        "risk_warning": "严守止损",
                                        "trade_plan": {
                                            "side": "long",
                                            "entry": last_close,
                                            "stop": round(last_close - 2.0, 2),
                                            "target": round(last_close + 4.0, 2),
                                            "label": "盘前计划",
                                        },
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        )

    old_key = os.environ.get("DEEPSEEK_API_KEY")
    os.environ["DEEPSEEK_API_KEY"] = "test-ds-key"
    try:
        copilot = AiChartCopilotEngine(cache_dir=str(tmp_path), http_post_fn=fake_post)
        st, doc = copilot.analyze(
            symbol="SNDK",
            tf="1m",
            mode="trade_plan",
            user_prompt="",
            user_id="u-ext",
            user_email="ext@example.com",
            chart_payload={
                "symbol": "SNDK",
                "tf": "1m",
                "extended_hours": True,
                "bars": bars,
                "sr_ladder": sr,
                "meta": {"stage": 2, "zeno_score": 60, "market": "US"},
            },
        )
        assert st == 200
        assert len(captured_payloads) == 1
        user_msg = captured_payloads[0]["messages"][1]["content"]
        assert '"extended_hours":true' in user_msg
        assert '"latest_session":"PRE"' in user_msg
        assert doc["overlays"]["trade_plan"]["stop"] < last_close
    finally:
        if old_key is None:
            os.environ.pop("DEEPSEEK_API_KEY", None)
        else:
            os.environ["DEEPSEEK_API_KEY"] = old_key


def test_v41_flash_thinking_prominent_bsl_and_min_rr_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-v41-key")

    # 1. Construct 70 1m bars with an early major unbroken swing high (131.84) and a smaller late chop hump (130.38)
    base_ts = 1797336000
    bars_1m = []
    for i in range(70):
        px = 126.0 + i * 0.05
        sess = "pre" if i < 10 else "reg"
        if i == 25:
            # Major unbroken prominent peak
            o, h, l, c = 130.6, 131.84, 130.4, 131.2
        elif i in (24, 26):
            o, h, l, c = 130.0, 130.8, 129.8, 130.5
        elif i == 27:
            # Drop create bearish FVG below 129.8 -> leave open down to ~128.4
            o, h, l, c = 130.4, 130.4, 128.4, 128.6
        elif i == 28:
            o, h, l, c = 128.6, 129.2, 128.3, 128.9
        elif i == 52:
            # Small minor hump inside chop (must NOT beat 131.84 prominent swing)
            o, h, l, c = 129.9, 130.38, 129.7, 130.1
        elif i >= 55:
            # Climb steadily toward ~129.9 above VWAP 127.72 (strong_bull leader)
            base_c = 128.8 + (i - 55) * 0.075
            o, h, l, c = base_c - 0.08, base_c + 0.12, base_c - 0.15, base_c
        else:
            o, h, l, c = px - 0.1, px + 0.15, px - 0.15, px
        bars_1m.append(
            {
                "time": base_ts + i * 60,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "ema10": round(c - 0.25, 2),
                "ema20": round(c - 0.45, 2),
                "vwap": 127.72,
                "session": sess,
            }
        )

    last_close = bars_1m[-1]["close"]
    det = detect_chart_structures(
        bars_1m,
        sr_ladder={"r2": 159.77, "r1": 140.18, "s1": 117.98, "sl": 111.26, "s2": 104.14},
        tf="1m",
    )
    bsl_prices = [lq["price"] for lq in det["liquidity_lines"] if lq["kind"] == "buyside_liquidity"]
    assert bsl_prices and bsl_prices[0] == 131.84
    assert len(det["fvgs"]) <= 2

    # 2. Thinking mode enabled first + HTTP 400 fallback to non-thinking + R:R>=1.5 + aligned path + macro strong_bull exemption
    payloads = []

    def fake_post(url, headers, payload, timeout):
        payloads.append(payload)
        if len(payloads) == 1:
            return 400, json.dumps({"error": "thinking unsupported mock"})
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bullish",
                                        "headline": "领涨放量站稳VWAP，回踩接多",
                                        "analysis": "1m分时强势运行于VWAP上方。",
                                        "key_points": ["站稳VWAP", "上方BSL 131.84"],
                                        "risk_warning": "大盘偏弱需紧止损",
                                        "trade_plan": {
                                            "side": "long",
                                            "entry": round(last_close, 2),
                                            "stop": round(last_close - 0.60, 2),
                                            # Intentionally too narrow (R:R = 1.0 < 1.5) to test auto-upgrade >= 1.5
                                            "target": round(last_close + 0.60, 2),
                                            "label": "窄目标测试单",
                                        },
                                        "zones": [],
                                        "liquidity_lines": [],
                                        # Intentionally reversed downward path -> must be replaced to match long side
                                        "projected_path": [
                                            {"bar_offset": 0, "price": round(last_close, 2)},
                                            {"bar_offset": 10, "price": round(last_close - 1.5, 2)},
                                        ],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        )

    copilot = AiChartCopilotEngine(cache_dir=str(tmp_path), http_post_fn=fake_post)
    st, doc = copilot.analyze(
        symbol="ANT",
        tf="1m",
        mode="trade_plan",
        user_prompt="",
        user_id="uid-v41",
        macro_pulse={"broad_selloff": {"level": "SEVERE", "note": "系统性防守"}},
        chart_payload={
            "symbol": "ANT",
            "tf": "1m",
            "extended_hours": True,
            "bars": bars_1m,
            "intraday_levels": {"vwap": 127.72, "pdh": 125.74, "pdl": 124.43},
            "sr_ladder": {"r2": 159.77, "r1": 140.18, "s1": 117.98, "sl": 111.26, "s2": 104.14},
            "meta": {"stage": 1, "zeno_score": 50, "market": "US"},
        },
    )
    assert st == 200
    assert len(payloads) == 2
    # First attempt used DeepSeek thinking mode without temperature and max_tokens=4096
    assert payloads[0]["thinking"] == {"type": "enabled"}
    assert payloads[0]["max_tokens"] == 4096
    assert "temperature" not in payloads[0]
    # Fallback attempt disabled thinking and succeeded
    assert payloads[1]["thinking"] == {"type": "disabled"}
    assert doc["provider"] == "deepseek-flash"
    # Enriched 1m context had 60 recent_bars and session/orb/pm/dist_vwap_pct/intraday_trend
    ctx_json = json.loads(payloads[0]["messages"][1]["content"].split("标的完整量化上下文：\n", 1)[1])
    assert len(ctx_json["recent_bars"]) == 60
    assert ctx_json["intraday_window"]["intraday_trend"] == "strong_bull"
    assert ctx_json["intraday_window"]["session_high"] == 131.84
    assert ctx_json["intraday_window"]["orb_15m_high"] is not None
    assert ctx_json["intraday_window"]["pm_high"] is not None
    assert ctx_json["intraday_window"]["dist_vwap_pct"] > 0
    # Strong intraday leader preserved bullish bias & long plan despite macro_risk_locked
    assert doc["bias"] == "bullish"
    tp = doc["overlays"]["trade_plan"]
    assert tp["side"] == "long"
    assert tp["rr"] >= 1.5
    assert doc["overlays"]["projected_path"][-1]["price"] > tp["entry"]

    # 3. Direct 200 on thinking attempt tags provider as deepseek-flash:thinking
    copilot2 = AiChartCopilotEngine(
        cache_dir=str(tmp_path / "c2"),
        http_post_fn=lambda url, headers, payload, timeout: (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bullish",
                                        "headline": "深度思考多单计划",
                                        "analysis": "顺势回踩",
                                        "key_points": ["VWAP支撑"],
                                        "risk_warning": "严格止损",
                                        "trade_plan": {
                                            "side": "long",
                                            "entry": round(last_close, 2),
                                            "stop": round(last_close - 0.5, 2),
                                            "target": round(last_close + 1.1, 2),
                                            "label": "思考多单",
                                        },
                                        "zones": [],
                                        "liquidity_lines": [],
                                        "projected_path": [
                                            {"bar_offset": 0, "price": round(last_close, 2)},
                                            {"bar_offset": 8, "price": round(last_close + 1.1, 2)},
                                        ],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        ),
    )
    st2, doc2 = copilot2.analyze(
        symbol="ANT",
        tf="1m",
        mode="trade_plan",
        user_prompt="",
        user_id="uid-v41-think",
        chart_payload={
            "symbol": "ANT",
            "tf": "1m",
            "bars": bars_1m,
            "sr_ladder": {"r1": 140.18, "s1": 117.98},
            "meta": {"stage": 1, "zeno_score": 50, "market": "US"},
        },
    )
    assert st2 == 200
    assert doc2["provider"] == "deepseek-flash:thinking"


def test_no_raw_field_prompt_and_intraday_meta_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-meta-sync")
    captured = {}

    def fake_post(url, headers, payload, timeout):
        captured["system"] = payload["messages"][0]["content"]
        captured["user"] = payload["messages"][1]["content"]
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "bias": "bearish",
                                        "headline": "反抽VWAP承压看空",
                                        "analysis": "分时结构偏弱，依托上方压制做空。",
                                        "key_points": ["反抽受阻", "第4阶段弱势"],
                                        "risk_warning": "站稳VWAP止损",
                                        "trade_plan": {
                                            "side": "short",
                                            "entry": 120.0,
                                            "stop": 121.0,
                                            "target": 118.0,
                                            "label": "反抽短空",
                                        },
                                        "zones": [],
                                        "liquidity_lines": [],
                                        "projected_path": [
                                            {"bar_offset": 0, "price": 120.0},
                                            {"bar_offset": 8, "price": 118.0},
                                        ],
                                    }
                                )
                            }
                        }
                    ]
                }
            ),
        )

    stale_1m_payload = {
        "symbol": "MU",
        "tf": "1m",
        "bars": _sample_bars(35),
        "sr_ladder": {"r2": 145.0, "r1": 132.0, "s1": 112.0, "sl": 108.0, "s2": 102.0},
        "meta": {"stage": 1, "zeno_score": 50, "market": "US"},
    }
    copilot = AiChartCopilotEngine(cache_dir=str(tmp_path), http_post_fn=fake_post)
    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        ondemand_engine=_DummyOnDemandEngine(stale_1m_payload),
        jwt_verifier=_DummyVerifier(),
        ai_copilot_engine=copilot,
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/ai_chart_plan",
            data=json.dumps(
                {
                    "symbol": "MU",
                    "tf": "1m",
                    "mode": "trade_plan",
                    "zeno_score": 73,
                    "stage": 4,
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            doc = json.loads(resp.read().decode("utf-8"))
        assert doc["provider"] == "deepseek-flash:thinking"
        assert "严禁照抄输入 JSON 的内部英文字段名或枚举值" in captured["system"]
        assert "BEAR_DEFENSE" in captured["system"]
        ctx_json = json.loads(captured["user"].split("标的完整量化上下文：\n", 1)[1])
        assert ctx_json["zeno_score"] == 73
        assert ctx_json["stage"] == 4
    finally:
        srv.shutdown()
        srv.server_close()

    # Verify OnDemandCacheEngine inherits daily meta from static zenoview_charts/MU.json for 1m chart
    import pandas as pd
    from zenoview_ondemand_cache import OnDemandCacheEngine

    static_dir = tmp_path / "zenoview_charts"
    static_dir.mkdir(parents=True, exist_ok=True)
    (static_dir / "MU.json").write_text(
        json.dumps(
            {
                "meta": {
                    "name": "美光科技",
                    "zeno_score": 66,
                    "stage": "第4阶段 下跌",
                    "health": "观察",
                    "rs_rating": 61,
                    "adr20_pct": 7.15,
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    idx = pd.date_range("2026-12-15 09:30", periods=40, freq="1min", tz="America/New_York")
    df_1m = pd.DataFrame(
        {
            "open": [760.0 + i * 0.1 for i in range(40)],
            "high": [760.4 + i * 0.1 for i in range(40)],
            "low": [759.6 + i * 0.1 for i in range(40)],
            "close": [760.2 + i * 0.1 for i in range(40)],
            "volume": [100000 for _ in range(40)],
        },
        index=idx,
    )
    od = OnDemandCacheEngine(
        cache_dir=str(tmp_path),
        chart_fetcher=lambda sym, tf, extended=False: (df_1m, None),
    )
    dm = od._get_daily_meta("MU")
    assert dm is not None
    assert dm["zeno_score"] == 66
    assert dm["stage"] == 4
    st_code, raw_bytes = od.get_chart_bytes("MU", "1m", extended=True)
    assert st_code == 200
    payload_1m = json.loads(raw_bytes.decode("utf-8"))
    assert payload_1m["meta"]["zeno_score"] == 66
    assert payload_1m["meta"]["stage"] == 4
    assert payload_1m["meta"]["name"] == "美光科技"
