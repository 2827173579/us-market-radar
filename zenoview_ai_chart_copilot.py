# -*- coding: utf-8 -*-
"""
ZenoView v3.6.0 — DeepSeek AI 结构解读与 K 线自动画图副驾驶 (zenoview_ai_chart_copilot.py)

设计红线（适配 1G VPS + 生产严格隔离）：
1. 纯 Python 标准库（urllib.request + json + threading），零重型第三方依赖；
2. 严禁修改任何策略文件、老雷达或生产账本；严禁外泄或打印 DEEPSEEK_API_KEY；
3. 严禁纯大模型空口编点位：先用因果白盒算法提取近 45 根 K 线真实未回补 FVG 缺口与摆动流动性，
   并汇总真实撑压天梯（R2/R1/S1/SL/S2）、期权墙、498/498 信号与宏观普跌护盾喂给 DeepSeek，
   再对 AI 输出做严格的几何约束清洗（入场/止损/止盈单调合法化、越界裁剪、系统普跌硬风控锁定）；
4. 独立 Semaphore(2) 并发闸门 + 按用户每日限额持久化（命中缓存不扣次、失败自动退次）+ 10 分钟结果缓存。
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ENV_PATH = os.path.join(BASE_DIR, ".env")
DEFAULT_DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
DEFAULT_DEEPSEEK_MODEL = "deepseek-flash"
FALLBACK_DEEPSEEK_MODEL = "deepseek-chat"
DEFAULT_QUOTA_FILENAME = "zenoview_ai_quota.json"
DEFAULT_AI_WHITELIST_FILENAME = "ai_unlimited_whitelist.json"
_WHITELIST_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
DEFAULT_AI_UNLIMITED_EMAILS = frozenset(
    {
        "a18669358277@gmail.com",
        "letitbee5145@gmail.com",
        "lichaonnan@gmail.com",
        "xxxvic333@gmail.com",
    }
)

VALID_MODES = frozenset({"trade_plan", "risk_check", "fvg_liquidity", "custom"})
_INTRADAY_TFS = frozenset({"1m", "5m", "15m", "30m", "60m", "65m", "4h"})
_SHORT_INTRADAY_TFS = frozenset({"1m", "5m", "15m"})
_CST_TZ = timezone(timedelta(hours=8))

BYOK_PROVIDER_DEFAULTS: Dict[str, Dict[str, str]] = {
    "deepseek": {
        "url": "https://api.deepseek.com/v1/chat/completions",
        "default_model": "deepseek-flash",
        "style": "openai",
    },
    "openai": {
        "url": "https://api.openai.com/v1/chat/completions",
        "default_model": "gpt-4o-mini",
        "style": "openai",
    },
    "anthropic": {
        "url": "https://api.anthropic.com/v1/messages",
        "default_model": "claude-sonnet-4-20250514",
        "style": "anthropic",
    },
    "gemini": {
        "url": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        "default_model": "gemini-2.5-flash",
        "style": "gemini",
    },
    "openrouter": {
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "default_model": "deepseek/deepseek-chat",
        "style": "openai",
    },
    "custom": {
        "url": "",
        "default_model": "gpt-4o-mini",
        "style": "openai",
    },
}

_ERR_INVALID_BYOK_URL = "自定义接口地址必须为合法的公网 HTTPS 地址（禁止内网/本机地址）"
_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".arpa", ".lan", ".home")


def validate_byok_base_url(
    raw_url: str,
    resolve_fn: Optional[Callable[..., Any]] = None,
    style: str = "openai",
) -> Tuple[bool, str, str]:
    """校验用户自带中转接口 URL：强制公网 HTTPS + 严格阻止内网/环回/元数据 SSRF。"""
    txt = str(raw_url or "").strip()
    if not txt or len(txt) > 512:
        return False, "", _ERR_INVALID_BYOK_URL
    try:
        parsed = urllib.parse.urlsplit(txt)
    except Exception:
        return False, "", _ERR_INVALID_BYOK_URL

    if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
        return False, "", _ERR_INVALID_BYOK_URL
    host = str(parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "@" in parsed.netloc or host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        return False, "", _ERR_INVALID_BYOK_URL

    # 拒绝纯 IP 字面量，要求公网域名且全部解析 IP 均为全局公网 IP
    try:
        ipaddress.ip_address(host)
        return False, "", _ERR_INVALID_BYOK_URL
    except ValueError:
        pass

    port = parsed.port or 443
    resolver = resolve_fn or socket.getaddrinfo
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except Exception:
        return False, "", _ERR_INVALID_BYOK_URL
    if not infos:
        return False, "", _ERR_INVALID_BYOK_URL

    for info in infos:
        try:
            sockaddr = info[4]
            ip_str = str(sockaddr[0]).split("%", 1)[0]
            ip_obj = ipaddress.ip_address(ip_str)
            if (
                not ip_obj.is_global
                or ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_reserved
                or ip_obj.is_multicast
                or ip_obj.is_unspecified
            ):
                return False, "", _ERR_INVALID_BYOK_URL
        except Exception:
            return False, "", _ERR_INVALID_BYOK_URL

    path = parsed.path or ""
    if style == "openai":
        clean_path = path.rstrip("/")
        if not clean_path:
            norm_path = "/v1/chat/completions"
        elif clean_path.endswith("/chat/completions"):
            norm_path = clean_path
        else:
            norm_path = f"{clean_path}/chat/completions"
    else:
        norm_path = path or "/"

    norm_url = urllib.parse.urlunsplit(("https", parsed.netloc, norm_path, parsed.query, ""))
    return True, norm_url, ""


def _is_intraday_tf(tf: str) -> bool:
    return str(tf or "").strip().lower() in _INTRADAY_TFS


def _is_short_intraday_tf(tf: str) -> bool:
    return str(tf or "").strip().lower() in _SHORT_INTRADAY_TFS


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def _price_digits(price: float, symbol: str) -> int:
    sym = str(symbol or "").upper()
    if sym.endswith((".SS", ".SZ", ".BJ")) and price < 20.0:
        return 3
    if price < 1.0:
        return 4
    if price < 10.0:
        return 3
    return 2


def load_deepseek_config(env_path: Optional[str] = None) -> Tuple[str, str]:
    """安全加载 DEEPSEEK_API_KEY 与 DEEPSEEK_MODEL（绝不打印或外泄）。"""
    cfg: Dict[str, str] = {}
    p = env_path or DEFAULT_ENV_PATH
    if p and os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k in ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL"):
                        cfg[k] = v
        except Exception:
            pass
    api_key = str(os.environ.get("DEEPSEEK_API_KEY") or cfg.get("DEEPSEEK_API_KEY") or "").strip()
    model = str(
        os.environ.get("ZENOVIEW_COPILOT_MODEL")
        or os.environ.get("DEEPSEEK_MODEL")
        or cfg.get("DEEPSEEK_MODEL")
        or DEFAULT_DEEPSEEK_MODEL
    ).strip() or DEFAULT_DEEPSEEK_MODEL
    return api_key, model


def _default_http_post(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout: float,
) -> Tuple[int, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(exc.code), body


def detect_chart_structures(
    bars: List[Dict[str, Any]],
    sr_ladder: Optional[Dict[str, Any]] = None,
    lookback: int = 45,
    tf: str = "1d",
) -> Dict[str, Any]:
    """
    严格因果白盒结构识别（基于当前已传入历史 K 线序列）：
    - Bullish FVG: bar[i].low > bar[i-2].high，且后续 bar[i+1..end].low 尚未完全回补至 bottom 以下；
    - Bearish FVG: bar[i].high < bar[i-2].low，且后续 bar[i+1..end].high 尚未完全回补至 top 以上；
    - 摆动高低点流动性线: 局部 5-bar 顶底分型对应的 Buyside / Sellside Liquidity。
    """
    if not bars or len(bars) < 5:
        return {"fvgs": [], "liquidity_lines": []}

    norm_tf = str(tf or "1d").strip().lower()
    is_short_intraday = _is_short_intraday_tf(norm_tf)
    if norm_tf in ("1m", "5m"):
        min_gap_pct = 0.0010
        swing_dist = 0.0012
        eff_lookback = max(lookback, 80)
    elif norm_tf in ("15m", "30m", "60m", "65m", "4h"):
        min_gap_pct = 0.0015
        swing_dist = 0.0020
        eff_lookback = max(lookback, 55)
    else:
        min_gap_pct = 0.0025
        swing_dist = 0.0030
        eff_lookback = lookback

    sub = bars[-max(10, min(len(bars), eff_lookback)) :]
    n = len(sub)
    last_close = _safe_float(sub[-1].get("close"), 0.0) or 0.0
    digits = 4 if last_close < 1.0 else (3 if last_close < 10.0 else 2)

    fvgs: List[Dict[str, Any]] = []
    for i in range(2, n - 1):
        h_prev2 = _safe_float(sub[i - 2].get("high"))
        l_prev2 = _safe_float(sub[i - 2].get("low"))
        h_cur = _safe_float(sub[i].get("high"))
        l_cur = _safe_float(sub[i].get("low"))
        if None in (h_prev2, l_prev2, h_cur, l_cur):
            continue

        # 看涨缺口 (Bullish FVG)
        if l_cur > h_prev2 and (l_cur - h_prev2) / max(h_prev2, 1e-6) >= min_gap_pct:
            min_sub_low = min(
                (_safe_float(sub[j].get("low"), l_cur) or l_cur) for j in range(i + 1, n)
            )
            if min_sub_low > h_prev2:
                top_eff = min(l_cur, min_sub_low) if min_sub_low < l_cur else l_cur
                if top_eff > h_prev2:
                    fvgs.append(
                        {
                            "kind": "bullish_fvg",
                            "label": "Bullish FVG",
                            "top": round(top_eff, digits),
                            "bottom": round(h_prev2, digits),
                            "start_time": str(sub[i - 1].get("time") or ""),
                        }
                    )

        # 看跌缺口 (Bearish FVG)
        if h_cur < l_prev2 and (l_prev2 - h_cur) / max(l_prev2, 1e-6) >= min_gap_pct:
            max_sub_high = max(
                (_safe_float(sub[j].get("high"), h_cur) or h_cur) for j in range(i + 1, n)
            )
            if max_sub_high < l_prev2:
                bot_eff = max(h_cur, max_sub_high) if max_sub_high > h_cur else h_cur
                if l_prev2 > bot_eff:
                    fvgs.append(
                        {
                            "kind": "bearish_fvg",
                            "label": "Bearish FVG",
                            "top": round(l_prev2, digits),
                            "bottom": round(bot_eff, digits),
                            "start_time": str(sub[i - 1].get("time") or ""),
                        }
                    )

    # 优先保留距当前现价最近的未补 FVG：1m/5m 最多保留上下各 1 个（合计 <= 2 个），大周期最多 4 个
    fvgs.sort(key=lambda z: abs(((z["top"] + z["bottom"]) * 0.5) - last_close))
    if is_short_intraday:
        above_fvgs = [z for z in fvgs if ((z["top"] + z["bottom"]) * 0.5) >= last_close]
        below_fvgs = [z for z in fvgs if ((z["top"] + z["bottom"]) * 0.5) < last_close]
        picked_fvgs: List[Dict[str, Any]] = []
        if above_fvgs:
            picked_fvgs.append(above_fvgs[0])
        if below_fvgs:
            picked_fvgs.append(below_fvgs[0])
        if len(picked_fvgs) < 2:
            for z in fvgs:
                if z not in picked_fvgs:
                    picked_fvgs.append(z)
                    if len(picked_fvgs) >= 2:
                        break
        fvgs = picked_fvgs
    else:
        fvgs = fvgs[:4]

    # 显著且未被击穿的摆动高低点流动性线（优先显著度而非震荡区内部微小波峰）
    liq: List[Dict[str, Any]] = []
    rad = 3 if n >= 15 else 2
    buy_candidates: List[Tuple[float, float]] = []
    sell_candidates: List[Tuple[float, float]] = []
    for i in range(rad, n - rad):
        hi = _safe_float(sub[i].get("high"))
        lo = _safe_float(sub[i].get("low"))
        if hi is not None:
            nbr_hi = [
                _safe_float(sub[k].get("high"), -1.0) or -1.0
                for k in range(i - rad, i + rad + 1)
                if k != i
            ]
            sub_after_hi = max(
                (_safe_float(sub[j].get("high"), -1.0) or -1.0 for j in range(i + 1, n)),
                default=-1.0,
            )
            if (
                hi >= max(nbr_hi)
                and sub_after_hi <= hi * (1.0 + 1e-4)
                and hi > last_close * (1.0 + swing_dist)
            ):
                local_lo = min(
                    (_safe_float(sub[k].get("low"), hi) or hi)
                    for k in range(max(0, i - 6), min(n, i + 7))
                )
                prominence = max(0.0, hi - local_lo)
                buy_candidates.append((prominence, hi))
        if lo is not None:
            nbr_lo = [
                _safe_float(sub[k].get("low"), 1e12) or 1e12
                for k in range(i - rad, i + rad + 1)
                if k != i
            ]
            sub_after_lo = min(
                (_safe_float(sub[j].get("low"), 1e12) or 1e12 for j in range(i + 1, n)),
                default=1e12,
            )
            if (
                lo <= min(nbr_lo)
                and sub_after_lo >= lo * (1.0 - 1e-4)
                and 0 < lo < last_close * (1.0 - swing_dist)
            ):
                local_hi = max(
                    (_safe_float(sub[k].get("high"), lo) or lo)
                    for k in range(max(0, i - 6), min(n, i + 7))
                )
                prominence = max(0.0, local_hi - lo)
                sell_candidates.append((prominence, lo))

    buy_swing: Optional[float] = max(buy_candidates, key=lambda x: (x[0], -abs(x[1] - last_close)))[1] if buy_candidates else None
    sell_swing: Optional[float] = max(sell_candidates, key=lambda x: (x[0], -abs(x[1] - last_close)))[1] if sell_candidates else None

    r1_val = _safe_float(sr_ladder.get("r1")) if isinstance(sr_ladder, dict) else None
    s1_val = _safe_float(sr_ladder.get("s1")) if isinstance(sr_ladder, dict) else None
    r1_near = r1_val is not None and (not is_short_intraday or abs(r1_val - last_close) / max(last_close, 1e-6) <= 0.04)
    s1_near = s1_val is not None and (not is_short_intraday or abs(s1_val - last_close) / max(last_close, 1e-6) <= 0.04)

    win_slice = sub[-60:] if is_short_intraday else sub[-36:]
    if buy_swing is not None:
        liq.append(
            {
                "kind": "buyside_liquidity",
                "label": "Buyside Liquidity",
                "price": round(buy_swing, digits),
            }
        )
    elif len(win_slice) >= 6:
        win_hi = max((_safe_float(b.get("high"), last_close) or last_close) for b in win_slice)
        if win_hi > last_close * (1.0 + swing_dist * 0.5):
            liq.append(
                {
                    "kind": "buyside_liquidity",
                    "label": "分时高点流动性",
                    "price": round(win_hi, digits),
                }
            )
        elif r1_near and r1_val is not None:
            liq.append(
                {
                    "kind": "buyside_liquidity",
                    "label": "Buyside Liquidity (R1)",
                    "price": round(float(r1_val), digits),
                }
            )
    elif r1_near and r1_val is not None:
        liq.append(
            {
                "kind": "buyside_liquidity",
                "label": "Buyside Liquidity (R1)",
                "price": round(float(r1_val), digits),
            }
        )

    if sell_swing is not None:
        liq.append(
            {
                "kind": "sellside_liquidity",
                "label": "Sellside Liquidity",
                "price": round(sell_swing, digits),
            }
        )
    elif len(win_slice) >= 6:
        win_lo = min((_safe_float(b.get("low"), last_close) or last_close) for b in win_slice)
        if 0 < win_lo < last_close * (1.0 - swing_dist * 0.5):
            liq.append(
                {
                    "kind": "sellside_liquidity",
                    "label": "分时低点流动性",
                    "price": round(win_lo, digits),
                }
            )
        elif s1_near and s1_val is not None:
            liq.append(
                {
                    "kind": "sellside_liquidity",
                    "label": "Sellside Liquidity (S1)",
                    "price": round(float(s1_val), digits),
                }
            )
    elif s1_near and s1_val is not None:
        liq.append(
            {
                "kind": "sellside_liquidity",
                "label": "Sellside Liquidity (S1)",
                "price": round(float(s1_val), digits),
            }
        )

    return {"fvgs": fvgs, "liquidity_lines": liq[:3]}


def _bar_day_key(bar: Dict[str, Any]) -> str:
    t = bar.get("time")
    if isinstance(t, (int, float)) and t > 1e8:
        # Approximate US Eastern day bucket for grouping intraday sessions cleanly
        return str(int((float(t) - 18000.0) // 86400.0))
    s = str(t or "").strip()
    return s[:10] if len(s) >= 10 else s


def _compute_intraday_window_stats(
    bars: Optional[List[Dict[str, Any]]],
    close: float,
    tf: str = "1d",
    vwap: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not bars or len(bars) < 10 or close <= 0:
        return None
    win = bars[-60:]
    highs = [v for v in (_safe_float(b.get("high")) for b in win) if v is not None and v > 0]
    lows = [v for v in (_safe_float(b.get("low")) for b in win) if v is not None and v > 0]
    if not highs or not lows:
        return None
    ranges = []
    for b in bars[-20:]:
        bh = _safe_float(b.get("high"))
        bl = _safe_float(b.get("low"))
        if bh is not None and bl is not None and bh >= bl:
            ranges.append(bh - bl)
    raw_avg = sum(ranges) / len(ranges) if ranges else close * 0.003
    avg_range = max(raw_avg, close * 0.002)

    latest_day = _bar_day_key(bars[-1])
    day_bars = [b for b in bars[-420:] if _bar_day_key(b) == latest_day] if latest_day else list(win)
    if not day_bars:
        day_bars = list(win)
    reg_bars = [b for b in day_bars if str(b.get("session") or "reg").strip().lower() == "reg"]
    pre_bars = [b for b in day_bars if str(b.get("session") or "").strip().lower() == "pre"]

    sess_src = reg_bars or day_bars
    sess_highs = [v for v in (_safe_float(b.get("high")) for b in sess_src) if v is not None and v > 0]
    sess_lows = [v for v in (_safe_float(b.get("low")) for b in sess_src) if v is not None and v > 0]
    session_high = max(sess_highs) if sess_highs else max(highs)
    session_low = min(sess_lows) if sess_lows else min(lows)

    orb_n = 15 if str(tf or "").strip().lower() == "1m" else 3
    orb_src = reg_bars[:orb_n] if len(reg_bars) >= 3 else []
    orb_highs = [v for v in (_safe_float(b.get("high")) for b in orb_src) if v is not None and v > 0]
    orb_lows = [v for v in (_safe_float(b.get("low")) for b in orb_src) if v is not None and v > 0]
    orb_15m_high = max(orb_highs) if orb_highs else None
    orb_15m_low = min(orb_lows) if orb_lows else None

    pm_highs = [v for v in (_safe_float(b.get("high")) for b in pre_bars) if v is not None and v > 0]
    pm_lows = [v for v in (_safe_float(b.get("low")) for b in pre_bars) if v is not None and v > 0]
    pm_high = max(pm_highs) if pm_highs else None
    pm_low = min(pm_lows) if pm_lows else None

    vwap_eff = _safe_float(vwap)
    if vwap_eff is None or vwap_eff <= 0:
        for b in reversed(bars):
            cand_v = _safe_float(b.get("vwap"))
            if cand_v is not None and cand_v > 0:
                vwap_eff = cand_v
                break
    dist_vwap_pct = (
        round((close - vwap_eff) / vwap_eff * 100.0, 2) if (vwap_eff is not None and vwap_eff > 0) else None
    )

    ref_bar = reg_bars[0] if reg_bars else win[0]
    ref_open = _safe_float(ref_bar.get("open")) or _safe_float(ref_bar.get("close")) or close
    gain_pct = ((close - ref_open) / ref_open * 100.0) if ref_open > 0 else 0.0
    e10 = _safe_float(bars[-1].get("ema10"))
    e20 = _safe_float(bars[-1].get("ema20"))
    above_vwap = dist_vwap_pct is not None and dist_vwap_pct > 0.45
    below_vwap = dist_vwap_pct is not None and dist_vwap_pct < -0.45
    above_emas = (e10 is None or close >= e10 * 0.999) and (e20 is None or close >= e20 * 0.998)
    below_emas = (e10 is None or close <= e10 * 1.001) and (e20 is None or close <= e20 * 1.002)

    if (above_vwap and gain_pct >= 2.0 and (above_emas or gain_pct >= 3.0)) or (
        gain_pct >= 3.5 and (dist_vwap_pct is None or dist_vwap_pct >= 0.0)
    ):
        intraday_trend = "strong_bull"
    elif gain_pct >= 0.6 and (dist_vwap_pct is None or dist_vwap_pct >= -0.15):
        intraday_trend = "bull"
    elif (below_vwap and gain_pct <= -2.0 and (below_emas or gain_pct <= -3.0)) or (
        gain_pct <= -3.5 and (dist_vwap_pct is None or dist_vwap_pct <= 0.0)
    ):
        intraday_trend = "strong_bear"
    elif gain_pct <= -0.6 and (dist_vwap_pct is None or dist_vwap_pct <= 0.15):
        intraday_trend = "bear"
    else:
        intraday_trend = "neutral"

    return {
        "high": max(highs),
        "low": min(lows),
        "avg_bar_range": avg_range,
        "session_high": session_high,
        "session_low": session_low,
        "orb_15m_high": orb_15m_high,
        "orb_15m_low": orb_15m_low,
        "pm_high": pm_high,
        "pm_low": pm_low,
        "dist_vwap_pct": dist_vwap_pct,
        "intraday_trend": intraday_trend,
    }


def _build_default_trade_plan(
    close: float,
    sr_ladder: Optional[Dict[str, Any]],
    side: str = "long",
    symbol: str = "",
    bars: Optional[List[Dict[str, Any]]] = None,
    tf: str = "1d",
) -> Dict[str, Any]:
    digits = _price_digits(close, symbol)
    stats = _compute_intraday_window_stats(bars, close) if _is_intraday_tf(tf) else None
    if stats is not None:
        entry = round(close, digits)
        hi_n = stats["high"]
        lo_n = stats["low"]
        avg_r = stats["avg_bar_range"]
        if side == "short":
            stop_raw = min(hi_n * 1.001, close + 2.2 * avg_r)
            if stop_raw <= entry:
                stop_raw = entry + max(avg_r, entry * 0.004)
            stop = round(stop_raw, digits)
            if stop <= entry:
                stop = round(entry * 1.005, digits)
            min_reward = 1.8 * max(stop - entry, entry * 0.002)
            tgt_raw = max(lo_n * 0.998, close - 4.0 * avg_r)
            if tgt_raw >= entry - min_reward:
                tgt_raw = entry - min_reward
            target = round(max(0.0001, tgt_raw), digits)
            risk = max(stop - entry, 1e-6)
            reward = max(entry - target, 0.0)
            return {
                "side": "short",
                "entry": entry,
                "stop": stop,
                "target": target,
                "rr": round(reward / risk, 2),
                "label": "分时短线空单计划",
            }
        stop_raw = max(lo_n * 0.999, close - 2.2 * avg_r)
        if stop_raw >= entry:
            stop_raw = entry - max(avg_r, entry * 0.004)
        stop = round(max(0.0001, stop_raw), digits)
        if stop >= entry:
            stop = round(max(0.0001, entry * 0.995), digits)
        min_reward = 1.8 * max(entry - stop, entry * 0.002)
        tgt_raw = min(hi_n * 1.002, close + 4.0 * avg_r)
        if tgt_raw <= entry + min_reward:
            tgt_raw = entry + min_reward
        target = round(tgt_raw, digits)
        risk = max(entry - stop, 1e-6)
        reward = max(target - entry, 0.0)
        return {
            "side": "long",
            "entry": entry,
            "stop": stop,
            "target": target,
            "rr": round(reward / risk, 2),
            "label": "分时短线多单计划",
        }

    r1 = _safe_float((sr_ladder or {}).get("r1"))
    r2 = _safe_float((sr_ladder or {}).get("r2"))
    s1 = _safe_float((sr_ladder or {}).get("s1"))
    sl = _safe_float((sr_ladder or {}).get("sl"))
    s2 = _safe_float((sr_ladder or {}).get("s2"))

    if side == "short":
        entry = round(r1 if (r1 and r1 > close * 0.98) else close, digits)
        stop = round(r2 if (r2 and r2 > entry * 1.008) else entry * 1.035, digits)
        if stop <= close:
            stop = round(max(entry, close) * 1.015, digits)
        target = round(s1 if (s1 and s1 < entry * 0.985) else entry * 0.92, digits)
        risk = max(stop - entry, 1e-6)
        reward = max(entry - target, 0.0)
        label = "白盒结构空单计划"
    else:
        entry = round(close, digits)
        stop_cand = sl or s1 or s2
        stop = round(
            stop_cand if (stop_cand and 0.45 * entry < stop_cand < entry * 0.992) else entry * 0.94,
            digits,
        )
        tgt_cand = r2 if (r2 and r2 > entry * 1.03) else r1
        target = round(
            tgt_cand if (tgt_cand and entry * 1.012 < tgt_cand < entry * 2.2) else entry * 1.12,
            digits,
        )
        risk = max(entry - stop, 1e-6)
        reward = max(target - entry, 0.0)
        label = "白盒结构多单计划"

    return {
        "side": side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "rr": round(reward / risk, 2),
        "label": label,
    }


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    txt = str(raw_text or "").strip()
    if not txt:
        return None
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", txt)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def sanitize_copilot_output(
    raw_obj: Optional[Dict[str, Any]],
    symbol: str,
    last_close: float,
    sr_ladder: Optional[Dict[str, Any]],
    detected_structures: Dict[str, Any],
    macro_risk_locked: bool = False,
    bars: Optional[List[Dict[str, Any]]] = None,
    tf: str = "1d",
    intraday_trend: Optional[str] = None,
) -> Dict[str, Any]:
    """校验并清洗 DeepSeek 返回的 JSON，防止越界价格/倒挂止盈止损/遗漏系统普跌风控。"""
    digits = _price_digits(last_close, symbol)
    norm_tf = str(tf or "1d").strip().lower()
    is_short_intraday = _is_short_intraday_tf(norm_tf)
    if is_short_intraday:
        lo_bound = max(0.0001, last_close * 0.75)
        hi_bound = max(last_close * 1.30, last_close + 0.01)
    elif _is_intraday_tf(norm_tf):
        lo_bound = max(0.0001, last_close * 0.60)
        hi_bound = max(last_close * 1.50, last_close + 0.01)
    else:
        lo_bound = max(0.0001, last_close * 0.4)
        hi_bound = max(last_close * 2.2, last_close + 0.01)

    def _clamp_px(v: Any) -> Optional[float]:
        f = _safe_float(v)
        if f is None or f <= 0:
            return None
        if f < lo_bound or f > hi_bound:
            return None
        return round(f, digits)

    obj = raw_obj if isinstance(raw_obj, dict) else {}
    bias = str(obj.get("bias") or "neutral").strip().lower()
    if bias not in ("bullish", "bearish", "neutral"):
        bias = "neutral"

    headline = str(obj.get("headline") or f"{symbol} 结构解析与交易计划").strip()[:80]
    analysis = str(obj.get("analysis") or "已完成白盒结构分析，请结合支撑阻力与仓位风控执行。").strip()[:600]
    raw_points = obj.get("key_points")
    key_points: List[str] = []
    if isinstance(raw_points, list):
        for pt in raw_points[:4]:
            s = str(pt or "").strip()
            if s:
                key_points.append(s[:120])

    risk_warning = str(obj.get("risk_warning") or "严格遵守预设防守止损，单笔风险建议控制在总资金 1%–2% 以内。").strip()[:220]
    strong_intraday_leader = is_short_intraday and intraday_trend == "strong_bull"
    if macro_risk_locked:
        if bias == "bullish" and not strong_intraday_leader:
            bias = "neutral"
        if "普跌" not in risk_warning and "风控" not in risk_warning:
            risk_warning = "⚠️ 当前美股处于系统性普跌风控状态，S1 支撑易击穿，严禁激进左侧抄底；" + risk_warning
        risk_warning = risk_warning[:240]

    # 清洗 trade_plan（确保方向与 bias 一致，且盈亏比 R:R >= 1.5）
    tp_raw = obj.get("trade_plan") if isinstance(obj.get("trade_plan"), dict) else {}
    side = str(tp_raw.get("side") or ("short" if bias == "bearish" else "long")).strip().lower()
    if side not in ("long", "short"):
        side = "long"
    if bias == "bullish" and side != "long":
        side = "long"
    elif bias == "bearish" and side != "short":
        side = "short"

    fallback_tp = _build_default_trade_plan(
        last_close,
        sr_ladder,
        side=side,
        symbol=symbol,
        bars=bars,
        tf=norm_tf,
    )
    entry = _clamp_px(tp_raw.get("entry")) or fallback_tp["entry"]
    stop = _clamp_px(tp_raw.get("stop")) or fallback_tp["stop"]
    target = _clamp_px(tp_raw.get("target")) or fallback_tp["target"]

    if side == "long":
        if not (target > entry > stop and stop < last_close):
            entry = fallback_tp["entry"]
            stop = fallback_tp["stop"]
            target = fallback_tp["target"]
        risk = max(entry - stop, 1e-6)
        rr = round(max(target - entry, 0.0) / risk, 2)
        if rr < 1.5:
            adj_target = round(entry + 1.8 * risk, digits)
            if lo_bound <= adj_target <= hi_bound and adj_target > entry:
                target = adj_target
                rr = round(max(target - entry, 0.0) / risk, 2)
            if rr < 1.5:
                entry = fallback_tp["entry"]
                stop = fallback_tp["stop"]
                target = fallback_tp["target"]
                rr = round(max(target - entry, 0.0) / max(entry - stop, 1e-6), 2)
    else:
        if not (target < entry < stop and stop > last_close):
            entry = fallback_tp["entry"]
            stop = fallback_tp["stop"]
            target = fallback_tp["target"]
        risk = max(stop - entry, 1e-6)
        rr = round(max(entry - target, 0.0) / risk, 2)
        if rr < 1.5:
            adj_target = round(max(0.0001, entry - 1.8 * risk), digits)
            if lo_bound <= adj_target <= hi_bound and adj_target < entry:
                target = adj_target
                rr = round(max(entry - target, 0.0) / risk, 2)
            if rr < 1.5:
                entry = fallback_tp["entry"]
                stop = fallback_tp["stop"]
                target = fallback_tp["target"]
                rr = round(max(entry - target, 0.0) / max(stop - entry, 1e-6), 2)

    tp_label = str(tp_raw.get("label") or fallback_tp["label"]).strip()[:36]
    trade_plan = {
        "side": side,
        "entry": round(entry, digits),
        "stop": round(stop, digits),
        "target": round(target, digits),
        "rr": rr,
        "label": tp_label,
    }

    # 清洗 zones（最多 4 个；若模型未给或全被过滤则回退白盒 FVG）
    zones: List[Dict[str, Any]] = []
    raw_zones = obj.get("zones")
    if isinstance(raw_zones, list):
        for z in raw_zones:
            if not isinstance(z, dict):
                continue
            z_kind = str(z.get("kind") or "support").strip().lower()
            if z_kind not in ("bullish_fvg", "bearish_fvg", "support", "resistance"):
                z_kind = "support"
            p_top = _clamp_px(z.get("top"))
            p_bot = _clamp_px(z.get("bottom"))
            if p_top is None or p_bot is None:
                continue
            if p_bot > p_top:
                p_top, p_bot = p_bot, p_top
            if p_top == p_bot:
                continue
            zones.append(
                {
                    "kind": z_kind,
                    "label": str(z.get("label") or z_kind.upper()).strip()[:28],
                    "top": p_top,
                    "bottom": p_bot,
                    "start_time": str(z.get("start_time") or "")[:20] or None,
                }
            )
            if len(zones) >= 4:
                break
    if not zones:
        zones = list(detected_structures.get("fvgs") or [])[:4]
    if is_short_intraday and len(zones) > 2:
        above_z = [z for z in zones if ((z["top"] + z["bottom"]) * 0.5) >= last_close]
        below_z = [z for z in zones if ((z["top"] + z["bottom"]) * 0.5) < last_close]
        compact_z: List[Dict[str, Any]] = []
        if above_z:
            compact_z.append(above_z[0])
        if below_z:
            compact_z.append(below_z[0])
        if len(compact_z) < 2:
            for z in zones:
                if z not in compact_z:
                    compact_z.append(z)
                    if len(compact_z) >= 2:
                        break
        zones = compact_z

    # 清洗 liquidity_lines（最多 3 条）
    liq_lines: List[Dict[str, Any]] = []
    raw_liq = obj.get("liquidity_lines")
    if isinstance(raw_liq, list):
        for lq in raw_liq:
            if not isinstance(lq, dict):
                continue
            px = _clamp_px(lq.get("price"))
            if px is None:
                continue
            kind = str(lq.get("kind") or "buyside_liquidity").strip().lower()
            if kind not in ("buyside_liquidity", "sellside_liquidity"):
                kind = "buyside_liquidity" if px >= last_close else "sellside_liquidity"
            liq_lines.append(
                {
                    "kind": kind,
                    "label": str(lq.get("label") or ("BSL" if kind == "buyside_liquidity" else "SSL")).strip()[:30],
                    "price": px,
                }
            )
            if len(liq_lines) >= 3:
                break
    if not liq_lines:
        liq_lines = list(detected_structures.get("liquidity_lines") or [])[:3]

    # 清洗 projected_path（最多 5 个未来偏移点，且终值方向必须与 trade_plan.side 一致）
    path_pts: List[Dict[str, Any]] = []
    raw_path = obj.get("projected_path")
    if isinstance(raw_path, list):
        for idx, pt in enumerate(raw_path[:5]):
            if not isinstance(pt, dict):
                continue
            px = _clamp_px(pt.get("price"))
            if px is None:
                continue
            off = pt.get("bar_offset")
            try:
                off_int = int(off)
            except Exception:
                off_int = (idx + 1) * 4
            off_int = max(0, min(28, off_int))
            path_pts.append({"bar_offset": off_int, "price": px})
    path_aligned = False
    if len(path_pts) >= 2:
        end_px = path_pts[-1]["price"]
        start_px = path_pts[0]["price"]
        if side == "long":
            path_aligned = end_px > entry and end_px >= start_px
        else:
            path_aligned = end_px < entry and end_px <= start_px
    if not path_aligned:
        mid_pullback = round(entry if side == "long" else (entry + last_close) * 0.5, digits)
        path_pts = [
            {"bar_offset": 0, "price": round(last_close, digits)},
            {"bar_offset": 4, "price": mid_pullback},
            {"bar_offset": 10, "price": trade_plan["target"]},
        ]

    return {
        "bias": bias,
        "headline": headline,
        "analysis": analysis,
        "key_points": key_points,
        "risk_warning": risk_warning,
        "overlays": {
            "trade_plan": trade_plan,
            "zones": zones,
            "liquidity_lines": liq_lines,
            "projected_path": path_pts,
        },
    }


class AiChartCopilotEngine:
    """Thread-safe, memory-bounded DeepSeek AI Chart Copilot with daily quota & cache."""

    def __init__(
        self,
        cache_dir: str,
        env_path: Optional[str] = None,
        daily_limit: int = 5,
        cache_ttl_sec: int = 600,
        max_concurrency: int = 4,
        timeout_sec: float = 55.0,
        http_post_fn: Optional[Callable[..., Tuple[int, str]]] = None,
        unlimited_emails: Optional[Iterable[str]] = None,
    ) -> None:
        self.cache_dir = os.path.realpath(cache_dir)
        os.makedirs(self.cache_dir, exist_ok=True)
        self.quota_path = os.path.join(self.cache_dir, DEFAULT_QUOTA_FILENAME)
        self.whitelist_path = os.path.join(self.cache_dir, DEFAULT_AI_WHITELIST_FILENAME)
        self.env_path = env_path
        self.daily_limit = max(1, int(daily_limit))
        self.cache_ttl_sec = max(30, int(cache_ttl_sec))
        self.timeout_sec = max(5.0, float(timeout_sec))
        self._http_post = http_post_fn or _default_http_post
        self._sem = threading.Semaphore(max(1, int(max_concurrency)))
        self._cache_lock = threading.Lock()
        self._quota_lock = threading.Lock()
        self._whitelist_lock = threading.Lock()
        self._whitelist_mtime: float = -1.0
        self._dynamic_whitelist_rows: Dict[str, Dict[str, Any]] = {}
        self._cache: Dict[Tuple[str, str, str, str], Tuple[float, Dict[str, Any]]] = {}
        env_unlimited = [
            e.strip().lower()
            for e in str(os.environ.get("ZENOVIEW_AI_UNLIMITED_EMAILS") or "").split(",")
            if e.strip()
        ]
        extra_unlimited = [str(e).strip().lower() for e in (unlimited_emails or []) if str(e).strip()]
        self._base_unlimited_emails = frozenset(set(DEFAULT_AI_UNLIMITED_EMAILS) | set(env_unlimited) | set(extra_unlimited))
        self._unlimited_emails = self._base_unlimited_emails
        self._reload_dynamic_whitelist_if_needed(force=True)

    def _reload_dynamic_whitelist_if_needed(self, force: bool = False) -> None:
        with self._whitelist_lock:
            try:
                cur_mtime = os.stat(self.whitelist_path).st_mtime if os.path.exists(self.whitelist_path) else -1.0
            except Exception:
                cur_mtime = -1.0
            if not force and cur_mtime == self._whitelist_mtime:
                return
            rows: Dict[str, Dict[str, Any]] = {}
            if cur_mtime >= 0:
                try:
                    with open(self.whitelist_path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    items = raw.get("items") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                    if isinstance(items, list):
                        for it in items:
                            if not isinstance(it, dict):
                                continue
                            em = str(it.get("email") or "").strip().lower()
                            if not _WHITELIST_EMAIL_RE.match(em):
                                continue
                            rows[em] = {
                                "email": em,
                                "note": str(it.get("note") or "AI画图白名单").strip()[:120],
                                "is_active": bool(it.get("is_active", True)),
                                "created_at": str(it.get("created_at") or ""),
                            }
                except Exception:
                    pass
            self._dynamic_whitelist_rows = rows
            self._whitelist_mtime = cur_mtime
            active_dyn = {em for em, row in rows.items() if row.get("is_active")}
            self._unlimited_emails = frozenset(set(self._base_unlimited_emails) | active_dyn)

    def _save_dynamic_whitelist_locked(self, rows: Dict[str, Dict[str, Any]]) -> None:
        tmp = f"{self.whitelist_path}.tmp"
        ordered = sorted(
            rows.values(),
            key=lambda x: (str(x.get("created_at") or ""), str(x.get("email") or "")),
            reverse=True,
        )
        payload = {"updated_at": datetime.now(_CST_TZ).isoformat(), "items": ordered}
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.whitelist_path)
        try:
            self._whitelist_mtime = os.stat(self.whitelist_path).st_mtime
        except Exception:
            self._whitelist_mtime = -1.0
        self._dynamic_whitelist_rows = dict(rows)
        active_dyn = {em for em, row in rows.items() if row.get("is_active")}
        self._unlimited_emails = frozenset(set(self._base_unlimited_emails) | active_dyn)

    def get_whitelist_snapshot(self) -> Dict[str, Any]:
        self._reload_dynamic_whitelist_if_needed()
        with self._whitelist_lock:
            merged: List[Dict[str, Any]] = []
            seen = set()
            for em, row in sorted(
                self._dynamic_whitelist_rows.items(),
                key=lambda kv: (str(kv[1].get("created_at") or ""), kv[0]),
                reverse=True,
            ):
                seen.add(em)
                is_builtin = em in self._base_unlimited_emails
                merged.append(
                    {
                        "email": em,
                        "note": str(row.get("note") or ("系统内置白名单" if is_builtin else "AI画图白名单")),
                        "is_active": True if is_builtin else bool(row.get("is_active", True)),
                        "is_builtin": is_builtin,
                        "created_at": str(row.get("created_at") or ""),
                    }
                )
            for em in sorted(self._base_unlimited_emails):
                if em in seen:
                    continue
                merged.append(
                    {
                        "email": em,
                        "note": "系统内置白名单",
                        "is_active": True,
                        "is_builtin": True,
                        "created_at": "",
                    }
                )
            total_active = sum(1 for r in merged if r["is_active"])
            return {"items": merged, "total_active": total_active, "total": len(merged)}

    def add_unlimited_emails(self, emails: Iterable[str], note: str = "AI画图白名单") -> Dict[str, Any]:
        self._reload_dynamic_whitelist_if_needed()
        clean_note = str(note or "").strip()[:120] or "AI画图白名单"
        now_iso = datetime.now(_CST_TZ).strftime("%Y-%m-%d %H:%M:%S CST")
        added = 0
        with self._whitelist_lock:
            rows = dict(self._dynamic_whitelist_rows)
            for raw in emails:
                em = str(raw or "").strip().lower()
                if not _WHITELIST_EMAIL_RE.match(em) or len(em) > 120:
                    continue
                if em in self._base_unlimited_emails:
                    added += 1
                    continue
                prev = rows.get(em)
                rows[em] = {
                    "email": em,
                    "note": clean_note,
                    "is_active": True,
                    "created_at": str(prev.get("created_at") or now_iso) if prev else now_iso,
                }
                added += 1
            self._save_dynamic_whitelist_locked(rows)
        snap = self.get_whitelist_snapshot()
        snap["added"] = added
        return snap

    def set_unlimited_email_active(self, email: str, is_active: bool) -> Tuple[bool, Dict[str, Any]]:
        self._reload_dynamic_whitelist_if_needed()
        em = str(email or "").strip().lower()
        if em in self._base_unlimited_emails:
            return False, self.get_whitelist_snapshot()
        with self._whitelist_lock:
            rows = dict(self._dynamic_whitelist_rows)
            if em not in rows:
                return False, self.get_whitelist_snapshot()
            rows[em] = dict(rows[em], is_active=bool(is_active))
            self._save_dynamic_whitelist_locked(rows)
        return True, self.get_whitelist_snapshot()

    def delete_unlimited_email(self, email: str) -> Tuple[bool, Dict[str, Any]]:
        self._reload_dynamic_whitelist_if_needed()
        em = str(email or "").strip().lower()
        if em in self._base_unlimited_emails:
            return False, self.get_whitelist_snapshot()
        with self._whitelist_lock:
            rows = dict(self._dynamic_whitelist_rows)
            if em not in rows:
                return False, self.get_whitelist_snapshot()
            del rows[em]
            self._save_dynamic_whitelist_locked(rows)
        return True, self.get_whitelist_snapshot()

    def _is_unlimited(self, user_id: str, user_email: str = "") -> bool:
        self._reload_dynamic_whitelist_if_needed()
        uid = str(user_id or "").strip()
        email = str(user_email or "").strip().lower()
        return (
            uid == "local_admin"
            or uid.lower() in self._unlimited_emails
            or (bool(email) and email in self._unlimited_emails)
        )

    def _today_key(self) -> str:
        return datetime.now(_CST_TZ).strftime("%Y-%m-%d")

    def _load_quota_doc_locked(self) -> Dict[str, Dict[str, int]]:
        today = self._today_key()
        try:
            if os.path.exists(self.quota_path):
                with open(self.quota_path, "r", encoding="utf-8") as f:
                    doc = json.load(f)
                if isinstance(doc, dict):
                    val = doc.get(today)
                    if isinstance(val, dict):
                        return {today: {str(k): int(v) for k, v in val.items()}}
        except Exception:
            pass
        return {today: {}}

    def _save_quota_doc_locked(self, doc: Dict[str, Dict[str, int]]) -> None:
        tmp = f"{self.quota_path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.quota_path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def get_remaining_quota(self, user_id: str, user_email: str = "") -> int:
        if self._is_unlimited(user_id, user_email):
            return 999
        uid = str(user_id or "").strip() or "anon"
        today = self._today_key()
        with self._quota_lock:
            doc = self._load_quota_doc_locked()
            used = int((doc.get(today) or {}).get(uid, 0))
            return max(0, self.daily_limit - used)

    def _consume_quota(self, user_id: str, user_email: str = "") -> Tuple[bool, int]:
        if self._is_unlimited(user_id, user_email):
            return True, 999
        uid = str(user_id or "").strip() or "anon"
        today = self._today_key()
        with self._quota_lock:
            doc = self._load_quota_doc_locked()
            bucket = doc.setdefault(today, {})
            used = int(bucket.get(uid, 0))
            if used >= self.daily_limit:
                return False, 0
            bucket[uid] = used + 1
            self._save_quota_doc_locked(doc)
            return True, max(0, self.daily_limit - (used + 1))

    def _refund_quota(self, user_id: str, user_email: str = "") -> None:
        if self._is_unlimited(user_id, user_email):
            return
        uid = str(user_id or "").strip() or "anon"
        today = self._today_key()
        with self._quota_lock:
            doc = self._load_quota_doc_locked()
            bucket = doc.get(today)
            if isinstance(bucket, dict) and int(bucket.get(uid, 0)) > 0:
                bucket[uid] = int(bucket[uid]) - 1
                self._save_quota_doc_locked(doc)

    def _call_deepseek_json(
        self,
        api_key: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
    ) -> Tuple[bool, Optional[Dict[str, Any]], str, str]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        tried = []
        candidates = [(model, True), (model, False), (FALLBACK_DEEPSEEK_MODEL, False)]
        for cand_model, use_thinking in candidates:
            key = (cand_model, use_thinking)
            if key in tried:
                continue
            tried.append(key)
            enable_think = bool(use_thinking and cand_model != FALLBACK_DEEPSEEK_MODEL)
            payload: Dict[str, Any] = {
                "model": cand_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "max_tokens": 4096 if enable_think else 1400,
                "response_format": {"type": "json_object"},
            }
            if enable_think:
                payload["thinking"] = {"type": "enabled"}
            else:
                payload["temperature"] = 0.25
                if cand_model != FALLBACK_DEEPSEEK_MODEL:
                    payload["thinking"] = {"type": "disabled"}
            status = 0
            raw = ""
            last_net_err: Optional[str] = None
            for attempt in range(2):
                try:
                    status, raw = self._http_post(
                        DEFAULT_DEEPSEEK_URL,
                        headers,
                        payload,
                        self.timeout_sec,
                    )
                    last_net_err = None
                except Exception as exc:
                    last_net_err = f"network_error:{type(exc).__name__}"
                    if attempt == 0:
                        time.sleep(0.8)
                        continue
                    return False, None, cand_model, last_net_err

                if status in (429, 502, 503, 504) and attempt == 0:
                    time.sleep(0.9)
                    continue
                break

            if last_net_err:
                return False, None, cand_model, last_net_err

            if status == 200:
                try:
                    doc = json.loads(raw)
                    choices = doc.get("choices") or []
                    msg = (choices[0] or {}).get("message") if choices else {}
                    text = str((msg or {}).get("content") or "").strip()
                    parsed = _extract_json_object(text)
                    if parsed is not None:
                        tag = f"{cand_model}:thinking" if enable_think else cand_model
                        return True, parsed, tag, ""
                    return False, None, cand_model, "invalid_model_json"
                except Exception:
                    return False, None, cand_model, "invalid_api_json"

            if status in (400, 404):
                continue
            return False, None, cand_model, f"http_{status}"
        return False, None, model, "deepseek_failed"

    def _call_byok_json(
        self,
        *,
        provider: str,
        api_key: str,
        model: str,
        target_url: str,
        system_prompt: str,
        user_prompt: str,
    ) -> Tuple[bool, Optional[Dict[str, Any]], str, str]:
        spec = BYOK_PROVIDER_DEFAULTS[provider]
        style = spec["style"]
        eff_model = (str(model or "").strip() or spec["default_model"])[:120]

        if style == "anthropic":
            url = target_url or spec["url"]
            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
            payload: Dict[str, Any] = {
                "model": eff_model,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
                "temperature": 0.25,
                "max_tokens": 1200,
            }
            try:
                status, raw = self._http_post(url, headers, payload, self.timeout_sec)
            except Exception as exc:
                return False, None, f"{provider}:{eff_model}", f"network_error:{type(exc).__name__}"
            if status in (401, 403):
                return False, None, f"{provider}:{eff_model}", "byok_auth_failed"
            if status != 200:
                return False, None, f"{provider}:{eff_model}", f"http_{status}"
            try:
                doc = json.loads(raw)
                blocks = doc.get("content") if isinstance(doc.get("content"), list) else []
                text = "\n".join(
                    str(b.get("text") or "")
                    for b in blocks
                    if isinstance(b, dict) and b.get("type") == "text"
                ).strip()
                parsed = _extract_json_object(text)
                if parsed is not None:
                    return True, parsed, f"{provider}:{eff_model}", ""
                return False, None, f"{provider}:{eff_model}", "invalid_model_json"
            except Exception:
                return False, None, f"{provider}:{eff_model}", "invalid_api_json"

        if style == "gemini":
            safe_model = re.sub(r"[^A-Za-z0-9._-]", "", eff_model) or spec["default_model"]
            if target_url:
                url = target_url
            else:
                url = spec["url"].format(model=safe_model)
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            }
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0.25,
                    "maxOutputTokens": 1400,
                    "responseMimeType": "application/json",
                },
            }
            try:
                status, raw = self._http_post(url, headers, payload, self.timeout_sec)
            except Exception as exc:
                return False, None, f"gemini:{safe_model}", f"network_error:{type(exc).__name__}"
            if status in (401, 403):
                return False, None, f"gemini:{safe_model}", "byok_auth_failed"
            if status != 200:
                return False, None, f"gemini:{safe_model}", f"http_{status}"
            try:
                doc = json.loads(raw)
                cands = doc.get("candidates") if isinstance(doc.get("candidates"), list) else []
                parts = ((cands[0] or {}).get("content") or {}).get("parts") if cands else []
                text = "\n".join(
                    str(p.get("text") or "")
                    for p in (parts or [])
                    if isinstance(p, dict)
                ).strip()
                parsed = _extract_json_object(text)
                if parsed is not None:
                    return True, parsed, f"gemini:{safe_model}", ""
                return False, None, f"gemini:{safe_model}", "invalid_model_json"
            except Exception:
                return False, None, f"gemini:{safe_model}", "invalid_api_json"

        # OpenAI 兼容协议（DeepSeek / OpenAI GPT / OpenRouter / 自定义中转）
        url = target_url or spec["url"]
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        if provider == "openrouter":
            headers["HTTP-Referer"] = "https://zenoview.app"
            headers["X-Title"] = "ZenoView"

        for use_json_fmt in (True, False):
            payload = {
                "model": eff_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.25,
                "max_tokens": 1200,
            }
            if use_json_fmt:
                payload["response_format"] = {"type": "json_object"}
            if provider == "deepseek" and eff_model == "deepseek-flash":
                payload["thinking"] = {"type": "disabled"}

            try:
                status, raw = self._http_post(url, headers, payload, self.timeout_sec)
            except Exception as exc:
                return False, None, f"{provider}:{eff_model}", f"network_error:{type(exc).__name__}"

            if status in (401, 403):
                return False, None, f"{provider}:{eff_model}", "byok_auth_failed"
            if status == 400 and use_json_fmt:
                continue
            if status != 200:
                return False, None, f"{provider}:{eff_model}", f"http_{status}"
            try:
                doc = json.loads(raw)
                choices = doc.get("choices") or []
                msg = (choices[0] or {}).get("message") if choices else {}
                text = str((msg or {}).get("content") or "").strip()
                parsed = _extract_json_object(text)
                if parsed is not None:
                    return True, parsed, f"{provider}:{eff_model}", ""
                return False, None, f"{provider}:{eff_model}", "invalid_model_json"
            except Exception:
                return False, None, f"{provider}:{eff_model}", "invalid_api_json"
        return False, None, f"{provider}:{eff_model}", "byok_failed"

    def analyze(
        self,
        *,
        symbol: str,
        tf: str,
        mode: str,
        user_prompt: str,
        user_id: str,
        chart_payload: Dict[str, Any],
        options_wall: Optional[Dict[str, Any]] = None,
        ai_prediction: Optional[Dict[str, Any]] = None,
        macro_pulse: Optional[Dict[str, Any]] = None,
        user_email: str = "",
        byok: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        using_byok = False
        byok_provider = ""
        byok_api_key = ""
        byok_model = ""
        byok_target_url = ""
        if isinstance(byok, dict) and str(byok.get("api_key") or "").strip():
            byok_provider = str(byok.get("provider") or "deepseek").strip().lower()
            byok_api_key = str(byok.get("api_key") or "").strip()
            byok_model = str(byok.get("model") or "").strip()
            if byok_provider not in BYOK_PROVIDER_DEFAULTS:
                return 400, {
                    "error": "invalid_byok_provider",
                    "message": "不支持的 AI 服务商，请选择 DeepSeek / Claude / GPT / Gemini / OpenRouter / 自定义中转",
                }
            if len(byok_api_key) > 512:
                return 400, {
                    "error": "invalid_byok_key",
                    "message": "API Key 长度不合法",
                }
            raw_base = str(byok.get("base_url") or "").strip()
            style = BYOK_PROVIDER_DEFAULTS[byok_provider]["style"]
            if byok_provider == "custom" or raw_base:
                ok_url, norm_url, url_err = validate_byok_base_url(raw_base, style=style)
                if not ok_url:
                    return 400, {
                        "error": "invalid_byok_url",
                        "message": url_err,
                    }
                byok_target_url = norm_url
            using_byok = True

        is_unlimited = using_byok or self._is_unlimited(user_id, user_email)
        eff_daily_limit = 999 if is_unlimited else self.daily_limit
        sym = str(symbol or "").strip().upper()
        norm_tf = str(tf or "1d").strip().lower()
        norm_mode = str(mode or "trade_plan").strip().lower()
        if norm_mode not in VALID_MODES:
            norm_mode = "trade_plan"
        clean_prompt = re.sub(r"\s+", " ", str(user_prompt or "").strip())[:300]

        bars = chart_payload.get("bars") if isinstance(chart_payload, dict) else None
        if not isinstance(bars, list) or len(bars) < 5:
            return 400, {
                "error": "insufficient_bars",
                "message": f"{sym} K线数据不足，无法生成结构计划",
            }

        last_bar = bars[-1]
        last_close = _safe_float(last_bar.get("close"), 0.0) or 0.0
        if last_close <= 0:
            return 400, {"error": "invalid_price", "message": "无效收盘价格"}

        cache_key = (sym, norm_tf, norm_mode, clean_prompt.lower())
        now_ts = time.time()
        if not using_byok:
            with self._cache_lock:
                hit = self._cache.get(cache_key)
                if hit and (now_ts - hit[0]) < self.cache_ttl_sec:
                    cached_doc = dict(hit[1])
                    cached_doc["cached"] = True
                    cached_doc["remaining_quota"] = self.get_remaining_quota(user_id, user_email)
                    cached_doc["daily_limit"] = eff_daily_limit
                    cached_doc["unlimited"] = is_unlimited
                    cached_doc["using_byok"] = False
                    return 200, cached_doc

            api_key, model_name = load_deepseek_config(self.env_path)
            if not api_key:
                return 503, {
                    "error": "missing_deepseek_key",
                    "message": "服务端暂未配置 DeepSeek API 密钥",
                }

            allowed, remaining_after = self._consume_quota(user_id, user_email)
            if not allowed:
                return 429, {
                    "error": "daily_quota_exceeded",
                    "message": (
                        f"今日免费 DeepSeek AI 画图额度已用完（每日 {self.daily_limit} 次，明日自动刷新）。"
                        "你可以在上方接入自己的 API Key（支持 DeepSeek / Claude / GPT / Gemini / OpenRouter 等）免费无限用；"
                        "也可以去 Discord 群里问群主帮你跑一下，或者赞助支持一下服务器与 API 成本，找群主直接给你加上无限制白名单 哈哈！"
                    ),
                    "remaining_quota": 0,
                    "daily_limit": self.daily_limit,
                }
        else:
            api_key, model_name = "", ""
            remaining_after = 999

        if not self._sem.acquire(timeout=2.0):
            if not using_byok:
                self._refund_quota(user_id, user_email)
            return 503, {
                "error": "ai_busy",
                "message": "当前 AI 画图算力排队中，请 3 秒后重试",
                "remaining_quota": 999 if using_byok else self.get_remaining_quota(user_id, user_email),
            }

        try:
            sr_ladder = chart_payload.get("sr_ladder") if isinstance(chart_payload.get("sr_ladder"), dict) else None
            structures = detect_chart_structures(bars, sr_ladder=sr_ladder, tf=norm_tf)
            meta = chart_payload.get("meta") if isinstance(chart_payload.get("meta"), dict) else {}
            intraday_levels = (
                chart_payload.get("intraday_levels")
                if isinstance(chart_payload.get("intraday_levels"), dict)
                else {}
            )
            market = str(meta.get("market") or "").upper()
            is_cn = sym.endswith((".SS", ".SZ", ".BJ")) or market.startswith("CN")
            is_crypto = sym.endswith("-USD") or market == "CRYPTO"
            is_intraday = _is_intraday_tf(norm_tf)
            is_short_intraday = _is_short_intraday_tf(norm_tf)

            vwap_val = _safe_float(intraday_levels.get("vwap"))
            if vwap_val is None:
                for b in reversed(bars):
                    cand_vwap = _safe_float(b.get("vwap"))
                    if cand_vwap is not None:
                        vwap_val = cand_vwap
                        break
            pdh_val = _safe_float(intraday_levels.get("pdh")) or _safe_float(meta.get("pdh"))
            pdl_val = _safe_float(intraday_levels.get("pdl")) or _safe_float(meta.get("pdl"))
            intraday_stats = (
                _compute_intraday_window_stats(bars, last_close, tf=norm_tf, vwap=vwap_val)
                if is_intraday
                else None
            )

            broad_selloff = (macro_pulse or {}).get("broad_selloff") if isinstance(macro_pulse, dict) else None
            macro_risk_locked = (
                not is_cn
                and not is_crypto
                and isinstance(broad_selloff, dict)
                and str(broad_selloff.get("level") or "").upper() == "SEVERE"
            )

            bar_slice = bars[-60:] if is_short_intraday else (bars[-40:] if is_intraday else bars[-26:])
            recent_bars = [
                {
                    "t": b.get("time"),
                    "o": _safe_float(b.get("open")),
                    "h": _safe_float(b.get("high")),
                    "l": _safe_float(b.get("low")),
                    "c": _safe_float(b.get("close")),
                    "e10": _safe_float(b.get("ema10")),
                    "e20": _safe_float(b.get("ema20")),
                    "e50": _safe_float(b.get("ema50")),
                    "vwap": _safe_float(b.get("vwap")),
                    "sess": b.get("session"),
                    "sig": b.get("signal"),
                }
                for b in bar_slice
            ]

            px_digits = _price_digits(last_close, sym)
            intraday_window_ctx = None
            if intraday_stats:
                intraday_window_ctx = {
                    "high": round(intraday_stats["high"], px_digits),
                    "low": round(intraday_stats["low"], px_digits),
                    "avg_bar_range": round(intraday_stats["avg_bar_range"], px_digits),
                    "session_high": round(intraday_stats["session_high"], px_digits),
                    "session_low": round(intraday_stats["session_low"], px_digits),
                    "orb_15m_high": (
                        round(intraday_stats["orb_15m_high"], px_digits)
                        if intraday_stats.get("orb_15m_high") is not None
                        else None
                    ),
                    "orb_15m_low": (
                        round(intraday_stats["orb_15m_low"], px_digits)
                        if intraday_stats.get("orb_15m_low") is not None
                        else None
                    ),
                    "pm_high": (
                        round(intraday_stats["pm_high"], px_digits)
                        if intraday_stats.get("pm_high") is not None
                        else None
                    ),
                    "pm_low": (
                        round(intraday_stats["pm_low"], px_digits)
                        if intraday_stats.get("pm_low") is not None
                        else None
                    ),
                    "dist_vwap_pct": intraday_stats.get("dist_vwap_pct"),
                    "intraday_trend": intraday_stats.get("intraday_trend"),
                }

            context_doc = {
                "symbol": sym,
                "tf": norm_tf,
                "is_intraday": is_intraday,
                "extended_hours": bool(chart_payload.get("extended_hours")),
                "latest_session": bars[-1].get("session") if bars else None,
                "mode": norm_mode,
                "currency": "CNY" if is_cn else "USD",
                "last_close": last_close,
                "stage": meta.get("stage"),
                "zeno_score": meta.get("zeno_score"),
                "vwap": vwap_val,
                "pdh": pdh_val,
                "pdl": pdl_val,
                "intraday_window": intraday_window_ctx,
                "sr_ladder": sr_ladder,
                "options_wall": options_wall if (options_wall and options_wall.get("has_options")) else None,
                "ai_prediction_5y": ai_prediction if (ai_prediction and ai_prediction.get("covered")) else None,
                "macro_broad_selloff": broad_selloff,
                "macro_risk_locked": macro_risk_locked,
                "detected_fvg_zones": structures.get("fvgs"),
                "detected_liquidity_lines": structures.get("liquidity_lines"),
                "recent_bars": recent_bars,
            }

            intraday_rule = (
                f"4) 当前是 {norm_tf} 分时短线图（is_intraday=true）：必须综合近 60 根分时结构、intraday_window（session_high/low、orb_15m_high/low、pm_high/low、dist_vwap_pct、intraday_trend）、分时未补 FVG、VWAP、PDH/PDL；1m/5m 图表 zones 最多标出上下各 1 个（合计 <= 2 个），liquidity_lines 标出未被击穿的显著波段高/低点（BSL/SSL）；"
                "若放量强于大盘（intraday_trend=\"strong_bull\" 且站稳 VWAP 之上），禁止因日线 macro_risk_locked 强行给逆势空单，应顺势低吸或提示回踩接多+紧止损；"
                "严格以 last_close 为现价锚点：做多止损必须 < last_close，做空止损必须 > last_close，严禁画出已被现价击穿的失效止损，并优先给出 R:R >= 1.5（推荐 >= 1.8）计划。"
                if is_intraday
                else "4) start_time 请尽量直接填写 recent_bars 中的 t 值（字符串）；并严格以 last_close 为现价锚点：做多止损必须 < last_close，做空止损必须 > last_close，优先给出 R:R >= 1.5 的交易计划。"
            )
            system_prompt = (
                "你是 ZenoView（芝诺视界）的量化图表分析副驾驶。严禁编造不存在的点位或指标！\n"
                "你必须严格基于输入 JSON 中的真实 K 线、EMA 均线、撑压天梯(sr_ladder)、未回补 FVG(detected_fvg_zones)、"
                "流动性线(detected_liquidity_lines)、VWAP/PDH/PDL、期权墙和宏观风险状态，返回合法 JSON（不要 markdown 代码块），schema 如下：\n"
                "{\n"
                '  "bias": "bullish" | "bearish" | "neutral",\n'
                '  "headline": "不超过28字的一针见血结论",\n'
                '  "analysis": "80-200字大白话结构复盘（点明阶段、当前周期结构、撑压/VWAP或期权墙约束）",\n'
                '  "key_points": ["要点1", "要点2", "要点3"],\n'
                '  "risk_warning": "清晰的风控止损或大盘环境提示",\n'
                '  "trade_plan": {"side": "long"|"short", "entry": 0, "stop": 0, "target": 0, "label": "简短计划名"},\n'
                '  "zones": [{"kind": "bullish_fvg"|"bearish_fvg"|"support"|"resistance", "label": "简短标签", "top": 0, "bottom": 0, "start_time": "可选，严格匹配recent_bars中的t"}],\n'
                '  "liquidity_lines": [{"kind": "buyside_liquidity"|"sellside_liquidity", "label": "BSL/SSL标签", "price": 0}],\n'
                '  "projected_path": [{"bar_offset": 0, "price": 0}, {"bar_offset": 4, "price": 0}, {"bar_offset": 10, "price": 0}]\n'
                "}\n"
                "规则：1) long 必须 target > entry > stop，short 必须 target < entry < stop，R:R >= 1.5（推荐 >= 1.8），且 bias、trade_plan.side 与 projected_path 终点方向必须完全一致；"
                "2) 优先引用 detected_fvg_zones、detected_liquidity_lines 及有效近距撑压；"
                "3) 若 macro_risk_locked=true，通常禁止喊激进抄底、bias 不得为 bullish；但分时强势领涨股（intraday_trend=\"strong_bull\"）例外，只需警示大盘防守与紧止损；"
                f"{intraday_rule}"
                "\n5) headline、analysis、key_points 与 risk_warning 必须使用自然中文交易术语，严禁照抄输入 JSON 的内部英文字段名或枚举值（如 intraday_trend、strong_bear、strong_bull、session_low、session_high、dist_vwap_pct、BEAR_DEFENSE、macro_risk_locked、orb_15m 等），应译为「分时强空头/强势领涨/盘中低点/盘中高点/偏离VWAP/大盘防守体制/开盘15分钟区间」等自然表达；常用交易缩写如 VWAP、FVG、BSL、SSL、PDH、PDL、Put墙/Call墙可保留。"
            )
            task_hint = clean_prompt or {
                "trade_plan": f"请结合当前 {norm_tf} 周期结构、关键位与 FVG 缺口，给出清晰的交易计划框（入场/止损/目标）及预期路径。",
                "risk_check": "请重点评估当前位置追高/抄底风险、乖离与大盘环境是否适合开仓。",
                "fvg_liquidity": f"请重点标出当前 {norm_tf} 周期核心未回补 FVG 缺口与上方/下方流动性扫损位，并给出防守方案。",
            }.get(norm_mode, "请分析结构并画图。")

            user_msg = f"任务要求：{task_hint}\n\n标的完整量化上下文：\n{json.dumps(context_doc, ensure_ascii=False, separators=(',', ':'))}"

            if using_byok:
                ok, parsed_raw, used_model, err = self._call_byok_json(
                    provider=byok_provider,
                    api_key=byok_api_key,
                    model=byok_model,
                    target_url=byok_target_url,
                    system_prompt=system_prompt,
                    user_prompt=user_msg,
                )
                if not ok:
                    if err == "byok_auth_failed":
                        return 401, {
                            "error": "byok_auth_failed",
                            "message": "你配置的 API Key 鉴权失败，请检查 Key、模型名或余额",
                            "remaining_quota": 999,
                        }
                    return 502, {
                        "error": "byok_upstream_error",
                        "message": f"你接入的模型响应异常（{err}），请检查模型名、额度或接口地址后重试",
                        "remaining_quota": 999,
                    }
            else:
                ok, parsed_raw, used_model, err = self._call_deepseek_json(
                    api_key=api_key,
                    model=model_name,
                    system_prompt=system_prompt,
                    user_prompt=user_msg,
                )
                if not ok:
                    self._refund_quota(user_id, user_email)
                    return 502, {
                        "error": "deepseek_upstream_error",
                        "message": f"DeepSeek 响应异常（{err}），未扣减今日额度，请稍后重试",
                        "remaining_quota": self.get_remaining_quota(user_id, user_email),
                    }

            clean_result = sanitize_copilot_output(
                raw_obj=parsed_raw,
                symbol=sym,
                last_close=last_close,
                sr_ladder=sr_ladder,
                detected_structures=structures,
                macro_risk_locked=macro_risk_locked,
                bars=bars,
                tf=norm_tf,
                intraday_trend=(intraday_stats or {}).get("intraday_trend"),
            )
            response_doc = {
                "symbol": sym,
                "tf": norm_tf,
                "mode": norm_mode,
                "provider": used_model,
                "cached": False,
                "remaining_quota": remaining_after,
                "daily_limit": eff_daily_limit,
                "unlimited": is_unlimited,
                "using_byok": using_byok,
                "macro_risk_locked": macro_risk_locked,
                **clean_result,
            }

            if not using_byok:
                with self._cache_lock:
                    if len(self._cache) >= 120:
                        oldest_key = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
                        self._cache.pop(oldest_key, None)
                    self._cache[cache_key] = (time.time(), dict(response_doc))

            return 200, response_doc
        finally:
            self._sem.release()
