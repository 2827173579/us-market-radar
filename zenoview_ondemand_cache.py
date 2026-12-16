# -*- coding: utf-8 -*-
"""
ZenoView v2 1GB VPS 按需缓存引擎 (zenoview_ondemand_cache.py)

6 层 1G 内存与防并发保命护栏：
1. 严格 Ticker 正则校验 + tf 白名单 (`1d | 1w | 4h | 65m | 15m | 5m | 1m`)，非法请求毫秒级返回 400；
2. 严禁 HTTP 请求触发全市场扫描（仅支持单票按需）；
3. 30 分钟磁盘缓存先读盘，命中直接返回原始 JSON 字节流（零 DataFrame 反序列化内存开销）；
4. 单飞去重（Singleflight）+ 全局并发信号量 Semaphore(2)，满载直接返回 503；
5. 外部抓取严格超时保护（默认 8s），防止上游阻塞 8789 其他静态/实时只读路由；
6. 磁盘与内存双 LRU 上限（默认最多 300 个文件 / 50 MB，自动淘汰最旧缓存）+ 显式 gc.collect()。
"""

from __future__ import annotations

import gc
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    import pandas as pd

from zenoview_tradfi_quotes import (
    build_merged_live_quotes_v2,
    fetch_tradfi_book_tickers,
    fetch_tradfi_symbol_map,
)

VALID_TICKER_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")
VALID_TIMEFRAMES = frozenset({"1d", "1w", "4h", "65m", "60m", "15m", "5m", "1m"})
CN_CODE_RE = re.compile(r"^(?:(SH|SZ|BJ))?(\d{6})(?:\.(SS|SZ|BJ))?$")
_CN_ETF_PREFIXES = ("51", "56", "58", "15", "16", "18", "50", "52")
CRYPTO_CANON_RE = re.compile(r"^([A-Z0-9]{2,14})-USD$")
CRYPTO_USDT_RE = re.compile(r"^([A-Z0-9]{2,14})USDT$")
CRYPTO_SLASH_RE = re.compile(r"^([A-Z0-9]{2,14})/(?:USDT|USD)$")
_CRYPTO_RESERVED_TRADFI = frozenset({"SAMSUNG", "SKHYNIX"})
BINANCE_US_TRADFI_PERPS = frozenset({
    "AAPL", "AMD", "AMZN", "ARM", "AVGO", "BABA", "COIN", "CRCL",
    "GOOGL", "HOOD", "INTC", "META", "MRVL", "MSFT", "MSTR", "MU",
    "NFLX", "NVDA", "ORCL", "PLTR", "QQQ", "SMCI", "SNDK", "SOXL",
    "SOXS", "SPY", "TSLA", "TSM",
})


def _is_us_rth_now_et(now_utc: Optional[float] = None) -> bool:
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    dt = (
        datetime.fromtimestamp(float(now_utc), tz=timezone.utc)
        if now_utc is not None
        else datetime.now(timezone.utc)
    ).astimezone(ZoneInfo("America/New_York"))
    if dt.weekday() >= 5:
        return False
    hhmm = dt.hour * 100 + dt.minute
    return 930 <= hhmm <= 1605


def _is_us_overnight_now_et(now_utc: Optional[float] = None) -> bool:
    """
    严格判断当前是否处于美股夜盘（20:00–04:00 ET）或周末。
    美股盘前（04:00–09:30 ET）、正盘（09:30–16:00 ET）、盘后（16:00–20:00 ET）
    均返回 False，确保优先使用美股官方盘前/正盘/盘后实时行情，绝不被币安永续误覆盖。
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    dt = (
        datetime.fromtimestamp(float(now_utc), tz=timezone.utc)
        if now_utc is not None
        else datetime.now(timezone.utc)
    ).astimezone(ZoneInfo("America/New_York"))
    if dt.weekday() >= 5:
        return True
    hhmm = dt.hour * 100 + dt.minute
    return hhmm < 400 or hhmm >= 2000


def _fetch_binance_fapi_ticker_quote(sym: str, timeout: float = 3.5) -> Optional[Dict[str, Any]]:
    """拉取币安 24H 永续实时最新价（适用于 SKHYNIX/SAMSUNG 及美股 28 只 TradFi 永续夜盘实时报价）。"""
    import urllib.request

    sym_u = str(sym or "").strip().upper()
    if sym_u not in BINANCE_US_TRADFI_PERPS and sym_u not in _CRYPTO_RESERVED_TRADFI:
        return None
    bsym = f"{sym_u}USDT"
    url = f"https://fapi.binance.com/fapi/v1/ticker/24hr?symbol={bsym}"
    req = urllib.request.Request(url, headers={"User-Agent": "ZenoView/3.4", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
        last_px = float(doc.get("lastPrice") or 0.0)
        chg_pct = float(doc.get("priceChangePercent") or 0.0)
        if not (math.isfinite(last_px) and last_px > 0):
            return None
        return {
            "symbol": sym_u,
            "p": round(last_px, 3 if last_px < 10 else 2),
            "c": round(chg_pct, 2),
            "source": "binance_24h_perp",
            "session": "OVERNIGHT",
            "realtime": True,
            "ts": int(time.time()),
        }
    except Exception:
        return None


def _stitch_binance_overnight_bars(
    payload: Dict[str, Any],
    sym: str,
    tf: str,
    daily_sr: Optional[Dict[str, Any]] = None,
    timeout: float = 4.5,
) -> Dict[str, Any]:
    """
    美股非正盘时段（含夜盘 20:00–04:00 ET 及周末）为支持币安 TradFi 24H 永续的标的
    无缝续接实时币安永续 K 线，消除夜盘停在收盘快照的割裂感，并重算当周期撑压天梯。
    """
    sym_u = str(sym or "").strip().upper()
    if sym_u not in BINANCE_US_TRADFI_PERPS or tf not in ("1m", "5m", "15m", "65m", "4h"):
        return payload
    if not _is_us_overnight_now_et():
        return payload
    if not isinstance(payload, dict):
        return payload
    bars = payload.get("bars")
    if not isinstance(bars, list):
        return payload

    import urllib.request
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    import pandas as pd

    iv_map = {"1m": ("1m", 120), "5m": ("5m", 120), "15m": ("15m", 120), "65m": ("1h", 96), "4h": ("4h", 60)}
    iv, lim = iv_map.get(tf, ("15m", 120))
    url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym_u}USDT&interval={iv}&limit={lim}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ZenoView/3.4", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        if not isinstance(rows, list) or not rows:
            return payload
    except Exception:
        return payload

    et_tz = ZoneInfo("America/New_York")
    last_bar_time = str(bars[-1].get("time") or "") if bars else ""
    digits = 3 if (bars and float(bars[-1].get("close") or 100.0) < 10.0) else 2

    added = 0
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            dt_et = datetime.fromtimestamp(int(row[0]) / 1000.0, tz=timezone.utc).astimezone(et_tz)
            t_str = dt_et.strftime("%Y-%m-%dT%H:%M:%S")
            if last_bar_time and t_str < last_bar_time:
                continue
            o_v, h_v, l_v, c_v, v_v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5] or 0.0)
            if c_v <= 0:
                continue
            new_bar = {
                "time": t_str,
                "open": round(o_v, digits),
                "high": round(h_v, digits),
                "low": round(l_v, digits),
                "close": round(c_v, digits),
                "volume": round(max(0.0, v_v), 2),
                "dollar_vol": round(max(0.0, v_v) * c_v, 2),
                "vol_color": "NEUTRAL",
                "session": "OVERNIGHT",
                "signal": None,
                "pocket_pivot": False,
                "triple_green": False,
            }
            if bars and str(bars[-1].get("time") or "") == t_str:
                bars[-1] = new_bar
            else:
                bars.append(new_bar)
                added += 1
        except Exception:
            continue

    if added > 0 or (bars and bars[-1].get("session") == "OVERNIGHT"):
        if len(bars) > 360:
            del bars[:-360]
        payload["live_feed"] = {
            "source": "binance_24h_perp",
            "overnight_bars": added,
            "realtime": True,
        }
        try:
            tail_df = pd.DataFrame(
                [
                    {
                        "open": float(b["open"]),
                        "high": float(b["high"]),
                        "low": float(b["low"]),
                        "close": float(b["close"]),
                        "volume": float(b.get("volume") or 0.0),
                    }
                    for b in bars[-180:]
                ]
            )
            new_sr = _compute_intraday_sr_ladder(tail_df, sym_u, tf, digits=digits, fallback_sr=payload.get("sr_ladder"))
            if new_sr is not None:
                payload["sr_ladder"] = new_sr
            _attach_sr_confluence(payload, daily_sr)
        except Exception:
            pass
    return payload
_CRYPTO_BLOCKED_BASES = frozenset({"USD", "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USDP"})
BINANCE_SPOT_BASES: Tuple[str, ...] = (
    "https://api.binance.com",
    "https://data-api.binance.vision",
)
CRYPTO_DISPLAY_NAMES: Dict[str, str] = {
    "BTC-USD": "比特币 (BTC)",
    "ETH-USD": "以太坊 (ETH)",
    "BNB-USD": "币安币 (BNB)",
    "SOL-USD": "索拉纳 (SOL)",
    "ZEC-USD": "大零币 (ZEC)",
    "XRP-USD": "瑞波币 (XRP)",
    "DOGE-USD": "狗狗币 (DOGE)",
    "SUI-USD": "Sui (SUI)",
    "LINK-USD": "Chainlink (LINK)",
    "AVAX-USD": "雪崩 (AVAX)",
    "ADA-USD": "艾达币 (ADA)",
    "LTC-USD": "莱特币 (LTC)",
    "AAVE-USD": "Aave (AAVE)",
    "UNI-USD": "Uniswap (UNI)",
    "TON-USD": "Toncoin (TON)",
    "DOT-USD": "Polkadot (DOT)",
    "NEAR-USD": "Near (NEAR)",
    "ARB-USD": "Arbitrum (ARB)",
    "OP-USD": "Optimism (OP)",
    "APT-USD": "Aptos (APT)",
}

APAC_WHITELIST_ORDER: Tuple[str, ...] = (
    "SAMSUNG",
    "SKHYNIX",
    "^KS11",
    "^N225",
    "^TWII",
    "^HSI",
    "HSTECH",
    "000688",
    "399006",
    "512530",
    "512880",
    "512800",
    "512690",
    "159530",
    "159995",
    "159562",
    "588200",
    "515880",
    "588170",
)

APAC_WHITELIST_SPECS: Dict[str, Dict[str, Any]] = {
    "SAMSUNG": {"symbol": "SAMSUNG", "name": "三星电子", "market": "KR_PERP", "region": "KR", "category": "韩国芯片 · 24H永续", "currency": "USD", "decimals": 2, "session_label": "币安 24H 永续 · 韩盘 09:00–15:30 KST", "binance_symbol": "SAMSUNGUSDT", "krx_yf_symbol": "005930.KS"},
    "SKHYNIX": {"symbol": "SKHYNIX", "name": "SK海力士", "market": "KR_PERP", "region": "KR", "category": "韩国芯片 · 24H永续", "currency": "USD", "decimals": 2, "session_label": "币安 24H 永续 · 韩盘 09:00–15:30 KST", "binance_symbol": "SKHYNIXUSDT", "krx_yf_symbol": "000660.KS"},
    "^KS11": {"symbol": "^KS11", "name": "韩国综指", "market": "APAC_INDEX", "region": "KR", "category": "亚太指数", "currency": "PT", "decimals": 2, "session_label": "韩国交易所 09:00–15:30 KST"},
    "^N225": {"symbol": "^N225", "name": "日经225", "market": "APAC_INDEX", "region": "JP", "category": "亚太指数", "currency": "PT", "decimals": 2, "session_label": "日股交易时段 09:00–15:30 JST"},
    "^TWII": {"symbol": "^TWII", "name": "台湾加权", "market": "APAC_INDEX", "region": "TW", "category": "亚太指数", "currency": "PT", "decimals": 2, "session_label": "台股交易时段 09:00–13:30 TST"},
    "^HSI": {"symbol": "^HSI", "name": "恒生指数", "market": "APAC_INDEX", "region": "HK", "category": "亚太指数", "currency": "PT", "decimals": 2, "session_label": "港股交易时段 09:30–16:00 HKT"},
    "HSTECH": {"symbol": "HSTECH", "name": "恒生科技", "market": "APAC_INDEX", "region": "HK", "category": "亚太指数", "currency": "PT", "decimals": 2, "session_label": "港股交易时段 09:30–16:00 HKT"},
    "000688": {"symbol": "000688", "name": "科创50", "market": "APAC_INDEX", "region": "CN", "category": "亚太指数", "currency": "PT", "decimals": 2, "session_label": "A股交易时段 09:30–15:00 CST"},
    "399006": {"symbol": "399006", "name": "创业板指", "market": "APAC_INDEX", "region": "CN", "category": "亚太指数", "currency": "PT", "decimals": 2, "session_label": "A股交易时段 09:30–15:00 CST"},
    "512530": {"symbol": "512530", "name": "沪深300红利ETF", "market": "CN_ETF", "region": "CN", "category": "A股红利", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "512880": {"symbol": "512880", "name": "证券ETF国泰", "market": "CN_ETF", "region": "CN", "category": "A股金融", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "512800": {"symbol": "512800", "name": "银行ETF华宝", "market": "CN_ETF", "region": "CN", "category": "A股金融", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "512690": {"symbol": "512690", "name": "酒ETF", "market": "CN_ETF", "region": "CN", "category": "A股消费", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "159530": {"symbol": "159530", "name": "机器人ETF易方达", "market": "CN_ETF", "region": "CN", "category": "A股科技", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "159995": {"symbol": "159995", "name": "芯片ETF华夏", "market": "CN_ETF", "region": "CN", "category": "A股芯片", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "159562": {"symbol": "159562", "name": "黄金股ETF华夏", "market": "CN_ETF", "region": "CN", "category": "A股贵金属", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "588200": {"symbol": "588200", "name": "科创芯片ETF嘉实", "market": "CN_ETF", "region": "CN", "category": "A股芯片", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "515880": {"symbol": "515880", "name": "通信ETF国泰", "market": "CN_ETF", "region": "CN", "category": "A股通信", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
    "588170": {"symbol": "588170", "name": "科创半导体ETF华夏", "market": "CN_ETF", "region": "CN", "category": "A股芯片", "currency": "CNY", "decimals": 3, "session_label": "A股交易时段 09:30–15:00 CST"},
}

DEFAULT_OPTIONS_TTL_SEC = 1800.0   # 30 分钟（仅有效期权墙）
DEFAULT_OPTIONS_NO_OPT_TTL_SEC = 300.0  # 5 分钟（确认无期权链）
DEFAULT_OPTIONS_ERROR_TTL_SEC = 45.0    # 45 秒（异常瞬时错误防刷）
DEFAULT_CHART_1D_TTL_SEC = 1800.0  # 30 分钟
DEFAULT_CHART_INTRA_TTL_SEC = 300.0  # 5 分钟（向后兼容默认）
DEFAULT_CHART_TTL_BY_TF: Dict[str, float] = {
    "1d": 1800.0,   # 30 分钟
    "1w": 1800.0,   # 30 分钟
    "4h": 1200.0,   # 20 分钟
    "65m": 600.0,   # 10 分钟
    "60m": 600.0,   # 10 分钟
    "15m": 480.0,   # 8 分钟
    "5m": 300.0,    # 5 分钟
    "1m": 240.0,    # 4 分钟
}
DEFAULT_QUOTE_TTL_SEC = 60.0
DEFAULT_LIVE_V2_TTL_SEC = 15.0

DEFAULT_MAX_CONCURRENT_FETCH = 2
DEFAULT_SEMAPHORE_WAIT_SEC = 4.0
DEFAULT_FETCH_TIMEOUT_SEC = 12.0
DEFAULT_MAX_CACHE_FILES = 300
DEFAULT_MAX_CACHE_BYTES = 50 * 1024 * 1024

_SPY_CACHE_LOCK = threading.Lock()
_SPY_CACHE: Dict[str, Any] = {"ts": 0.0, "series": None}
_HS300_CACHE_LOCK = threading.Lock()
_HS300_CACHE: Dict[str, Any] = {"ts": 0.0, "series": None}
_BTC_CACHE_LOCK = threading.Lock()
_BTC_CACHE: Dict[str, Any] = {"ts": 0.0, "series": None}
_CN_NAME_LOCK = threading.Lock()
_CN_NAME_CACHE: Dict[str, str] = {}
_CN_QUOTES_MEM_LOCK = threading.Lock()
_CN_QUOTES_MEM: Dict[str, Dict[str, Any]] = {}


def _options_payload_ttl(
    body: bytes,
    full_ttl: float,
    no_opt_ttl: float = DEFAULT_OPTIONS_NO_OPT_TTL_SEC,
    err_ttl: float = DEFAULT_OPTIONS_ERROR_TTL_SEC,
) -> float:
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        return 0.0
    if not isinstance(obj, dict):
        return 0.0
    if obj.get("has_options") is True and (obj.get("call_wall") is not None or obj.get("put_wall") is not None):
        return float(full_ttl)
    if obj.get("status") == "no_options" and not obj.get("retryable"):
        return float(min(full_ttl, no_opt_ttl))
    if obj.get("status") == "error" or obj.get("retryable") is True:
        return float(min(full_ttl, err_ttl))
    # 兼容清理旧版无 status 字段的假空 {"has_options": false} 污染缓存
    return 0.0


def is_cn_etf_code(code_or_sym: str) -> bool:
    m = CN_CODE_RE.match(str(code_or_sym or "").strip().upper())
    if not m:
        return False
    code6 = m.group(2)
    if code6 in ("000300", "000001", "000688", "399001", "399006"):
        return False
    return code6.startswith(_CN_ETF_PREFIXES)


def normalize_cn_symbol(raw_symbol: str) -> Optional[str]:
    s = str(raw_symbol or "").strip().upper()
    m = CN_CODE_RE.match(s)
    if not m:
        return None
    prefix, code6, suffix = m.group(1), m.group(2), m.group(3)
    if suffix:
        return f"{code6}.{suffix}"
    if prefix == "SH":
        return f"{code6}.SS"
    if prefix in ("SZ", "BJ"):
        return f"{code6}.{prefix}"
    if code6.startswith(("600", "601", "603", "605", "688", "689", "50", "51", "52", "56", "58")):
        return f"{code6}.SS"
    if code6.startswith(("000", "001", "002", "003", "300", "301", "159", "16", "18")):
        return f"{code6}.SZ"
    if code6.startswith(("43", "83", "87", "920")):
        return f"{code6}.BJ"
    return None


def is_cn_symbol(raw_symbol: str) -> bool:
    s = str(raw_symbol or "").strip().upper()
    return bool(re.match(r"^\d{6}\.(SS|SZ|BJ)$", s))


def cn_to_tencent_symbol(cn_sym: str) -> Optional[str]:
    norm = normalize_cn_symbol(cn_sym)
    if not norm:
        return None
    code6, suffix = norm.split(".", 1)
    prefix = "sh" if suffix == "SS" else ("sz" if suffix == "SZ" else "bj")
    return f"{prefix}{code6}"


def _remember_cn_name(cn_sym: str, name: Optional[str]) -> None:
    if name and str(name).strip():
        with _CN_NAME_LOCK:
            _CN_NAME_CACHE[cn_sym] = str(name).strip()
            if len(_CN_NAME_CACHE) > 2000:
                _CN_NAME_CACHE.pop(next(iter(_CN_NAME_CACHE)), None)


def _get_cn_display_name(cn_sym: str) -> str:
    with _CN_NAME_LOCK:
        return _CN_NAME_CACHE.get(cn_sym, cn_sym)


def normalize_crypto_symbol(raw_symbol: str) -> Optional[str]:
    s = str(raw_symbol or "").strip().upper()
    if not s or ".." in s or "\\" in s:
        return None
    for pat in (CRYPTO_CANON_RE, CRYPTO_USDT_RE, CRYPTO_SLASH_RE):
        m = pat.match(s)
        if m:
            base = m.group(1)
            if base in _CRYPTO_RESERVED_TRADFI or base in _CRYPTO_BLOCKED_BASES:
                return None
            return f"{base}-USD"
    return None


def is_crypto_symbol(raw_symbol: str) -> bool:
    return bool(CRYPTO_CANON_RE.match(str(raw_symbol or "").strip().upper()))


def crypto_to_binance_pair(sym: str) -> Optional[str]:
    canon = normalize_crypto_symbol(sym)
    if not canon:
        return None
    return f"{canon.split('-', 1)[0]}USDT"


def _crypto_decimals_for_price(price: Any) -> int:
    try:
        fv = abs(float(price))
    except Exception:
        return 2
    if not math.isfinite(fv) or fv <= 0:
        return 2
    if fv < 1.0:
        return 4
    if fv < 10.0:
        return 3
    return 2


def validate_symbol(raw_symbol: str) -> Optional[str]:
    sym = str(raw_symbol or "").strip().upper()
    if not sym or ".." in sym or "\\" in sym:
        return None
    crypto_sym = normalize_crypto_symbol(sym)
    if "/" in sym:
        return crypto_sym
    if sym in APAC_WHITELIST_SPECS:
        return sym
    cn_sym = normalize_cn_symbol(sym)
    if cn_sym:
        return cn_sym
    if crypto_sym:
        return crypto_sym
    if not VALID_TICKER_RE.match(sym):
        return None
    return sym


def is_apac_symbol(raw_symbol: str) -> bool:
    sym = str(raw_symbol or "").strip().upper()
    return sym in APAC_WHITELIST_SPECS


APAC_TENCENT_DAILY_MAP: Dict[str, str] = {
    "HSTECH": "hkHSTECH",
    "000688": "sh000688",
    "399006": "sz399006",
}


def _fetch_tencent_daily_df(qt_sym: str, limit: int = 320, timeout: float = 6.0) -> "pd.DataFrame":
    """拉取港/A 指数近 1 年+ 前复权日 K（Tencent fqkline 列顺序: date, open, close, high, low, vol）。"""
    import urllib.request
    import pandas as pd

    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={qt_sym},day,,,{int(limit)},qfq"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        raw = resp.read().decode("utf-8")
    doc = json.loads(raw)
    node = ((doc or {}).get("data") or {}).get(qt_sym) or {}
    rows = node.get("qfqday") or node.get("day") or []
    parsed = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        dt_str = str(row[0])[:10]
        try:
            o_v = float(row[1])
            c_v = float(row[2])
            h_v = float(row[3])
            l_v = float(row[4])
            v_v = float(row[5] or 0.0)
            if c_v <= 0:
                continue
            parsed.append((pd.Timestamp(dt_str), o_v, h_v, l_v, c_v, max(0.0, v_v)))
        except Exception:
            continue
    if not parsed:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed],
        index=pd.DatetimeIndex([dt for dt, *_ in parsed]),
    )
    return df.sort_index()


def is_cn_market_open_cst(now_utc: Optional[float] = None) -> bool:
    """
    严格 A 股交易时段检测（Asia/Shanghai 周一至周五）：
    早盘 09:15–11:32 CST / 午盘 12:58–15:10 CST。
    其余时段及周末全部严格休眠，零外部实时行情请求。
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    dt = (
        datetime.fromtimestamp(float(now_utc), tz=timezone.utc)
        if now_utc is not None
        else datetime.now(timezone.utc)
    ).astimezone(ZoneInfo("Asia/Shanghai"))
    if dt.weekday() >= 5:
        return False
    hhmm = dt.hour * 100 + dt.minute
    return (915 <= hhmm <= 1132) or (1258 <= hhmm <= 1510)


def _fetch_cn_tencent_daily_df(cn_sym: str, limit: int = 380, timeout: float = 6.0) -> Tuple["pd.DataFrame", Optional[str]]:
    """拉取腾讯财经 A 股/ETF 前复权日 K（volume 单位为手 -> 乘以 100 折算为股，保障美元/人民币成交额口径准确）。"""
    import urllib.request
    import pandas as pd

    tc_sym = cn_to_tencent_symbol(cn_sym)
    if not tc_sym:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"]), None
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tc_sym},day,,,{int(limit)},qfq"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    doc = json.loads(raw)
    node = ((doc or {}).get("data") or {}).get(tc_sym) or {}
    dn: Optional[str] = None
    qt_map = node.get("qt")
    if isinstance(qt_map, dict) and isinstance(qt_map.get(tc_sym), list) and len(qt_map[tc_sym]) > 1:
        dn_raw = str(qt_map[tc_sym][1] or "").strip()
        if dn_raw:
            dn = dn_raw
            _remember_cn_name(cn_sym, dn_raw)
    rows = node.get("qfqday") or node.get("day") or []
    parsed = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        dt_str = str(row[0])[:10]
        try:
            o_v = float(row[1])
            c_v = float(row[2])
            h_v = float(row[3])
            l_v = float(row[4])
            vol_lots = float(row[5] or 0.0)
            if min(o_v, h_v, l_v, c_v) <= 0:
                continue
            parsed.append((pd.Timestamp(dt_str), o_v, max(h_v, o_v, c_v), min(l_v, o_v, c_v), c_v, max(0.0, vol_lots * 100.0)))
        except Exception:
            continue
    if not parsed:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"]), dn
    if (
        is_cn_etf_code(cn_sym)
        and isinstance(qt_map, dict)
        and isinstance(qt_map.get(tc_sym), list)
        and len(qt_map[tc_sym]) > 34
    ):
        qt_arr = qt_map[tc_sym]
        qt_dt_raw = str(qt_arr[30] or "")[:8]
        last_ts, last_o, last_h, last_l, last_c, last_v = parsed[-1]
        if len(qt_dt_raw) == 8 and last_ts.strftime("%Y%m%d") == qt_dt_raw:
            try:
                qt_c = float(qt_arr[3] or 0.0)
                qt_o = float(qt_arr[5] or 0.0)
                qt_h = float(qt_arr[33] or 0.0)
                qt_l = float(qt_arr[34] or 0.0)
                if min(qt_o, qt_h, qt_l, qt_c) > 0 and abs(qt_c - last_c) / max(last_c, 1e-6) < 0.05:
                    parsed[-1] = (last_ts, qt_o, max(qt_h, qt_o, qt_c), min(qt_l, qt_o, qt_c), qt_c, last_v)
            except Exception:
                pass
    df = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed],
        index=pd.DatetimeIndex([dt for dt, *_ in parsed]),
    )
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df, dn


def _fetch_cn_tencent_mkline_df(cn_sym: str, tf: str, timeout: float = 6.0) -> "pd.DataFrame":
    """拉取腾讯 A 股分时 K 线（m5/m15/m60），执行午休过滤与集合竞价异常量柱平滑。"""
    import urllib.request
    import pandas as pd

    tc_sym = cn_to_tencent_symbol(cn_sym)
    if not tc_sym:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    tc_iv = "m60" if tf in ("60m", "65m", "4h") else ("m15" if tf == "15m" else "m5")
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={tc_sym},{tc_iv},,240"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    doc = json.loads(raw)
    node = ((doc or {}).get("data") or {}).get(tc_sym) or {}
    qt_map = node.get("qt")
    if isinstance(qt_map, dict) and isinstance(qt_map.get(tc_sym), list) and len(qt_map[tc_sym]) > 1:
        _remember_cn_name(cn_sym, str(qt_map[tc_sym][1] or "").strip())
    rows = node.get(tc_iv) or []
    parsed = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        ts_raw = str(row[0]).strip()
        if len(ts_raw) != 12 or not ts_raw.isdigit():
            continue
        hhmm = int(ts_raw[8:12])
        # 午休过滤：保留 09:30–11:30 与 13:00–15:00 CST，剔除 11:31–12:59 占位断层
        if 1131 <= hhmm <= 1259:
            continue
        if hhmm < 930 or hhmm > 1505:
            continue
        try:
            dt = pd.Timestamp(f"{ts_raw[0:4]}-{ts_raw[4:6]}-{ts_raw[6:8]} {ts_raw[8:10]}:{ts_raw[10:12]}")
            o_v = float(row[1])
            c_v = float(row[2])
            h_v = float(row[3])
            l_v = float(row[4])
            vol_lots = float(row[5] or 0.0)
            if c_v <= 0:
                continue
            parsed.append((dt, o_v, max(h_v, o_v, c_v), min(l_v, o_v, c_v), c_v, max(0.0, vol_lots * 100.0)))
        except Exception:
            continue
    if not parsed:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed],
        index=pd.DatetimeIndex([dt for dt, *_ in parsed]),
    )
    df = df[~df.index.duplicated(keep="last")].sort_index()

    # 若请求 4H 周期，按上午盘 (<=12:00) / 下午盘 (>12:00) 聚合成两根清晰波段 K 线
    if tf == "4h" and len(df) > 0:
        session_keys = [
            f"{ts.strftime('%Y-%m-%d')} {'09:30' if ts.hour < 12 else '13:00'}"
            for ts in df.index
        ]
        df = df.copy()
        df["_skey"] = session_keys
        agg = (
            df.groupby("_skey", sort=True)
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        )
        agg.index = pd.DatetimeIndex([pd.Timestamp(k) for k in agg.index])
        df = agg.sort_index()
    return df


def _clean_cn_intraday_auction_volumes(df: "pd.DataFrame") -> "pd.DataFrame":
    """平滑开收盘集合竞价异常量柱（若 09:30~09:35 或 14:55~15:00 量 > 8x 常规段中位量，则封顶为 3x 中位量防压扁柱图）。"""
    if df is None or len(df) == 0:
        return df
    out = df.copy()
    is_reg = [
        not ((930 <= (idx.hour * 100 + idx.minute) <= 935) or (1455 <= (idx.hour * 100 + idx.minute) <= 1500))
        for idx in out.index
    ]
    reg_vols = out.loc[is_reg, "volume"]
    reg_vols = reg_vols[reg_vols > 0]
    pos_vols = reg_vols if len(reg_vols) >= 3 else out["volume"][out["volume"] > 0]
    if len(pos_vols) < 3:
        return out
    med_vol = float(pos_vols.median())
    if med_vol <= 0:
        return out
    cap = med_vol * 3.0
    thresh = med_vol * 8.0
    for idx in out.index:
        hhmm = idx.hour * 100 + idx.minute
        if (930 <= hhmm <= 935) or (1455 <= hhmm <= 1500):
            if float(out.at[idx, "volume"]) > thresh:
                out.at[idx, "volume"] = cap
    return out


def _build_cn_intraday_payload(
    cn_sym: str,
    tf: str,
    df: "pd.DataFrame",
    daily_sr: Optional[Dict[str, Any]],
    display_name: Optional[str] = None,
) -> Dict[str, Any]:
    import pandas as pd
    from zenoview_v2_engine import _clean_float, _normalize_ohlcv_df

    is_etf = is_cn_etf_code(cn_sym)
    digits = 3 if is_etf else 2
    norm = _normalize_ohlcv_df(df)
    norm = _clean_cn_intraday_auction_volumes(norm)
    tail = norm.iloc[-240:] if len(norm) > 0 else norm

    bars_out = []
    vwap_val: Optional[float] = None
    pdh_val: Optional[float] = None
    pdl_val: Optional[float] = None

    if len(tail) > 0:
        dates = pd.Series(tail.index.date, index=tail.index)
        last_day = dates.iloc[-1]
        today_df = tail[dates == last_day]
        prev_df = tail[dates < last_day]
        if len(prev_df) > 0:
            prev_day = pd.Series(prev_df.index.date, index=prev_df.index).iloc[-1]
            p_df = prev_df[pd.Series(prev_df.index.date, index=prev_df.index) == prev_day]
            pdh_val = _clean_float(p_df["high"].max(), digits)
            pdl_val = _clean_float(p_df["low"].min(), digits)
        if len(today_df) > 0:
            tp = (today_df["high"] + today_df["low"] + today_df["close"]) / 3.0
            v_sum = float(today_df["volume"].sum())
            if v_sum > 0:
                vwap_val = _clean_float((tp * today_df["volume"]).sum() / v_sum, digits)
        for dt, row in tail.iterrows():
            c_v = float(row["close"])
            v_v = float(row["volume"])
            bars_out.append({
                "time": dt.strftime("%Y-%m-%d %H:%M"),
                "open": _clean_float(row["open"], digits),
                "high": _clean_float(row["high"], digits),
                "low": _clean_float(row["low"], digits),
                "close": _clean_float(c_v, digits),
                "volume": int(round(v_v)),
                "dollar_vol": _clean_float(c_v * v_v, 0),
                "vol_color": "NEUTRAL",
                "signal": None,
                "pocket_pivot": False,
                "checkup": {"good": [], "bad": []},
            })

    d_name = str(display_name or _get_cn_display_name(cn_sym) or cn_sym)
    tf_sr = _compute_intraday_sr_ladder(tail if len(tail) >= 5 else norm, cn_sym, tf, digits=digits, fallback_sr=daily_sr)
    return {
        "symbol": cn_sym,
        "tf": tf,
        "signal_daily_only": True,
        "signal_notice": "A 股分时已剔除午休并平滑竞价脉冲；买卖信号请切回日K",
        "signals": [],
        "daily_checkup": [],
        "intraday_levels": {"vwap": vwap_val, "pdh": pdh_val, "pdl": pdl_val},
        "meta": {
            "name": d_name,
            "display_name": d_name,
            "currency": "CNY",
            "decimals": digits,
            "market": "CN",
            "is_etf": is_etf,
            "zeno_score": 50,
            "health": "WATCH",
            "stage": 1,
            "adr_20": 0.0,
            "rs_rating": 50,
        },
        "has_options": False,
        "options_wall": None,
        "sr_ladder": tf_sr,
        "bars": bars_out,
    }


def _fetch_tencent_cn_quotes_batch(cn_symbols: list[str], timeout: float = 4.0) -> Dict[str, Dict[str, Any]]:
    import urllib.request

    results: Dict[str, Dict[str, Any]] = {}
    pairs = []
    for sym in cn_symbols:
        norm = normalize_cn_symbol(sym)
        if not norm:
            continue
        tc = cn_to_tencent_symbol(norm)
        if tc:
            pairs.append((norm, tc))
    if not pairs:
        return results

    for i in range(0, len(pairs), 50):
        chunk = pairs[i : i + 50]
        q_str = ",".join(tc for _, tc in chunk)
        tc_to_norm = {tc: norm for norm, tc in chunk}
        url = f"https://qt.gtimg.cn/q={q_str}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            text = resp.read().decode("gbk", errors="ignore")
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("v_") or '="' not in line:
                continue
            head, body = line.split('="', 1)
            tc_key = head[2:].strip()
            norm = tc_to_norm.get(tc_key)
            if not norm:
                continue
            parts = body.rstrip('";').split("~")
            if len(parts) < 33:
                continue
            try:
                name = str(parts[1] or "").strip()
                price = float(parts[3] or 0.0)
                prev_close = float(parts[4] or 0.0)
                chg_pct = float(parts[32] or 0.0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            is_etf = is_cn_etf_code(norm)
            digits = 3 if is_etf else 2
            _remember_cn_name(norm, name)
            results[norm] = {
                "symbol": norm,
                "name": name or norm,
                "p": round(price, digits),
                "prev_close": round(prev_close, digits) if prev_close > 0 else None,
                "c": round(chg_pct, 2),
                "currency": "CNY",
                "decimals": digits,
                "is_etf": is_etf,
                "source": "TENCENT_QT",
                "ts": int(time.time()),
            }
    return results


def _merge_krx_backfill_df(perp_df: "pd.DataFrame", krx_raw_df: "pd.DataFrame") -> "pd.DataFrame":
    """
    将韩股本尊历史日 K 按合约上线首日汇率比值无缝拼接到币安永续上线之前；
    上线日起 100% 保留币安永续真实 OHLCV，绝不篡改永续现价。
    """
    import pandas as pd
    from zenoview_v2_engine import _normalize_ohlcv_df

    p_df = _normalize_ohlcv_df(perp_df)
    k_df = _normalize_ohlcv_df(krx_raw_df)
    if len(p_df) == 0 or len(k_df) == 0:
        return p_df if len(p_df) > 0 else k_df

    p_df = p_df.copy()
    k_df = k_df.copy()
    p_df.index = pd.DatetimeIndex(pd.to_datetime(p_df.index)).normalize()
    k_df.index = pd.DatetimeIndex(pd.to_datetime(k_df.index)).normalize()
    p_df = p_df[~p_df.index.duplicated(keep="last")].sort_index()
    k_df = k_df[~k_df.index.duplicated(keep="last")].sort_index()

    first_dt = p_df.index.min()
    before_k = k_df[k_df.index < first_dt]
    if len(before_k) == 0:
        return p_df

    if first_dt in k_df.index:
        krx_anchor_close = float(k_df.loc[first_dt, "close"])
    else:
        prior = k_df[k_df.index <= first_dt]
        krx_anchor_close = float(prior["close"].iloc[-1]) if len(prior) > 0 else float(k_df["close"].iloc[0])

    perp_anchor_close = float(p_df.loc[first_dt, "close"])
    if krx_anchor_close <= 0 or perp_anchor_close <= 0:
        return p_df

    price_scale = perp_anchor_close / krx_anchor_close
    p_vol_med = float(p_df["volume"].head(10).median() or 0.0)
    k_vol_med = float(before_k["volume"].tail(10).median() or 0.0)
    vol_scale = (p_vol_med / k_vol_med) if (p_vol_med > 0 and k_vol_med > 0) else 1.0

    scaled_pre = before_k.copy()
    for col in ("open", "high", "low", "close"):
        scaled_pre[col] = scaled_pre[col].astype(float) * price_scale
    scaled_pre["volume"] = scaled_pre["volume"].astype(float) * vol_scale

    merged = pd.concat([scaled_pre, p_df], axis=0)
    return merged[~merged.index.duplicated(keep="last")].sort_index()


def _backfill_kr_perp_from_krx(perp_df: "pd.DataFrame", krx_yf_sym: str, period: str = "2y") -> "pd.DataFrame":
    """安全拉取韩股本尊历史 K 线向前拼接，失败时原样回退币安永续数据。"""
    import yfinance as yf

    if perp_df is None or len(perp_df) == 0 or not krx_yf_sym:
        return perp_df
    try:
        krx_df = yf.download(krx_yf_sym, period=period, interval="1d", auto_adjust=False, progress=False, threads=False)
        return _merge_krx_backfill_df(perp_df, krx_df)
    except Exception:
        return perp_df


def _fetch_binance_perp_klines_df(binance_sym: str, tf: str, timeout: float = 6.0) -> "pd.DataFrame":
    """拉取币安 TradFi 美股/韩股 24H 永续合约 K 线（如 SAMSUNGUSDT / SKHYNIXUSDT，KST 时区对齐）。"""
    import urllib.request
    from zoneinfo import ZoneInfo
    import pandas as pd

    iv_map = {
        "1d": ("1d", 500),
        "1w": ("1w", 200),
        "4h": ("4h", 300),
        "65m": ("1h", 300),
        "15m": ("15m", 300),
        "5m": ("5m", 300),
        "1m": ("1m", 300),
    }
    iv, lim = iv_map.get(tf, ("1d", 300))
    url = f"https://fapi.binance.com/fapi/v1/klines?symbol={binance_sym}&interval={iv}&limit={lim}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    if not isinstance(raw, list) or not raw:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    kst = ZoneInfo("Asia/Seoul")
    parsed = []
    for row in raw:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            dt = pd.to_datetime(int(row[0]), unit="ms", utc=True).tz_convert(kst).tz_localize(None)
            o_v, h_v, l_v, c_v, v_v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5] or 0.0)
            if c_v <= 0:
                continue
            parsed.append((dt, o_v, h_v, l_v, c_v, max(0.0, v_v)))
        except Exception:
            continue
    if not parsed:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed],
        index=pd.DatetimeIndex([dt for dt, *_ in parsed]),
    )
    return df.sort_index()


def is_cn_market_open_cst(now_utc: Optional[float] = None) -> bool:
    """
    严格 A 股交易时段检测（Asia/Shanghai 周一至周五）：
    早盘 09:15–11:32 CST / 午盘 12:58–15:10 CST。
    其余时段及周末全部严格休眠，零外部实时行情请求。
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    dt = (
        datetime.fromtimestamp(float(now_utc), tz=timezone.utc)
        if now_utc is not None
        else datetime.now(timezone.utc)
    ).astimezone(ZoneInfo("Asia/Shanghai"))
    if dt.weekday() >= 5:
        return False
    hhmm = dt.hour * 100 + dt.minute
    return (915 <= hhmm <= 1132) or (1258 <= hhmm <= 1510)


def _fetch_cn_tencent_daily_df(cn_sym: str, limit: int = 380, timeout: float = 6.0) -> Tuple["pd.DataFrame", Optional[str]]:
    """拉取腾讯财经 A 股/ETF 前复权日 K（volume 单位为手 -> 乘以 100 折算为股，保障美元/人民币成交额口径准确）。"""
    import urllib.request
    import pandas as pd

    tc_sym = cn_to_tencent_symbol(cn_sym)
    if not tc_sym:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"]), None
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tc_sym},day,,,{int(limit)},qfq"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    doc = json.loads(raw)
    node = ((doc or {}).get("data") or {}).get(tc_sym) or {}
    dn: Optional[str] = None
    qt_map = node.get("qt")
    if isinstance(qt_map, dict) and isinstance(qt_map.get(tc_sym), list) and len(qt_map[tc_sym]) > 1:
        dn_raw = str(qt_map[tc_sym][1] or "").strip()
        if dn_raw:
            dn = dn_raw
            _remember_cn_name(cn_sym, dn_raw)
    rows = node.get("qfqday") or node.get("day") or []
    parsed = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        dt_str = str(row[0])[:10]
        try:
            o_v = float(row[1])
            c_v = float(row[2])
            h_v = float(row[3])
            l_v = float(row[4])
            vol_lots = float(row[5] or 0.0)
            if min(o_v, h_v, l_v, c_v) <= 0:
                continue
            parsed.append((pd.Timestamp(dt_str), o_v, max(h_v, o_v, c_v), min(l_v, o_v, c_v), c_v, max(0.0, vol_lots * 100.0)))
        except Exception:
            continue
    if not parsed:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"]), dn
    if (
        is_cn_etf_code(cn_sym)
        and isinstance(qt_map, dict)
        and isinstance(qt_map.get(tc_sym), list)
        and len(qt_map[tc_sym]) > 34
    ):
        qt_arr = qt_map[tc_sym]
        qt_dt_raw = str(qt_arr[30] or "")[:8]
        last_ts, last_o, last_h, last_l, last_c, last_v = parsed[-1]
        if len(qt_dt_raw) == 8 and last_ts.strftime("%Y%m%d") == qt_dt_raw:
            try:
                qt_c = float(qt_arr[3] or 0.0)
                qt_o = float(qt_arr[5] or 0.0)
                qt_h = float(qt_arr[33] or 0.0)
                qt_l = float(qt_arr[34] or 0.0)
                if min(qt_o, qt_h, qt_l, qt_c) > 0 and abs(qt_c - last_c) / max(last_c, 1e-6) < 0.05:
                    parsed[-1] = (last_ts, qt_o, max(qt_h, qt_o, qt_c), min(qt_l, qt_o, qt_c), qt_c, last_v)
            except Exception:
                pass
    df = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed],
        index=pd.DatetimeIndex([dt for dt, *_ in parsed]),
    )
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df, dn


def _fetch_cn_tencent_mkline_df(cn_sym: str, tf: str, timeout: float = 6.0) -> "pd.DataFrame":
    """拉取腾讯 A 股分时 K 线（m5/m15/m60），执行午休过滤与集合竞价异常量柱平滑。"""
    import urllib.request
    import pandas as pd

    tc_sym = cn_to_tencent_symbol(cn_sym)
    if not tc_sym:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    tc_iv = "m60" if tf in ("60m", "65m", "4h") else ("m15" if tf == "15m" else "m5")
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={tc_sym},{tc_iv},,240"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    doc = json.loads(raw)
    node = ((doc or {}).get("data") or {}).get(tc_sym) or {}
    qt_map = node.get("qt")
    if isinstance(qt_map, dict) and isinstance(qt_map.get(tc_sym), list) and len(qt_map[tc_sym]) > 1:
        _remember_cn_name(cn_sym, str(qt_map[tc_sym][1] or "").strip())
    rows = node.get(tc_iv) or []
    parsed = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        ts_raw = str(row[0]).strip()
        if len(ts_raw) != 12 or not ts_raw.isdigit():
            continue
        hhmm = int(ts_raw[8:12])
        # 午休过滤：保留 09:30–11:30 与 13:00–15:00 CST，剔除 11:31–12:59 占位断层
        if 1131 <= hhmm <= 1259:
            continue
        if hhmm < 930 or hhmm > 1505:
            continue
        try:
            dt = pd.Timestamp(f"{ts_raw[0:4]}-{ts_raw[4:6]}-{ts_raw[6:8]} {ts_raw[8:10]}:{ts_raw[10:12]}")
            o_v = float(row[1])
            c_v = float(row[2])
            h_v = float(row[3])
            l_v = float(row[4])
            vol_lots = float(row[5] or 0.0)
            if c_v <= 0:
                continue
            parsed.append((dt, o_v, max(h_v, o_v, c_v), min(l_v, o_v, c_v), c_v, max(0.0, vol_lots * 100.0)))
        except Exception:
            continue
    if not parsed:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed],
        index=pd.DatetimeIndex([dt for dt, *_ in parsed]),
    )
    df = df[~df.index.duplicated(keep="last")].sort_index()

    # 若请求 4H 周期，按上午盘 (<=12:00) / 下午盘 (>12:00) 聚合成两根清晰波段 K 线
    if tf == "4h" and len(df) > 0:
        session_keys = [
            f"{ts.strftime('%Y-%m-%d')} {'09:30' if ts.hour < 12 else '13:00'}"
            for ts in df.index
        ]
        df = df.copy()
        df["_skey"] = session_keys
        agg = (
            df.groupby("_skey", sort=True)
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        )
        agg.index = pd.DatetimeIndex([pd.Timestamp(k) for k in agg.index])
        df = agg.sort_index()
    return df


def _clean_cn_intraday_auction_volumes(df: "pd.DataFrame") -> "pd.DataFrame":
    """平滑开收盘集合竞价异常量柱（若 09:30~09:35 或 14:55~15:00 量 > 8x 常规段中位量，则封顶为 3x 中位量防压扁柱图）。"""
    if df is None or len(df) == 0:
        return df
    out = df.copy()
    is_reg = [
        not ((930 <= (idx.hour * 100 + idx.minute) <= 935) or (1455 <= (idx.hour * 100 + idx.minute) <= 1500))
        for idx in out.index
    ]
    reg_vols = out.loc[is_reg, "volume"]
    reg_vols = reg_vols[reg_vols > 0]
    pos_vols = reg_vols if len(reg_vols) >= 3 else out["volume"][out["volume"] > 0]
    if len(pos_vols) < 3:
        return out
    med_vol = float(pos_vols.median())
    if med_vol <= 0:
        return out
    cap = med_vol * 3.0
    thresh = med_vol * 8.0
    for idx in out.index:
        hhmm = idx.hour * 100 + idx.minute
        if (930 <= hhmm <= 935) or (1455 <= hhmm <= 1500):
            if float(out.at[idx, "volume"]) > thresh:
                out.at[idx, "volume"] = cap
    return out


def _build_cn_intraday_payload(
    cn_sym: str,
    tf: str,
    df: "pd.DataFrame",
    daily_sr: Optional[Dict[str, Any]],
    display_name: Optional[str] = None,
) -> Dict[str, Any]:
    import pandas as pd
    from zenoview_v2_engine import _clean_float, _normalize_ohlcv_df

    is_etf = is_cn_etf_code(cn_sym)
    digits = 3 if is_etf else 2
    norm = _normalize_ohlcv_df(df)
    norm = _clean_cn_intraday_auction_volumes(norm)
    tail = norm.iloc[-240:] if len(norm) > 0 else norm

    bars_out = []
    vwap_val: Optional[float] = None
    pdh_val: Optional[float] = None
    pdl_val: Optional[float] = None

    if len(tail) > 0:
        dates = pd.Series(tail.index.date, index=tail.index)
        last_day = dates.iloc[-1]
        today_df = tail[dates == last_day]
        prev_df = tail[dates < last_day]
        if len(prev_df) > 0:
            prev_day = pd.Series(prev_df.index.date, index=prev_df.index).iloc[-1]
            p_df = prev_df[pd.Series(prev_df.index.date, index=prev_df.index) == prev_day]
            pdh_val = _clean_float(p_df["high"].max(), digits)
            pdl_val = _clean_float(p_df["low"].min(), digits)
        if len(today_df) > 0:
            tp = (today_df["high"] + today_df["low"] + today_df["close"]) / 3.0
            v_sum = float(today_df["volume"].sum())
            if v_sum > 0:
                vwap_val = _clean_float((tp * today_df["volume"]).sum() / v_sum, digits)
        for dt, row in tail.iterrows():
            c_v = float(row["close"])
            v_v = float(row["volume"])
            bars_out.append({
                "time": dt.strftime("%Y-%m-%d %H:%M"),
                "open": _clean_float(row["open"], digits),
                "high": _clean_float(row["high"], digits),
                "low": _clean_float(row["low"], digits),
                "close": _clean_float(c_v, digits),
                "volume": int(round(v_v)),
                "dollar_vol": _clean_float(c_v * v_v, 0),
                "vol_color": "NEUTRAL",
                "signal": None,
                "pocket_pivot": False,
                "checkup": {"good": [], "bad": []},
            })

    d_name = str(display_name or _get_cn_display_name(cn_sym) or cn_sym)
    tf_sr = _compute_intraday_sr_ladder(tail if len(tail) >= 5 else norm, cn_sym, tf, digits=digits, fallback_sr=daily_sr)
    return {
        "symbol": cn_sym,
        "tf": tf,
        "signal_daily_only": True,
        "signal_notice": "A 股分时已剔除午休并平滑竞价脉冲；买卖信号请切回日K",
        "signals": [],
        "daily_checkup": [],
        "intraday_levels": {"vwap": vwap_val, "pdh": pdh_val, "pdl": pdl_val},
        "meta": {
            "name": d_name,
            "display_name": d_name,
            "currency": "CNY",
            "decimals": digits,
            "market": "CN",
            "is_etf": is_etf,
            "zeno_score": 50,
            "health": "WATCH",
            "stage": 1,
            "adr_20": 0.0,
            "rs_rating": 50,
        },
        "has_options": False,
        "options_wall": None,
        "sr_ladder": tf_sr,
        "bars": bars_out,
    }


def _fetch_tencent_cn_quotes_batch(cn_symbols: list[str], timeout: float = 4.0) -> Dict[str, Dict[str, Any]]:
    import urllib.request

    results: Dict[str, Dict[str, Any]] = {}
    pairs = []
    for sym in cn_symbols:
        norm = normalize_cn_symbol(sym)
        if not norm:
            continue
        tc = cn_to_tencent_symbol(norm)
        if tc:
            pairs.append((norm, tc))
    if not pairs:
        return results

    for i in range(0, len(pairs), 50):
        chunk = pairs[i : i + 50]
        q_str = ",".join(tc for _, tc in chunk)
        tc_to_norm = {tc: norm for norm, tc in chunk}
        url = f"https://qt.gtimg.cn/q={q_str}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            text = resp.read().decode("gbk", errors="ignore")
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("v_") or '="' not in line:
                continue
            head, body = line.split('="', 1)
            tc_key = head[2:].strip()
            norm = tc_to_norm.get(tc_key)
            if not norm:
                continue
            parts = body.rstrip('";').split("~")
            if len(parts) < 33:
                continue
            try:
                name = str(parts[1] or "").strip()
                price = float(parts[3] or 0.0)
                prev_close = float(parts[4] or 0.0)
                chg_pct = float(parts[32] or 0.0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            is_etf = is_cn_etf_code(norm)
            digits = 3 if is_etf else 2
            _remember_cn_name(norm, name)
            results[norm] = {
                "symbol": norm,
                "name": name or norm,
                "p": round(price, digits),
                "prev_close": round(prev_close, digits) if prev_close > 0 else None,
                "c": round(chg_pct, 2),
                "currency": "CNY",
                "decimals": digits,
                "is_etf": is_etf,
                "source": "TENCENT_QT",
                "ts": int(time.time()),
            }
    return results


def _build_kr_perp_intraday_payload(
    sym: str, tf: str, df: "pd.DataFrame", spec: Dict[str, Any], daily_sr: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """为币安 24H 韩股永续（SAMSUNG / SKHYNIX）组装全时段分时图（绕开美股 RTH 裁剪，严格无日线信号）。"""
    import pandas as pd
    from zenoview_v2_engine import _clean_float, _normalize_ohlcv_df

    norm = _normalize_ohlcv_df(df)
    tail = norm.iloc[-(300 if tf == "1m" else 240) :] if len(norm) > 0 else norm
    bars_out = []
    vwap_val: Optional[float] = None
    pdh_val: Optional[float] = None
    pdl_val: Optional[float] = None

    if len(tail) > 0:
        dates = pd.Series(tail.index.date, index=tail.index)
        last_day = dates.iloc[-1]
        today_df = tail[dates == last_day]
        prev_df = tail[dates < last_day]
        if len(prev_df) > 0:
            prev_day = pd.Series(prev_df.index.date, index=prev_df.index).iloc[-1]
            p_df = prev_df[pd.Series(prev_df.index.date, index=prev_df.index) == prev_day]
            pdh_val = _clean_float(p_df["high"].max(), 2)
            pdl_val = _clean_float(p_df["low"].min(), 2)
        if len(today_df) > 0:
            tp = (today_df["high"] + today_df["low"] + today_df["close"]) / 3.0
            v_sum = float(today_df["volume"].sum())
            if v_sum > 0:
                vwap_val = _clean_float((tp * today_df["volume"]).sum() / v_sum, 2)
        for dt, row in tail.iterrows():
            c_v = float(row["close"])
            v_v = float(row["volume"])
            bars_out.append({
                "time": dt.strftime("%Y-%m-%d %H:%M"),
                "open": _clean_float(row["open"], 2),
                "high": _clean_float(row["high"], 2),
                "low": _clean_float(row["low"], 2),
                "close": _clean_float(c_v, 2),
                "volume": int(round(v_v)),
                "dollar_vol": _clean_float(c_v * v_v, 0),
                "vol_color": "NEUTRAL",
                "signal": None,
                "pocket_pivot": False,
                "checkup": {"good": [], "bad": []},
            })

    tf_sr = _compute_intraday_sr_ladder(tail if len(tail) >= 5 else norm, sym, tf, digits=2, fallback_sr=daily_sr)
    return {
        "symbol": sym,
        "tf": tf,
        "signal_daily_only": True,
        "signal_notice": "分时仅展示 24H 永续合约走势与成交量，信号请切回日K",
        "signals": [],
        "daily_checkup": [],
        "intraday_levels": {"vwap": vwap_val, "pdh": pdh_val, "pdl": pdl_val},
        "meta": {
            "name": spec["name"],
            "currency": "USD",
            "decimals": 2,
            "market": spec["market"],
            "zeno_score": 50,
            "health": "WATCH",
            "stage": 1,
            "adr_20": 0.0,
            "rs_rating": 50,
        },
        "options_wall": None,
        "sr_ladder": tf_sr,
        "bars": bars_out,
    }


def _apply_apac_decimals_overlay(payload: Dict[str, Any], df: "pd.DataFrame", tf: str, digits: int) -> None:
    """为 A 股 ETF 等 3 位小数标的回填精确 OHLC 与均线小数位。"""
    if digits <= 2 or tf not in ("1d", "1w"):
        return
    bars = payload.get("bars")
    if not isinstance(bars, list) or not bars:
        return
    from zenoview_v2_engine import _clean_float, _normalize_ohlcv_df, _resample_daily_to_weekly

    work_df = _normalize_ohlcv_df(df)
    if tf == "1w":
        work_df = _resample_daily_to_weekly(work_df)
    if len(work_df) == 0:
        return
    close_s = work_df["close"]
    ema10_s = close_s.ewm(span=10, adjust=False).mean()
    ema20_s = close_s.ewm(span=20, adjust=False).mean()
    ma50_s = close_s.ewm(span=50, adjust=False).mean() if tf == "1w" else close_s.rolling(50, min_periods=1).mean()
    ma200_s = close_s.ewm(span=200, adjust=False).mean() if tf == "1w" else close_s.rolling(200, min_periods=1).mean()
    by_day: Dict[str, Dict[str, float]] = {}
    for idx in range(len(work_df)):
        dt_str = work_df.index[idx].strftime("%Y-%m-%d")
        by_day[dt_str] = {
            "open": _clean_float(work_df["open"].iloc[idx], digits),
            "high": _clean_float(work_df["high"].iloc[idx], digits),
            "low": _clean_float(work_df["low"].iloc[idx], digits),
            "close": _clean_float(close_s.iloc[idx], digits),
            "ema10": _clean_float(ema10_s.iloc[idx], digits),
            "ema20": _clean_float(ema20_s.iloc[idx], digits),
            "ema50": _clean_float(ma50_s.iloc[idx], digits),
            "ema200": _clean_float(ma200_s.iloc[idx], digits),
        }
    for b in bars:
        if not isinstance(b, dict):
            continue
        ov = by_day.get(str(b.get("time") or ""))
        if ov:
            b.update(ov)


def _apply_crypto_decimals_overlay(payload: Dict[str, Any], df: "pd.DataFrame", tf: str, digits: int) -> None:
    """为低价加密货币 (<$1 / <$10) 回填与日/周线算法一致的 3~4 位小数 OHLC 与 EMA 精度。"""
    if digits <= 2 or tf not in ("1d", "1w"):
        return
    bars = payload.get("bars")
    if not isinstance(bars, list) or not bars:
        return
    from zenoview_v2_engine import _clean_float, _normalize_ohlcv_df, _resample_daily_to_weekly

    work_df = _normalize_ohlcv_df(df)
    if tf == "1w":
        work_df = _resample_daily_to_weekly(work_df)
    if len(work_df) == 0:
        return
    close_s = work_df["close"]
    ema10_s = close_s.ewm(span=10, adjust=False).mean()
    ema20_s = close_s.ewm(span=20, adjust=False).mean()
    ema50_s = close_s.ewm(span=50, adjust=False).mean()
    ema200_s = close_s.ewm(span=200, adjust=False).mean()
    by_day: Dict[str, Dict[str, float]] = {}
    for idx in range(len(work_df)):
        dt_str = work_df.index[idx].strftime("%Y-%m-%d")
        by_day[dt_str] = {
            "open": _clean_float(work_df["open"].iloc[idx], digits),
            "high": _clean_float(work_df["high"].iloc[idx], digits),
            "low": _clean_float(work_df["low"].iloc[idx], digits),
            "close": _clean_float(close_s.iloc[idx], digits),
            "ema10": _clean_float(ema10_s.iloc[idx], digits),
            "ema20": _clean_float(ema20_s.iloc[idx], digits),
            "ema50": _clean_float(ema50_s.iloc[idx], digits),
            "ema200": _clean_float(ema200_s.iloc[idx], digits),
        }
    for b in bars:
        if not isinstance(b, dict):
            continue
        ov = by_day.get(str(b.get("time") or ""))
        if ov:
            b.update(ov)


def _compute_crypto_sr_ladder_precise(
    df: "pd.DataFrame", sym: str, digits: int, tf: str = "1d"
) -> Optional[Dict[str, Any]]:
    from zenoview_v2_engine import compute_sr_ladder

    if digits <= 3:
        return compute_sr_ladder(df, symbol=sym, tf=tf)
    scaled = df.copy()
    for col in ("open", "high", "low", "close", "Open", "High", "Low", "Close"):
        if col in scaled.columns:
            scaled[col] = scaled[col].astype(float) * 100.0
    sr = compute_sr_ladder(scaled, symbol=sym, tf=tf)
    if not isinstance(sr, dict):
        return None
    out = dict(sr)
    for k in ("r2", "r1", "s1", "s2", "sl", "short_sl", "poc", "anchor_close"):
        if isinstance(out.get(k), (int, float)):
            out[k] = round(float(out[k]) / 100.0, digits)
    for zk in ("hunt_zone", "short_hunt_zone"):
        hz = out.get(zk)
        if isinstance(hz, list) and len(hz) == 2:
            out[zk] = [round(float(hz[0]) / 100.0, digits), round(float(hz[1]) / 100.0, digits)]
    return out


def _compute_intraday_sr_ladder(
    df: "pd.DataFrame",
    sym: str,
    tf: str,
    digits: int = 2,
    fallback_sr: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    sr = _compute_crypto_sr_ladder_precise(df, sym, digits, tf=tf)
    if isinstance(sr, dict) and digits == 3:
        for k in ("r2", "r1", "s1", "s2", "sl", "short_sl", "poc", "anchor_close"):
            if isinstance(sr.get(k), (int, float)):
                sr[k] = round(float(sr[k]), 3)
        for zk in ("hunt_zone", "short_hunt_zone"):
            hz = sr.get(zk)
            if isinstance(hz, list) and len(hz) == 2:
                sr[zk] = [round(float(hz[0]), 3), round(float(hz[1]), 3)]
    return sr if sr is not None else fallback_sr


def _attach_sr_confluence(
    payload: Dict[str, Any],
    daily_sr: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(daily_sr, dict):
        return payload
    tf = str(payload.get("tf") or "").strip().lower()
    if tf in ("1d", "1w"):
        return payload
    sr_ladder = payload.get("sr_ladder")
    if not isinstance(sr_ladder, dict):
        return payload
    bars = payload.get("bars") or []
    cur_price = None
    if isinstance(bars, list) and bars:
        try:
            cur_price = float(bars[-1].get("close"))
        except Exception:
            cur_price = None
    try:
        from zenoview_v2_engine import compute_sr_confluence
        payload["sr_confluence"] = compute_sr_confluence(
            sr_ladder,
            daily_sr,
            current_price=cur_price,
        )
    except Exception:
        pass
    return payload


def _binance_spot_get_json(path_and_query: str, timeout: float = 5.0) -> Any:
    import urllib.request

    last_err: Optional[Exception] = None
    for base in BINANCE_SPOT_BASES:
        url = f"{base.rstrip('/')}{path_and_query}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "ZenoView/3.3", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            continue
    if last_err is not None:
        raise last_err
    raise RuntimeError("binance spot fetch failed")


def _binance_fapi_get_json(path_and_query: str, timeout: float = 5.0) -> Any:
    import urllib.request

    url = f"https://fapi.binance.com{path_and_query}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ZenoView/3.4", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_binance_spot_klines_df(
    binance_pair: str,
    tf: str,
    limit: Optional[int] = None,
    timeout: float = 6.0,
) -> "pd.DataFrame":
    """拉取币安公开 K 线（优先现货 /api/v3/klines，若仅上合约如 ICNTUSDT/EVAAUSDT 则自动降级币安永续 /fapi/v1/klines）。"""
    import pandas as pd

    iv_map = {
        "1d": ("1d", 500),
        "1w": ("1w", 200),
        "4h": ("4h", 300),
        "65m": ("1h", 300),
        "60m": ("1h", 300),
        "15m": ("15m", 300),
        "5m": ("5m", 300),
        "1m": ("1m", 300),
    }
    iv, def_lim = iv_map.get(tf, ("1d", 300))
    lim = int(limit or def_lim)
    raw: Any = None
    try:
        raw = _binance_spot_get_json(
            f"/api/v3/klines?symbol={binance_pair}&interval={iv}&limit={lim}",
            timeout=timeout,
        )
    except Exception:
        raw = None
    if not isinstance(raw, list) or not raw:
        # 自动回退币安 USDT-M 永续合约（覆盖 Alpha / 仅合约山寨币如 ICNTUSDT、EVAAUSDT、1000PEPEUSDT）
        fapi_candidates = [binance_pair]
        if not binance_pair.startswith("1000"):
            fapi_candidates.append(f"1000{binance_pair}")
        for cand_pair in fapi_candidates:
            try:
                f_raw = _binance_fapi_get_json(
                    f"/fapi/v1/klines?symbol={cand_pair}&interval={iv}&limit={lim}",
                    timeout=timeout,
                )
                if isinstance(f_raw, list) and f_raw:
                    raw = f_raw
                    break
            except Exception:
                continue
    if not isinstance(raw, list) or not raw:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    is_daily_or_weekly = tf in ("1d", "1w")
    parsed = []
    for row in raw:
        if not isinstance(row, list) or len(row) < 8:
            continue
        try:
            dt = pd.to_datetime(int(row[0]), unit="ms", utc=True).tz_localize(None)
            if is_daily_or_weekly:
                dt = dt.normalize()
            o_v = float(row[1])
            h_v = float(row[2])
            l_v = float(row[3])
            c_v = float(row[4])
            base_vol = float(row[5] or 0.0)
            quote_vol = float(row[7] or 0.0)
            if c_v <= 0 or min(o_v, h_v, l_v) <= 0:
                continue
            eff_vol = (quote_vol / c_v) if (is_daily_or_weekly and quote_vol > 0) else base_vol
            parsed.append((dt, o_v, max(h_v, o_v, c_v), min(l_v, o_v, c_v), c_v, max(0.0, eff_vol)))
        except Exception:
            continue
    if not parsed:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    df = pd.DataFrame(
        [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed],
        index=pd.DatetimeIndex([dt for dt, *_ in parsed]),
    )
    return df[~df.index.duplicated(keep="last")].sort_index()


def _get_cached_btc_close(cache_root: Optional[Path] = None) -> Optional["pd.Series"]:
    """拉取并缓存 6 小时 BTCUSDT 收盘价序列，供加密货币相对强弱 RS 计算。"""
    import pandas as pd

    if cache_root is None:
        cache_root = Path(os.path.dirname(os.path.abspath(__file__))) / "data_cache" / "zenoview_ondemand"

    now = time.time()
    with _BTC_CACHE_LOCK:
        if _BTC_CACHE["series"] is not None and (now - float(_BTC_CACHE["ts"])) < 21600.0:
            return _BTC_CACHE["series"]

    disk_path = (cache_root / "_btc_bench.json") if cache_root is not None else None
    if disk_path is not None and disk_path.exists():
        try:
            if (now - disk_path.stat().st_mtime) < 21600.0:
                doc = json.loads(disk_path.read_text(encoding="utf-8"))
                pts = doc.get("rows") if isinstance(doc, dict) else None
                if isinstance(pts, list) and len(pts) >= 30:
                    s = pd.Series(
                        [float(r[1]) for r in pts],
                        index=pd.DatetimeIndex([pd.Timestamp(r[0]) for r in pts]),
                    ).sort_index()
                    with _BTC_CACHE_LOCK:
                        _BTC_CACHE["ts"] = now
                        _BTC_CACHE["series"] = s
                    return s
        except Exception:
            pass

    df = _fetch_binance_spot_klines_df("BTCUSDT", "1d", limit=500, timeout=6.0)
    if df is not None and len(df) >= 30:
        s = df["close"].astype(float).sort_index()
        with _BTC_CACHE_LOCK:
            _BTC_CACHE["ts"] = now
            _BTC_CACHE["series"] = s
        if disk_path is not None:
            try:
                disk_path.parent.mkdir(parents=True, exist_ok=True)
                rows = [[dt.strftime("%Y-%m-%d"), round(float(v), 2)] for dt, v in s.items()]
                tmp = disk_path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"rows": rows}, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, disk_path)
            except Exception:
                pass
        return s
    return None


def _build_crypto_intraday_payload(
    sym: str, tf: str, df: "pd.DataFrame", daily_sr: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """为币安 7×24 现货组装全时段分时图（UTC 对齐、零美股 RTH 裁剪、严格无日线信号）。"""
    import pandas as pd
    from zenoview_v2_engine import _clean_float, _normalize_ohlcv_df

    norm = _normalize_ohlcv_df(df)
    tail = norm.iloc[-(300 if tf == "1m" else 240) :] if len(norm) > 0 else norm
    last_close = float(tail["close"].iloc[-1]) if len(tail) > 0 else 100.0
    digits = _crypto_decimals_for_price(last_close)

    bars_out = []
    vwap_val: Optional[float] = None
    pdh_val: Optional[float] = None
    pdl_val: Optional[float] = None

    if len(tail) > 0:
        dates = pd.Series(tail.index.date, index=tail.index)
        last_day = dates.iloc[-1]
        today_df = tail[dates == last_day]
        prev_df = tail[dates < last_day]
        if len(prev_df) > 0:
            prev_day = pd.Series(prev_df.index.date, index=prev_df.index).iloc[-1]
            p_df = prev_df[pd.Series(prev_df.index.date, index=prev_df.index) == prev_day]
            pdh_val = _clean_float(p_df["high"].max(), digits)
            pdl_val = _clean_float(p_df["low"].min(), digits)
        if len(today_df) > 0:
            tp = (today_df["high"] + today_df["low"] + today_df["close"]) / 3.0
            v_sum = float(today_df["volume"].sum())
            if v_sum > 0:
                vwap_val = _clean_float((tp * today_df["volume"]).sum() / v_sum, digits)
        for dt, row in tail.iterrows():
            c_v = float(row["close"])
            v_v = max(0.0, float(row["volume"]))
            vol_val: Any = round(v_v, 4) if v_v < 100 else int(round(v_v))
            bars_out.append({
                "time": dt.strftime("%Y-%m-%d %H:%M"),
                "open": _clean_float(row["open"], digits),
                "high": _clean_float(row["high"], digits),
                "low": _clean_float(row["low"], digits),
                "close": _clean_float(c_v, digits),
                "volume": vol_val,
                "dollar_vol": _clean_float(c_v * v_v, 0),
                "vol_color": "NEUTRAL",
                "signal": None,
                "pocket_pivot": False,
                "checkup": {"good": [], "bad": []},
            })

    d_name = CRYPTO_DISPLAY_NAMES.get(sym, sym)
    tf_sr = _compute_intraday_sr_ladder(tail if len(tail) >= 5 else norm, sym, tf, digits=digits, fallback_sr=daily_sr)
    return {
        "symbol": sym,
        "tf": tf,
        "signal_daily_only": True,
        "signal_notice": "分时仅展示 7×24 现货走势与成交量，信号请切回日K",
        "signals": [],
        "daily_checkup": [],
        "intraday_levels": {"vwap": vwap_val, "pdh": pdh_val, "pdl": pdl_val},
        "meta": {
            "name": d_name,
            "display_name": d_name,
            "currency": "USD",
            "decimals": digits,
            "market": "CRYPTO",
            "is_etf": False,
            "zeno_score": 50,
            "health": "WATCH",
            "stage": 1,
            "adr_20": 0.0,
            "rs_rating": 50,
        },
        "has_options": False,
        "options_wall": None,
        "sr_ladder": tf_sr,
        "bars": bars_out,
    }


def _fetch_binance_spot_quote(sym: str, timeout: float = 4.0) -> Dict[str, Any]:
    pair = crypto_to_binance_pair(sym)
    if not pair:
        return {"symbol": sym, "error": "invalid_crypto_pair"}
    price: Optional[float] = None
    chg_pct: Optional[float] = None
    source_tag = "BINANCE_SPOT"
    try:
        doc24 = _binance_spot_get_json(f"/api/v3/ticker/24hr?symbol={pair}", timeout=timeout)
        if isinstance(doc24, dict):
            p_raw = float(doc24.get("lastPrice") or 0.0)
            if p_raw > 0:
                price = p_raw
            if doc24.get("priceChangePercent") is not None:
                chg_pct = float(doc24["priceChangePercent"])
    except Exception:
        pass
    if price is None:
        try:
            docp = _binance_spot_get_json(f"/api/v3/ticker/price?symbol={pair}", timeout=timeout)
            if isinstance(docp, dict):
                p_raw = float(docp.get("price") or 0.0)
                if p_raw > 0:
                    price = p_raw
        except Exception:
            pass
    if price is None:
        # 现货无该币种时，自动回退币安 USDT-M 永续实时报价（覆盖 ICNTUSDT / EVAAUSDT 等山寨永续）
        fapi_candidates = [pair]
        if not pair.startswith("1000"):
            fapi_candidates.append(f"1000{pair}")
        for cand_pair in fapi_candidates:
            try:
                fdoc = _binance_fapi_get_json(f"/fapi/v1/ticker/24hr?symbol={cand_pair}", timeout=timeout)
                if isinstance(fdoc, dict):
                    p_raw = float(fdoc.get("lastPrice") or 0.0)
                    if p_raw > 0:
                        price = p_raw
                        if fdoc.get("priceChangePercent") is not None:
                            chg_pct = float(fdoc["priceChangePercent"])
                        source_tag = "binance_24h_perp"
                        break
            except Exception:
                continue
    if price is None or price <= 0:
        return {"symbol": sym, "error": "quote_unavailable"}
    digits = _crypto_decimals_for_price(price)
    return {
        "symbol": sym,
        "p": round(float(price), digits),
        "c": round(float(chg_pct), 2) if chg_pct is not None else None,
        "currency": "USD",
        "decimals": digits,
        "market": "CRYPTO",
        "source": source_tag,
        "realtime": True,
        "ts": int(time.time()),
    }


def _resolve_apac_yf_symbol(sym: str) -> str:
    if sym.startswith("^"):
        return sym
    if sym.isdigit() and len(sym) == 6:
        if sym.startswith(("5", "6")):
            return f"{sym}.SS"
        return f"{sym}.SZ"
    return sym


def validate_timeframe(raw_tf: str) -> Optional[str]:
    tf = str(raw_tf or "1d").strip().lower()
    if tf == "1wk":
        tf = "1w"
    if tf not in VALID_TIMEFRAMES:
        return None
    return tf


def _sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return 0.0
        return obj
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json(v) for v in obj]
    return obj


def _to_json_bytes(payload: Any) -> bytes:
    return json.dumps(_sanitize_json(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _get_cached_spy_close() -> Optional["pd.Series"]:
    import pandas as pd
    import yfinance as yf

    now = time.time()
    with _SPY_CACHE_LOCK:
        if _SPY_CACHE["series"] is not None and (now - float(_SPY_CACHE["ts"])) < 1800.0:
            return _SPY_CACHE["series"]

    spy_df = yf.download("SPY", period="18mo", interval="1d", auto_adjust=False, progress=False, threads=False)
    spy_close: Optional[pd.Series] = None
    if isinstance(spy_df, pd.DataFrame) and len(spy_df) > 0:
        if isinstance(spy_df.columns, pd.MultiIndex):
            if "Close" in spy_df.columns.get_level_values(0):
                sub = spy_df["Close"]
                spy_close = sub.iloc[:, 0] if isinstance(sub, pd.DataFrame) else sub
        elif "Close" in spy_df.columns:
            sub = spy_df["Close"]
            spy_close = sub.iloc[:, 0] if isinstance(sub, pd.DataFrame) else sub

    if spy_close is not None and len(spy_close) > 0:
        with _SPY_CACHE_LOCK:
            _SPY_CACHE["ts"] = time.time()
            _SPY_CACHE["series"] = spy_close
    return spy_close


def _get_cached_hs300_close(cache_root: Optional[Path] = None) -> Optional["pd.Series"]:
    """拉取并缓存 24 小时沪深300（000300.SS）基准收盘价序列，供 A 股相对强弱 RS 计算。"""
    import pandas as pd

    if cache_root is None:
        cache_root = Path(os.path.dirname(os.path.abspath(__file__))) / "data_cache" / "zenoview_ondemand"

    now = time.time()
    with _HS300_CACHE_LOCK:
        if _HS300_CACHE["series"] is not None and (now - float(_HS300_CACHE["ts"])) < 86400.0:
            return _HS300_CACHE["series"]

    disk_path = (cache_root / "_hs300_bench.json") if cache_root is not None else None
    if disk_path is not None and disk_path.exists():
        try:
            if (now - disk_path.stat().st_mtime) < 86400.0:
                doc = json.loads(disk_path.read_text(encoding="utf-8"))
                pts = doc.get("rows") if isinstance(doc, dict) else None
                if isinstance(pts, list) and len(pts) >= 30:
                    s = pd.Series(
                        [float(r[1]) for r in pts],
                        index=pd.DatetimeIndex([pd.Timestamp(r[0]) for r in pts]),
                    ).sort_index()
                    with _HS300_CACHE_LOCK:
                        _HS300_CACHE["ts"] = now
                        _HS300_CACHE["series"] = s
                    return s
        except Exception:
            pass

    df, _ = _fetch_cn_tencent_daily_df("000300.SS", limit=400, timeout=6.0)
    if df is not None and len(df) >= 30:
        s = df["close"].astype(float).sort_index()
        with _HS300_CACHE_LOCK:
            _HS300_CACHE["ts"] = now
            _HS300_CACHE["series"] = s
        if disk_path is not None:
            try:
                disk_path.parent.mkdir(parents=True, exist_ok=True)
                rows = [[dt.strftime("%Y-%m-%d"), round(float(v), 2)] for dt, v in s.items()]
                tmp = disk_path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"rows": rows}, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, disk_path)
            except Exception:
                pass
        return s
    return None


def _default_chart_fetcher(symbol: str, tf: str, extended: bool = False) -> Tuple["pd.DataFrame", Optional["pd.Series"]]:
    import yfinance as yf
    from zenoview_v2_engine import normalize_yf_symbol

    sym_u = str(symbol or "").strip().upper()
    if is_crypto_symbol(sym_u):
        pair = crypto_to_binance_pair(sym_u)
        if not pair:
            raise RuntimeError(f"Unsupported crypto pair for {sym_u}")
        df = _fetch_binance_spot_klines_df(pair, tf)
        btc_close = _get_cached_btc_close() if (tf == "1d" and sym_u != "BTC-USD") else None
        return df, btc_close
    spec = APAC_WHITELIST_SPECS.get(sym_u)
    if spec is not None and spec.get("binance_symbol"):
        fetch_tf = "1d" if tf == "1w" else tf
        df = _fetch_binance_perp_klines_df(str(spec["binance_symbol"]), fetch_tf)
        if tf in ("1d", "1w") and spec.get("krx_yf_symbol"):
            period = "3y" if tf == "1w" else "18mo"
            df = _backfill_kr_perp_from_krx(df, str(spec["krx_yf_symbol"]), period=period)
        return df, None
    if is_apac_symbol(sym_u) and tf in ("1d", "1w") and sym_u in APAC_TENCENT_DAILY_MAP:
        return _fetch_tencent_daily_df(APAC_TENCENT_DAILY_MAP[sym_u], limit=320), None
    is_cn_etf_apac = bool(spec is not None and spec.get("market") == "CN_ETF")
    if is_cn_symbol(sym_u) or is_cn_etf_apac:
        cn_norm = normalize_cn_symbol(sym_u) or sym_u
        if tf in ("1d", "1w"):
            try:
                df, _ = _fetch_cn_tencent_daily_df(cn_norm, limit=400, timeout=10.0)
            except Exception:
                df = None
            if (df is None or len(df) < 25) and not cn_norm.endswith(".BJ"):
                try:
                    fb = yf.download(cn_norm, period="2y", interval="1d", auto_adjust=False, progress=False, threads=False)
                    if fb is not None and len(fb) >= 25:
                        df = fb
                except Exception:
                    pass
            try:
                hs300_close = _get_cached_hs300_close()
            except Exception:
                hs300_close = None
            return df, hs300_close
        df = _fetch_cn_tencent_mkline_df(cn_norm, tf, timeout=9.0)
        return df, None

    yf_sym = _resolve_apac_yf_symbol(sym_u) if is_apac_symbol(sym_u) else normalize_yf_symbol(sym_u)
    prepost_flag = bool(extended) and (not is_apac_symbol(sym_u))
    if tf == "1d":
        df = yf.download(yf_sym, period="18mo", interval="1d", auto_adjust=False, progress=False, threads=False)
        spy_close = None if is_apac_symbol(sym_u) else _get_cached_spy_close()
        return df, spy_close
    if tf == "1w":
        df = yf.download(yf_sym, period="3y", interval="1wk", auto_adjust=False, progress=False, threads=False)
        return df, None
    if tf == "4h":
        df = yf.download(yf_sym, period="6mo", interval="60m", prepost=prepost_flag, auto_adjust=False, progress=False, threads=False)
        return df, None
    if tf == "65m":
        df = yf.download(yf_sym, period="60d", interval="60m", prepost=prepost_flag, auto_adjust=False, progress=False, threads=False)
        return df, None
    if tf == "15m":
        df = yf.download(yf_sym, period="60d", interval="15m", prepost=prepost_flag, auto_adjust=False, progress=False, threads=False)
        return df, None
    if tf == "5m":
        df = yf.download(yf_sym, period="5d", interval="5m", prepost=prepost_flag, auto_adjust=False, progress=False, threads=False)
        return df, None
    # 1m 分时（安全落于 Yahoo 7d 上限内）
    df = yf.download(yf_sym, period="5d", interval="1m", prepost=prepost_flag, auto_adjust=False, progress=False, threads=False)
    return df, None


def _default_options_fetcher(symbol: str) -> Dict[str, Any]:
    from zenoview_options_wall import fetch_options_wall

    return fetch_options_wall(symbol)


def _default_single_quote_fetcher(symbol: str) -> Dict[str, Any]:
    import yfinance as yf
    from zenoview_v2_engine import normalize_yf_symbol

    yf_sym = normalize_yf_symbol(symbol)
    tk = yf.Ticker(yf_sym)
    price = None
    prev_close = None
    try:
        fi = getattr(tk, "fast_info", None)
        if fi is not None:
            price = fi.get("lastPrice")
            prev_close = fi.get("previousClose")
    except Exception:
        pass
    if price is None:
        hist = tk.history(period="5d", interval="1d")
        if hist is not None and len(hist) > 0:
            price = float(hist["Close"].iloc[-1])
            if len(hist) > 1:
                prev_close = float(hist["Close"].iloc[-2])
    if price is None or float(price) <= 0:
        return {"symbol": symbol, "error": "quote_unavailable"}
    p = round(float(price), 4)
    pc = float(prev_close) if prev_close and float(prev_close) > 0 else None
    chg = round(((p / pc) - 1.0) * 100.0, 2) if pc else None
    return {
        "symbol": symbol,
        "p": p,
        "c": chg,
        "source": "YFINANCE_ONDEMAND",
        "ts": int(time.time()),
    }


class OnDemandCacheEngine:
    def __init__(
        self,
        cache_dir: str,
        tier1_live_quotes_path: Optional[str] = None,
        max_concurrent_fetch: int = DEFAULT_MAX_CONCURRENT_FETCH,
        semaphore_wait_sec: float = DEFAULT_SEMAPHORE_WAIT_SEC,
        fetch_timeout_sec: float = DEFAULT_FETCH_TIMEOUT_SEC,
        max_cache_files: int = DEFAULT_MAX_CACHE_FILES,
        max_cache_bytes: int = DEFAULT_MAX_CACHE_BYTES,
        options_ttl_sec: float = DEFAULT_OPTIONS_TTL_SEC,
        chart_1d_ttl_sec: float = DEFAULT_CHART_1D_TTL_SEC,
        chart_intra_ttl_sec: float = DEFAULT_CHART_INTRA_TTL_SEC,
        quote_ttl_sec: float = DEFAULT_QUOTE_TTL_SEC,
        live_v2_ttl_sec: float = DEFAULT_LIVE_V2_TTL_SEC,
        chart_fetcher: Optional[Callable[[str, str], Tuple[pd.DataFrame, Optional[pd.Series]]]] = None,
        options_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
        quote_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
        tradfi_fetcher: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
        crypto_quote_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    ) -> None:
        self.root = Path(cache_dir).resolve()
        self.ondemand_dir = self.root / "zenoview_ondemand"
        self.ondemand_dir.mkdir(parents=True, exist_ok=True)
        self.tier1_live_quotes_path = tier1_live_quotes_path or str(self.root / "live_quotes.json")

        self.sem = threading.Semaphore(max(1, int(max_concurrent_fetch)))
        self.semaphore_wait_sec = float(semaphore_wait_sec)
        self.fetch_timeout_sec = float(fetch_timeout_sec)
        self.max_cache_files = max(1, int(max_cache_files))
        self.max_cache_bytes = max(1024, int(max_cache_bytes))

        self.options_ttl_sec = float(options_ttl_sec)
        self.chart_1d_ttl_sec = float(chart_1d_ttl_sec)
        self.chart_intra_ttl_sec = float(chart_intra_ttl_sec)
        self.quote_ttl_sec = float(quote_ttl_sec)
        self.live_v2_ttl_sec = float(live_v2_ttl_sec)

        self.chart_fetcher = chart_fetcher or _default_chart_fetcher
        self.options_fetcher = options_fetcher or _default_options_fetcher
        self.quote_fetcher = quote_fetcher or _default_single_quote_fetcher
        self.tradfi_fetcher = tradfi_fetcher
        self.crypto_quote_fetcher = crypto_quote_fetcher or _fetch_binance_spot_quote

        self._sf_lock = threading.Lock()
        self._inflight: Dict[str, _InFlightSlot] = {}
        self._mem_index: Dict[str, float] = {}
        self._sr_ladder_cache: Dict[str, Dict[str, Any]] = {}
        self._daily_meta_cache: Dict[str, Dict[str, Any]] = {}
        self._executor = ThreadPoolExecutor(max_workers=max(2, int(max_concurrent_fetch) + 1), thread_name_prefix="zv-ondemand")

    def _get_daily_sr_ladder(self, sym: str) -> Optional[Dict[str, Any]]:
        cached = self._sr_ladder_cache.get(sym)
        if cached is not None:
            return cached
        cpath_1d = self._cache_file(f"chart_{sym}_1d")
        if cpath_1d.exists():
            try:
                obj = json.loads(cpath_1d.read_bytes().decode("utf-8"))
                sr = obj.get("sr_ladder") if isinstance(obj, dict) else None
                if isinstance(sr, dict):
                    self._remember_sr_ladder(sym, sr)
                    return sr
            except Exception:
                pass
        return None

    def _remember_sr_ladder(self, sym: str, sr: Any) -> None:
        if not isinstance(sr, dict):
            return
        self._sr_ladder_cache[sym] = sr
        if len(self._sr_ladder_cache) > 200:
            oldest_key = next(iter(self._sr_ladder_cache))
            self._sr_ladder_cache.pop(oldest_key, None)

    @staticmethod
    def _extract_daily_meta_fields(raw_meta: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw_meta, dict):
            return None
        out: Dict[str, Any] = {}
        zs = raw_meta.get("zeno_score")
        if isinstance(zs, (int, float)) and not isinstance(zs, bool):
            zs_i = int(round(float(zs)))
            if 0 <= zs_i <= 100:
                out["zeno_score"] = zs_i
        st_raw = raw_meta.get("stage")
        if isinstance(st_raw, (int, float)) and not isinstance(st_raw, bool):
            st_i = int(st_raw)
            if 1 <= st_i <= 4:
                out["stage"] = st_i
        elif isinstance(st_raw, str):
            m = re.search(r"([1-4])", st_raw)
            if m:
                out["stage"] = int(m.group(1))
        rs = raw_meta.get("rs_rating")
        if isinstance(rs, (int, float)) and not isinstance(rs, bool):
            out["rs_rating"] = int(round(float(rs)))
        for k in ("name", "health"):
            val = raw_meta.get(k)
            if isinstance(val, str) and val.strip():
                out[k] = val.strip()
        adr_val = raw_meta.get("adr_20") if raw_meta.get("adr_20") is not None else raw_meta.get("adr20_pct")
        if isinstance(adr_val, (int, float)) and not isinstance(adr_val, bool):
            out["adr_20"] = round(float(adr_val), 2)
        return out or None

    def _remember_daily_meta(self, sym: str, meta: Any) -> None:
        cleaned = self._extract_daily_meta_fields(meta)
        if not cleaned:
            return
        self._daily_meta_cache[sym] = cleaned
        if len(self._daily_meta_cache) > 400:
            oldest_key = next(iter(self._daily_meta_cache))
            self._daily_meta_cache.pop(oldest_key, None)

    def _get_daily_meta(self, sym: str) -> Optional[Dict[str, Any]]:
        cached = self._daily_meta_cache.get(sym)
        if cached is not None:
            return cached
        static_path = self.root / "zenoview_charts" / f"{sym}.json"
        if static_path.exists():
            try:
                obj = json.loads(static_path.read_bytes().decode("utf-8"))
                cleaned = self._extract_daily_meta_fields(obj.get("meta") if isinstance(obj, dict) else None)
                if cleaned:
                    self._remember_daily_meta(sym, cleaned)
                    return cleaned
            except Exception:
                pass
        cpath_1d = self._cache_file(f"chart_{sym}_1d")
        if cpath_1d.exists():
            try:
                obj = json.loads(cpath_1d.read_bytes().decode("utf-8"))
                cleaned = self._extract_daily_meta_fields(obj.get("meta") if isinstance(obj, dict) else None)
                if cleaned:
                    self._remember_daily_meta(sym, cleaned)
                    return cleaned
            except Exception:
                pass
        return None

    def _cache_file(self, cache_key: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", cache_key)
        return self.ondemand_dir / f"{safe}.json"

    def _read_fresh_disk(
        self,
        path: Path,
        ttl_sec: float,
        ttl_resolver: Optional[Callable[[bytes], float]] = None,
    ) -> Optional[bytes]:
        try:
            if not path.exists():
                return None
            st = path.stat()
            raw = path.read_bytes()
            eff_ttl = float(ttl_resolver(raw)) if ttl_resolver is not None else float(ttl_sec)
            if eff_ttl <= 0 or (time.time() - st.st_mtime) > eff_ttl:
                return None
            # LRU 刷新 atime，不改 mtime
            now = time.time()
            try:
                os.utime(path, (now, st.st_mtime))
            except Exception:
                pass
            return raw
        except Exception:
            return None

    def _enforce_disk_lru(self) -> None:
        try:
            files = [p for p in self.ondemand_dir.iterdir() if p.is_file() and p.suffix == ".json"]
            if len(files) <= self.max_cache_files:
                total_sz = sum(p.stat().st_size for p in files)
                if total_sz <= self.max_cache_bytes:
                    return
            # 按最近访问/修改时间从旧到新淘汰
            files_with_stat = []
            for p in files:
                try:
                    st = p.stat()
                    files_with_stat.append((max(st.st_atime, st.st_mtime), st.st_size, p))
                except Exception:
                    continue
            files_with_stat.sort(key=lambda x: x[0])
            cur_count = len(files_with_stat)
            cur_bytes = sum(x[1] for x in files_with_stat)
            for _, sz, p in files_with_stat:
                if cur_count <= self.max_cache_files and cur_bytes <= self.max_cache_bytes:
                    break
                try:
                    p.unlink(missing_ok=True)
                    cur_count -= 1
                    cur_bytes -= sz
                except Exception:
                    pass
        except Exception:
            pass

    def _write_disk_atomic(self, path: Path, body: bytes) -> None:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_bytes(body)
        os.replace(tmp, path)
        self._mem_index[path.name] = time.time()
        if len(self._mem_index) > 200:
            oldest = sorted(self._mem_index.items(), key=lambda kv: kv[1])[: len(self._mem_index) - 200]
            for k, _ in oldest:
                self._mem_index.pop(k, None)
        self._enforce_disk_lru()

    def _run_with_singleflight_and_semaphore(
        self,
        cache_key: str,
        ttl_sec: float,
        producer: Callable[[], bytes],
        use_semaphore: bool = True,
        ttl_resolver: Optional[Callable[[bytes], float]] = None,
        fetch_timeout_sec: Optional[float] = None,
    ) -> Tuple[int, bytes]:
        cpath = self._cache_file(cache_key)
        cached = self._read_fresh_disk(cpath, ttl_sec, ttl_resolver=ttl_resolver)
        if cached is not None:
            return 200, cached

        eff_timeout = float(fetch_timeout_sec) if fetch_timeout_sec is not None else self.fetch_timeout_sec

        is_owner = False
        with self._sf_lock:
            slot = self._inflight.get(cache_key)
            if slot is None:
                slot = _InFlightSlot()
                self._inflight[cache_key] = slot
                is_owner = True

        if not is_owner:
            slot.event.wait(timeout=eff_timeout + self.semaphore_wait_sec + 1.0)
            return slot.status, slot.body

        acquired = False
        try:
            # 再检查一次磁盘，防止刚释放并发时命中
            cached2 = self._read_fresh_disk(cpath, ttl_sec, ttl_resolver=ttl_resolver)
            if cached2 is not None:
                slot.status, slot.body = 200, cached2
                return 200, cached2

            if use_semaphore:
                acquired = self.sem.acquire(timeout=self.semaphore_wait_sec)
                if not acquired:
                    slot.status = 503
                    slot.body = b'{"error":"busy_retry_later"}'
                    return slot.status, slot.body

            fut = self._executor.submit(producer)
            body = fut.result(timeout=eff_timeout)
            self._write_disk_atomic(cpath, body)
            slot.status, slot.body = 200, body
            return 200, body
        except FuturesTimeoutError:
            slot.status = 504
            slot.body = b'{"error":"upstream_timeout"}'
            return slot.status, slot.body
        except Exception:
            slot.status = 502
            slot.body = b'{"error":"upstream_fetch_failed"}'
            return slot.status, slot.body
        finally:
            if acquired:
                self.sem.release()
            with self._sf_lock:
                self._inflight.pop(cache_key, None)
            slot.event.set()
            if use_semaphore:
                gc.collect()

    def _load_apac_cache_item(self, sym: str) -> Optional[Dict[str, Any]]:
        apac_path = self.root / "apac_ashare_cache.json"
        if not apac_path.exists():
            return None
        try:
            doc = json.loads(apac_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        items = doc.get("items") if isinstance(doc, dict) else None
        if not isinstance(items, dict):
            return None
        row = items.get(sym)
        return row if isinstance(row, dict) else None

    def _build_apac_payload_from_cache(
        self, sym: str, tf: str, cache_item: Dict[str, Any], spec: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        import pandas as pd
        from zenoview_v2_engine import (
            _classify_stage,
            _classify_volume_bar,
            _clean_float,
            _compute_bar_health_and_checkup,
            _resample_daily_to_weekly,
            compute_sr_ladder,
        )

        digits = int(spec.get("decimals", 2))
        daily_rows = cache_item.get("daily_ohlc") if isinstance(cache_item.get("daily_ohlc"), list) else []
        if len(daily_rows) < 5:
            return None

        parsed_daily = []
        for row in daily_rows:
            if not isinstance(row, list) or len(row) < 6:
                continue
            dt_str = str(row[0])[:10]
            try:
                parsed_daily.append((
                    pd.Timestamp(dt_str),
                    float(row[1]),
                    float(row[2]),
                    float(row[3]),
                    float(row[4]),
                    float(row[5] or 0.0),
                ))
            except Exception:
                continue
        if len(parsed_daily) < 5:
            return None

        daily_df = pd.DataFrame(
            [{"open": o, "high": h, "low": l, "close": c, "volume": v} for _, o, h, l, c, v in parsed_daily],
            index=pd.DatetimeIndex([dt for dt, *_ in parsed_daily]),
        ).sort_index()
        sr_ladder = compute_sr_ladder(daily_df, symbol=sym)
        last_day_str = daily_df.index[-1].strftime("%Y-%m-%d")

        close_s = daily_df["close"]
        high_s = daily_df["high"]
        low_s = daily_df["low"]
        open_s = daily_df["open"]
        vol_s = daily_df["volume"]
        ema10_s = close_s.ewm(span=10, adjust=False).mean()
        ema20_s = close_s.ewm(span=20, adjust=False).mean()
        ema50_s = close_s.ewm(span=50, adjust=False).mean()
        ema200_s = close_s.ewm(span=200, adjust=False).mean()
        sma50_s = close_s.rolling(50, min_periods=1).mean()
        sma200_s = close_s.rolling(200, min_periods=1).mean()
        prev_c_s = close_s.shift(1).fillna(open_s)
        tr_s = pd.concat([(high_s - low_s).abs(), (high_s - prev_c_s).abs(), (low_s - prev_c_s).abs()], axis=1).max(axis=1)
        atr14_s = tr_s.rolling(14, min_periods=1).mean()
        adr20_pct = float((((high_s - low_s) / close_s.replace(0, float("nan"))).fillna(0.0) * 100.0).tail(20).mean())
        vol_ma50_s = vol_s.rolling(50, min_periods=1).mean()
        dvol_s = close_s * vol_s
        dvol_ma20_s = dvol_s.rolling(20, min_periods=1).mean()

        if tf == "1d":
            ema10_arr = ema10_s.to_numpy(dtype=float)
            ema20_arr = ema20_s.to_numpy(dtype=float)
            ema50_arr = sma50_s.to_numpy(dtype=float)
            ema200_arr = sma200_s.to_numpy(dtype=float)
            atr14_arr = atr14_s.to_numpy(dtype=float)
            vma50_arr = vol_ma50_s.to_numpy(dtype=float)
            dvma20_arr = dvol_ma20_s.to_numpy(dtype=float)
            bars_out = []
            prev_eval = None
            for i in range(len(daily_df)):
                c_v = float(close_s.iloc[i])
                o_v = float(open_s.iloc[i])
                h_v = float(high_s.iloc[i])
                l_v = float(low_s.iloc[i])
                v_v = float(vol_s.iloc[i])
                dv_v = c_v * v_v
                prv_c = float(close_s.iloc[i - 1]) if i > 0 else o_v
                vc, vt = _classify_volume_bar(c_v, o_v, prv_c, dv_v, float(dvma20_arr[i]))
                ev = _compute_bar_health_and_checkup(
                    i,
                    daily_df,
                    ema10_arr,
                    ema20_arr,
                    ema50_arr,
                    ema200_arr,
                    atr14_arr,
                    vma50_arr,
                    dvma20_arr,
                    None,
                )
                prev_eval = ev
                bars_out.append({
                    "time": daily_df.index[i].strftime("%Y-%m-%d"),
                    "open": _clean_float(o_v, digits),
                    "high": _clean_float(h_v, digits),
                    "low": _clean_float(l_v, digits),
                    "close": _clean_float(c_v, digits),
                    "volume": int(round(v_v)),
                    "dollar_vol": _clean_float(dv_v, 0),
                    "vol_color": vc,
                    "vol_tier": vt,
                    "ema10": _clean_float(ema10_arr[i], digits),
                    "ema20": _clean_float(ema20_arr[i], digits),
                    "ema50": _clean_float(ema50_s.iloc[i], digits),
                    "ema200": _clean_float(ema200_arr[i], digits),
                    "signal": None,
                    "pocket_pivot": False,
                    "health_bands": ev["health_bands"],
                    "checkup": ev["checkup"],
                })
            return {
                "symbol": sym,
                "tf": "1d",
                "signal_daily_only": False,
                "meta": {
                    "name": spec["name"],
                    "currency": spec["currency"],
                    "decimals": digits,
                    "market": spec["market"],
                    "zeno_score": 50,
                    "health": (prev_eval or {}).get("health_bands", {}).get("health", "WATCH"),
                    "stage": int((prev_eval or {}).get("stage", 1)),
                    "adr_20": _clean_float(adr20_pct, 2),
                    "rs_rating": 50,
                },
                "options_wall": None,
                "sr_ladder": sr_ladder,
                "bars": bars_out,
            }

        if tf == "1w":
            wdf = _resample_daily_to_weekly(daily_df)
            wc = wdf["close"]
            wo = wdf["open"]
            wh = wdf["high"]
            wl = wdf["low"]
            wv = wdf["volume"]
            we10 = wc.ewm(span=10, adjust=False).mean()
            we20 = wc.ewm(span=20, adjust=False).mean()
            we50 = wc.ewm(span=50, adjust=False).mean()
            we200 = wc.ewm(span=200, adjust=False).mean()
            wdv = wc * wv
            wma20 = wdv.rolling(20, min_periods=1).mean()
            w_bars = []
            for i in range(len(wdf)):
                cv = float(wc.iloc[i])
                ov = float(wo.iloc[i])
                vv = float(wv.iloc[i])
                prv = float(wc.iloc[i - 1]) if i > 0 else ov
                vc, vt = _classify_volume_bar(cv, ov, prv, cv * vv, float(wma20.iloc[i]))
                w_bars.append({
                    "time": wdf.index[i].strftime("%Y-%m-%d"),
                    "open": _clean_float(ov, digits),
                    "high": _clean_float(wh.iloc[i], digits),
                    "low": _clean_float(wl.iloc[i], digits),
                    "close": _clean_float(cv, digits),
                    "volume": int(round(vv)),
                    "dollar_vol": _clean_float(cv * vv, 0),
                    "vol_color": vc,
                    "vol_tier": vt,
                    "ema10": _clean_float(we10.iloc[i], digits),
                    "ema20": _clean_float(we20.iloc[i], digits),
                    "ema50": _clean_float(we50.iloc[i], digits),
                    "ema200": _clean_float(we200.iloc[i], digits),
                    "signal": None,
                    "pocket_pivot": False,
                    "checkup": {"good": [], "bad": []},
                })
            return {
                "symbol": sym,
                "tf": "1w",
                "signal_daily_only": True,
                "signal_notice": "周线仅展示趋势与成交额，信号请切回日K",
                "signals": [],
                "daily_checkup": [],
                "meta": {
                    "name": spec["name"],
                    "currency": spec["currency"],
                    "decimals": digits,
                    "market": spec["market"],
                    "zeno_score": 50,
                    "health": "WATCH",
                    "stage": 1,
                    "adr_20": _clean_float(adr20_pct, 2),
                    "rs_rating": 50,
                },
                "options_wall": None,
                "sr_ladder": sr_ladder,
                "bars": w_bars,
            }

        # 分时图：直接复用 apac_ashare_cache intraday_5m，零外部请求
        intra_rows = cache_item.get("intraday_5m") if isinstance(cache_item.get("intraday_5m"), list) else []
        intra_bars = []
        tp_vol_sum = 0.0
        vol_sum = 0.0
        for row in intra_rows:
            if not isinstance(row, list) or len(row) < 6:
                continue
            hhmm = str(row[0]).strip()
            ts_str = hhmm if len(hhmm) > 8 else f"{last_day_str} {hhmm}"
            try:
                ov, hv, lv, cv, vv = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5] or 0.0)
                if cv <= 0:
                    continue
                tp_vol_sum += ((hv + lv + cv) / 3.0) * max(0.0, vv)
                vol_sum += max(0.0, vv)
                intra_bars.append({
                    "time": ts_str,
                    "open": _clean_float(ov, digits),
                    "high": _clean_float(hv, digits),
                    "low": _clean_float(lv, digits),
                    "close": _clean_float(cv, digits),
                    "volume": int(round(max(0.0, vv))),
                    "dollar_vol": _clean_float(cv * max(0.0, vv), 0),
                    "vol_color": "NEUTRAL",
                    "signal": None,
                    "pocket_pivot": False,
                    "checkup": {"good": [], "bad": []},
                })
            except Exception:
                continue
        vwap_val = _clean_float(cache_item.get("vwap") or (tp_vol_sum / vol_sum if vol_sum > 0 else float(close_s.iloc[-1])), digits)
        pdh_val = _clean_float(float(high_s.iloc[-2]) if len(high_s) >= 2 else float(high_s.iloc[-1]), digits)
        pdl_val = _clean_float(float(low_s.iloc[-2]) if len(low_s) >= 2 else float(low_s.iloc[-1]), digits)
        return {
            "symbol": sym,
            "tf": tf,
            "signal_daily_only": True,
            "signal_notice": "分时仅展示走势与成交量（亚太本地 5m 快照）",
            "signals": [],
            "daily_checkup": [],
            "intraday_levels": {"vwap": vwap_val, "pdh": pdh_val, "pdl": pdl_val},
            "meta": {
                "name": spec["name"],
                "currency": spec["currency"],
                "decimals": digits,
                "market": spec["market"],
                "zeno_score": 50,
                "health": "WATCH",
                "stage": 1,
                "adr_20": _clean_float(adr20_pct, 2),
                "rs_rating": 50,
            },
            "options_wall": None,
            "sr_ladder": sr_ladder,
            "bars": intra_bars,
        }

    def get_chart_bytes(self, raw_symbol: str, raw_tf: str = "1d", extended: bool = False) -> Tuple[int, bytes]:
        sym = validate_symbol(raw_symbol)
        tf = validate_timeframe(raw_tf)
        if not sym or not tf:
            return 400, b'{"error":"invalid_parameter"}'

        spec = APAC_WHITELIST_SPECS.get(sym)
        is_kr_perp = bool(spec is not None and spec.get("market") == "KR_PERP")
        is_cn_etf_apac = bool(spec is not None and spec.get("market") == "CN_ETF")
        if spec is not None and (not is_kr_perp) and tf not in ("1d", "1w"):
            cache_item = self._load_apac_cache_item(sym)
            if cache_item is not None:
                payload = self._build_apac_payload_from_cache(sym, tf, cache_item, spec)
                if payload is not None:
                    self._remember_sr_ladder(sym, payload.get("sr_ladder"))
                    return 200, _to_json_bytes(payload)

        sym_cn = is_cn_symbol(sym)
        sym_crypto = is_crypto_symbol(sym)
        if sym_crypto or is_kr_perp:
            if tf in ("1d", "1w"):
                ttl = self.chart_1d_ttl_sec if self.chart_1d_ttl_sec != DEFAULT_CHART_1D_TTL_SEC else 300.0
            elif self.chart_intra_ttl_sec != DEFAULT_CHART_INTRA_TTL_SEC:
                ttl = self.chart_intra_ttl_sec
            else:
                ttl = 15.0 if tf in ("1m", "5m") else (30.0 if tf == "15m" else (120.0 if tf == "4h" else 60.0))
        elif (sym_cn or is_cn_etf_apac) and tf not in ("1d", "1w"):
            ttl = DEFAULT_CHART_TTL_BY_TF.get(tf, 300.0)
        elif tf in ("1d", "1w"):
            ttl = self.chart_1d_ttl_sec
        elif self.chart_intra_ttl_sec != DEFAULT_CHART_INTRA_TTL_SEC:
            ttl = self.chart_intra_ttl_sec
        elif sym in BINANCE_US_TRADFI_PERPS and _is_us_overnight_now_et():
            ttl = 20.0 if tf in ("1m", "5m") else (45.0 if tf == "15m" else 90.0)
        else:
            ttl = DEFAULT_CHART_TTL_BY_TF.get(tf, self.chart_intra_ttl_sec)
        key = (
            f"chart_{sym}_{tf}_ext"
            if (
                extended
                and tf not in ("1d", "1w")
                and (not sym_crypto)
                and (not sym_cn)
                and (not is_cn_etf_apac)
                and (spec is None)
                and (not is_apac_symbol(sym))
            )
            else f"chart_{sym}_{tf}"
        )
        eff_extended = key.endswith("_ext")

        def _produce() -> bytes:
            from zenoview_v2_engine import build_chart_payload_v2

            df = None
            spy_close = None
            try:
                if eff_extended:
                    try:
                        df, spy_close = self.chart_fetcher(sym, tf, extended=True)
                    except TypeError:
                        df, spy_close = self.chart_fetcher(sym, tf)
                else:
                    df, spy_close = self.chart_fetcher(sym, tf)
            except Exception:
                if spec is None:
                    raise
                df, spy_close = None, None

            df_len = len(df) if df is not None else 0
            if spec is not None and tf in ("1d", "1w") and df_len < 100:
                cache_item = self._load_apac_cache_item(sym)
                if cache_item is not None:
                    fb_payload = self._build_apac_payload_from_cache(sym, tf, cache_item, spec)
                    if fb_payload is not None:
                        if tf == "1d":
                            self._remember_sr_ladder(sym, fb_payload.get("sr_ladder"))
                        return _to_json_bytes(fb_payload)
                if df is None or df_len == 0:
                    raise RuntimeError(f"APAC daily history unavailable for {sym}")

            if (sym_cn or is_cn_etf_apac or sym_crypto) and (df is None or df_len == 0):
                raise RuntimeError(f"History unavailable for {sym}")

            daily_sr = None if tf == "1d" else self._get_daily_sr_ladder(sym)
            if sym_crypto and tf not in ("1d", "1w"):
                payload = _attach_sr_confluence(_build_crypto_intraday_payload(sym, tf, df, daily_sr), daily_sr)
                return _to_json_bytes(payload)

            if is_kr_perp and tf not in ("1d", "1w"):
                payload = _attach_sr_confluence(_build_kr_perp_intraday_payload(sym, tf, df, spec, daily_sr), daily_sr)
                return _to_json_bytes(payload)

            if (sym_cn or is_cn_etf_apac) and tf not in ("1d", "1w"):
                cn_disp = spec["name"] if is_cn_etf_apac else _get_cn_display_name(sym)
                payload = _attach_sr_confluence(_build_cn_intraday_payload(sym, tf, df, daily_sr, cn_disp), daily_sr)
                return _to_json_bytes(payload)

            crypto_meta = None
            if sym_crypto:
                crypto_name = CRYPTO_DISPLAY_NAMES.get(sym, sym)
                crypto_meta = {
                    "name": crypto_name,
                    "display_name": crypto_name,
                    "currency": "USD",
                    "market": "CRYPTO",
                    "is_etf": False,
                }
                if tf == "1d" and spy_close is None and sym != "BTC-USD":
                    try:
                        spy_close = _get_cached_btc_close(self.ondemand_dir)
                    except Exception:
                        spy_close = None

            cn_meta = None
            if sym_cn or is_cn_etf_apac:
                is_etf = True if is_cn_etf_apac else is_cn_etf_code(sym)
                digits = 3 if is_etf else 2
                cn_name = spec["name"] if is_cn_etf_apac else _get_cn_display_name(sym)
                cn_meta = {
                    "name": cn_name,
                    "display_name": cn_name,
                    "currency": "CNY",
                    "decimals": digits,
                    "market": spec["market"] if is_cn_etf_apac else "CN",
                    "is_etf": is_etf,
                }
                if spy_close is None:
                    spy_close = _get_cached_hs300_close(self.ondemand_dir)

            daily_meta = self._get_daily_meta(sym) if tf != "1d" else None
            override_meta = spec or cn_meta or crypto_meta
            if daily_meta and override_meta:
                merged_meta = {**daily_meta, **override_meta}
            else:
                merged_meta = override_meta or daily_meta

            payload = build_chart_payload_v2(
                sym,
                tf,
                df,
                meta=merged_meta,
                spy_close=spy_close,
                sr_ladder=daily_sr if tf == "1w" else None,
                extended=eff_extended,
            )
            if sym_crypto and isinstance(payload.get("meta"), dict):
                last_c = float(df["close"].iloc[-1])
                c_digits = _crypto_decimals_for_price(last_c)
                c_name = CRYPTO_DISPLAY_NAMES.get(sym, sym)
                payload["meta"]["currency"] = "USD"
                payload["meta"]["decimals"] = c_digits
                payload["meta"]["market"] = "CRYPTO"
                payload["meta"]["is_etf"] = False
                payload["meta"]["name"] = c_name
                payload["meta"]["display_name"] = c_name
                payload["has_options"] = False
                payload["options_wall"] = None
                if c_digits > 2:
                    _apply_crypto_decimals_overlay(payload, df, tf, c_digits)
                if c_digits > 3 and tf == "1d":
                    payload["sr_ladder"] = _compute_crypto_sr_ladder_precise(df, sym, c_digits)
            elif spec is not None and isinstance(payload.get("meta"), dict):
                digits = int(spec.get("decimals", 2))
                payload["meta"]["currency"] = spec["currency"]
                payload["meta"]["decimals"] = digits
                payload["meta"]["market"] = spec["market"]
                _apply_apac_decimals_overlay(payload, df, tf, digits)
            elif sym_cn and isinstance(payload.get("meta"), dict):
                is_etf = is_cn_etf_code(sym)
                digits = 3 if is_etf else 2
                cn_name = _get_cn_display_name(sym)
                payload["meta"]["currency"] = "CNY"
                payload["meta"]["decimals"] = digits
                payload["meta"]["market"] = "CN"
                payload["meta"]["is_etf"] = is_etf
                payload["meta"]["display_name"] = cn_name
                payload["meta"]["name"] = cn_name
                payload["has_options"] = False
                payload["options_wall"] = None
                if digits == 3:
                    _apply_apac_decimals_overlay(payload, df, tf, 3)
                    sr_obj = payload.get("sr_ladder")
                    if isinstance(sr_obj, dict):
                        for k in ("r2", "r1", "s1", "s2", "sl", "short_sl", "poc"):
                            if isinstance(sr_obj.get(k), (int, float)):
                                sr_obj[k] = round(float(sr_obj[k]), 3)
                        for zk in ("hunt_zone", "short_hunt_zone"):
                            if isinstance(sr_obj.get(zk), list) and len(sr_obj[zk]) == 2:
                                sr_obj[zk] = [round(float(sr_obj[zk][0]), 3), round(float(sr_obj[zk][1]), 3)]
            if tf == "1d":
                self._remember_sr_ladder(sym, payload.get("sr_ladder"))
                self._remember_daily_meta(sym, payload.get("meta"))
            elif tf != "1w":
                if sym in BINANCE_US_TRADFI_PERPS and not sym_crypto and not sym_cn and spec is None:
                    _stitch_binance_overnight_bars(payload, sym, tf, daily_sr=daily_sr)
                _attach_sr_confluence(payload, daily_sr)
            return _to_json_bytes(payload)

        return self._run_with_singleflight_and_semaphore(
            key,
            ttl,
            _produce,
            use_semaphore=True,
            fetch_timeout_sec=max(
                self.fetch_timeout_sec,
                16.0 if (is_kr_perp and tf in ("1d", "1w")) else (18.0 if ((sym_cn or is_cn_etf_apac) and tf in ("1d", "1w")) else self.fetch_timeout_sec),
            ),
        )

    def get_options_wall_bytes(self, raw_symbol: str) -> Tuple[int, bytes]:
        sym = validate_symbol(raw_symbol)
        if not sym:
            return 400, b'{"error":"invalid_symbol"}'
        if is_crypto_symbol(sym):
            return 200, _to_json_bytes({
                "symbol": sym,
                "covered": False,
                "has_options": False,
                "market": "CRYPTO",
                "status": "not_applicable",
                "retryable": False,
            })
        if sym in APAC_WHITELIST_SPECS or is_cn_symbol(sym):
            return 200, _to_json_bytes({
                "symbol": sym,
                "has_options": False,
                "status": "not_applicable",
                "retryable": False,
            })
        key = f"options_{sym}"

        def _produce() -> bytes:
            payload = self.options_fetcher(sym)
            return _to_json_bytes(payload)

        return self._run_with_singleflight_and_semaphore(
            key,
            self.options_ttl_sec,
            _produce,
            use_semaphore=True,
            ttl_resolver=lambda raw: _options_payload_ttl(raw, self.options_ttl_sec),
            fetch_timeout_sec=max(self.fetch_timeout_sec, 10.0),
        )

    def _cn_cached_quotes_snapshot(self, syms: List[str]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        disk_cache_path = self.ondemand_dir / "_cn_quotes_cache.json"
        disk_map: Dict[str, Any] = {}
        if disk_cache_path.exists():
            try:
                raw = json.loads(disk_cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    disk_map = raw
            except Exception:
                disk_map = {}
        with _CN_QUOTES_MEM_LOCK:
            for s in syms:
                hit = _CN_QUOTES_MEM.get(s) or disk_map.get(s)
                if isinstance(hit, dict) and hit.get("p"):
                    out[s] = dict(hit)
                    continue
                # 若尚未拉过盘中快照，则从已缓存的 chart_{s}_1d 末尾取最新收盘作为闭市兜底价
                cpath = self._cache_file(f"chart_{s}_1d")
                if cpath.exists():
                    try:
                        cobj = json.loads(cpath.read_bytes().decode("utf-8"))
                        bars = cobj.get("bars") if isinstance(cobj, dict) else None
                        if isinstance(bars, list) and len(bars) >= 1:
                            last_b = bars[-1]
                            prev_b = bars[-2] if len(bars) >= 2 else last_b
                            p_v = float(last_b["close"])
                            pc_v = float(prev_b["close"])
                            chg = round(((p_v / pc_v) - 1.0) * 100.0, 2) if pc_v > 0 else 0.0
                            is_etf = is_cn_etf_code(s)
                            digits = 3 if is_etf else 2
                            out[s] = {
                                "symbol": s,
                                "name": str((cobj.get("meta") or {}).get("display_name") or s),
                                "p": round(p_v, digits),
                                "prev_close": round(pc_v, digits),
                                "c": chg,
                                "currency": "CNY",
                                "decimals": digits,
                                "is_etf": is_etf,
                                "source": "CN_CHART_CACHE",
                            }
                    except Exception:
                        pass
        return out

    def get_cn_quotes_bytes(
        self,
        raw_symbols: str,
        now_utc: Optional[float] = None,
        cn_fetcher: Optional[Callable[[List[str]], Dict[str, Dict[str, Any]]]] = None,
    ) -> Tuple[int, bytes]:
        parts = [p.strip() for p in str(raw_symbols or "").split(",") if p.strip()]
        norms: List[str] = []
        seen = set()
        for p in parts[:60]:
            norm = normalize_cn_symbol(p)
            if norm and norm not in seen:
                seen.add(norm)
                norms.append(norm)
        if not norms:
            return 400, b'{"error":"invalid_cn_symbols"}'

        is_open = is_cn_market_open_cst(now_utc)
        if not is_open:
            # 严格休眠：非北京时间交易时段绝不发起外部实时行情 HTTP 请求
            cached = self._cn_cached_quotes_snapshot(norms)
            return 200, _to_json_bytes({
                "market": "CN",
                "currency": "CNY",
                "market_status": "CLOSED",
                "hibernated": True,
                "count": len(cached),
                "quotes": cached,
            })

        fetcher = cn_fetcher or _fetch_tencent_cn_quotes_batch
        key = "cn_quotes_" + "_".join(sorted(norms)[:15]) + f"_{len(norms)}"

        def _produce() -> bytes:
            fresh = fetcher(norms)
            if fresh:
                with _CN_QUOTES_MEM_LOCK:
                    _CN_QUOTES_MEM.update(fresh)
                    if len(_CN_QUOTES_MEM) > 800:
                        for k in list(_CN_QUOTES_MEM.keys())[:200]:
                            _CN_QUOTES_MEM.pop(k, None)
                    disk_cache_path = self.ondemand_dir / "_cn_quotes_cache.json"
                    try:
                        tmp = disk_cache_path.with_suffix(".tmp")
                        tmp.write_text(
                            json.dumps(_CN_QUOTES_MEM, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8",
                        )
                        os.replace(tmp, disk_cache_path)
                    except Exception:
                        pass
            return _to_json_bytes({
                "market": "CN",
                "currency": "CNY",
                "market_status": "OPEN",
                "hibernated": False,
                "count": len(fresh),
                "quotes": fresh,
            })

        return self._run_with_singleflight_and_semaphore(key, 8.0, _produce, use_semaphore=False)

    def get_quote_bytes(self, raw_symbol: str) -> Tuple[int, bytes]:
        sym = validate_symbol(raw_symbol)
        if not sym:
            return 400, b'{"error":"invalid_symbol"}'
        if is_crypto_symbol(sym):
            key = f"quote_{sym}"
            return self._run_with_singleflight_and_semaphore(
                key,
                8.0,
                lambda: _to_json_bytes(self.crypto_quote_fetcher(sym)),
                use_semaphore=False,
            )
        if is_cn_symbol(sym):
            if not is_cn_market_open_cst():
                snap = self._cn_cached_quotes_snapshot([sym]).get(sym)
                if snap is not None:
                    snap["market_status"] = "CLOSED"
                    return 200, _to_json_bytes(snap)
                return 200, _to_json_bytes({"symbol": sym, "market_status": "CLOSED", "hibernated": True})
            key = f"quote_{sym}"
            def _produce_cn() -> bytes:
                fresh = _fetch_tencent_cn_quotes_batch([sym]).get(sym)
                if not fresh:
                    return _to_json_bytes({"symbol": sym, "error": "quote_unavailable"})
                with _CN_QUOTES_MEM_LOCK:
                    _CN_QUOTES_MEM[sym] = fresh
                return _to_json_bytes(fresh)
            return self._run_with_singleflight_and_semaphore(key, 8.0, _produce_cn, use_semaphore=False)
        if sym in _CRYPTO_RESERVED_TRADFI:
            key = f"quote_{sym}_perp"
            def _produce_kr_perp() -> bytes:
                q = _fetch_binance_fapi_ticker_quote(sym)
                if q is not None:
                    return _to_json_bytes(q)
                return _to_json_bytes(self.quote_fetcher(sym))
            return self._run_with_singleflight_and_semaphore(key, 5.0, _produce_kr_perp, use_semaphore=False)

        if sym in BINANCE_US_TRADFI_PERPS and _is_us_overnight_now_et():
            key = f"quote_{sym}_overnight"
            def _produce_overnight() -> bytes:
                q = _fetch_binance_fapi_ticker_quote(sym)
                if q is not None:
                    return _to_json_bytes(q)
                return _to_json_bytes(self.quote_fetcher(sym))
            return self._run_with_singleflight_and_semaphore(key, 5.0, _produce_overnight, use_semaphore=False)

        key = f"quote_{sym}"

        def _produce() -> bytes:
            payload = self.quote_fetcher(sym)
            return _to_json_bytes(payload)

        return self._run_with_singleflight_and_semaphore(key, self.quote_ttl_sec, _produce, use_semaphore=True)

    def get_live_quotes_v2_bytes(self) -> Tuple[int, bytes]:
        key = "live_quotes_v2"

        def _produce() -> bytes:
            if self.tradfi_fetcher is not None:
                tradfi_q = self.tradfi_fetcher()
            else:
                ex_cache = str(self.ondemand_dir / "_fapi_tradfi_exchange_info.json")
                tmap = fetch_tradfi_symbol_map(cache_path=ex_cache, timeout=4.0)
                tradfi_q = fetch_tradfi_book_tickers(tmap, timeout=4.0)
            payload = build_merged_live_quotes_v2(self.tier1_live_quotes_path, tradfi_q)
            return _to_json_bytes(payload)

        return self._run_with_singleflight_and_semaphore(key, self.live_v2_ttl_sec, _produce, use_semaphore=False)


class _InFlightSlot:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.status: int = 500
        self.body: bytes = b'{"error":"internal"}'
