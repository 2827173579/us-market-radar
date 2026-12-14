# -*- coding: utf-8 -*-
"""
ZenoView (芝诺视界) — 统一免费期权专区后端引擎 (zenoview_options_hub.py)

混合双数据源架构：
1. 美股期权（SPY / QQQ / ^SPX / NVDA / TSLA / MU 等任意美股）：
   - 期权链来源：Yahoo Finance (`yfinance`)，报价延迟约 ~15 分钟；
   - 实时正股价格 S：优先读取本地 `data_cache/live_quotes.json` 实时价格，再用 Black-Scholes 实时重算
     Gamma / Delta / Theta / Vega / 理论参考价及 GEX / Gamma Flip；
   - 合约乘数固定为 100（报价口径 `per_unit`，即每股权利金）。
   - 脏数据兜底：Yahoo 盘前/盘后/周末偶发全 0 OI 或全 0 Bid/Ask 时，保留最近一次有效 OI 快照
     （内存 + 磁盘 LRU 64 文件）并按最新现价 S 重算 GEX，严格零 NaN/Inf。
2. 加密 & 贵金属期权（BTC / ETH / SOL / BNB / XRP / DOGE / XAU 黄金 / XAG 白银）：
   - 数据来源：Binance `eapi.binance.com` 公开期权接口（`/exchangeInfo` + `/mark` + `/ticker` + `/index` + `/openInterest`），
     真·0 延迟实时；
   - 合约乘数严禁写死：动态读取 `exchangeInfo` 的 `unit` 字段（如 BTC/XAU 为 1，XRP 为 100，DOGE 为 1000）；
   - 注意量纲实测：`eapi /openInterest` 返回的 `sumOpenInterest` 已经是**标的物数量**（非张数），
     故 `oi_underlying = sumOpenInterest`，`oi_contracts = sumOpenInterest / unit`；
     而 `/mark` 与 `/ticker` 报价为**每张合约价格（对应 unit 个标的）**（口径 `per_contract`），
     Greeks 为**每 1 个标的物单位**。

缓存与并发保护：
- 按键 TTL 内存缓存 + Single-Flight 去重锁（高并发仅穿透 1 次上游请求）：
  - Binance `exchangeInfo`: 300s
  - Binance `mark` / `ticker` / `index`: 10s
  - Binance `openInterest`: 60s
  - Yahoo 美股期权链: 90s
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

BINANCE_EAPI_BASE = "https://eapi.binance.com"

BINANCE_EXCHANGE_INFO_TTL_SEC = 300.0
BINANCE_LIVE_TTL_SEC = 10.0
BINANCE_OI_TTL_SEC = 60.0
YAHOO_CHAIN_TTL_SEC = 90.0
US_RISK_FREE_RATE = 0.042
CRYPTO_RISK_FREE_RATE = 0.0
MAX_AGG_EXPIRIES_US = 4
MAX_DISK_SNAPSHOT_FILES = 64

US_POPULAR_SYMBOLS: Tuple[Tuple[str, str], ...] = (
    ("SPY", "标普500 ETF"),
    ("QQQ", "纳指100 ETF"),
    ("^SPX", "标普500指数"),
    ("NVDA", "英伟达"),
    ("TSLA", "特斯拉"),
    ("MU", "美光科技"),
    ("AAPL", "苹果"),
    ("AMD", "AMD"),
)

BINANCE_UNIVERSE_SPECS: Tuple[Dict[str, Any], ...] = (
    {"symbol": "BTCUSDT", "asset": "BTC", "name": "比特币期权", "market": "crypto", "default_unit": 1},
    {"symbol": "ETHUSDT", "asset": "ETH", "name": "以太坊期权", "market": "crypto", "default_unit": 1},
    {"symbol": "SOLUSDT", "asset": "SOL", "name": "索拉纳期权", "market": "crypto", "default_unit": 1},
    {"symbol": "BNBUSDT", "asset": "BNB", "name": "币安币期权", "market": "crypto", "default_unit": 1},
    {"symbol": "XRPUSDT", "asset": "XRP", "name": "瑞波币期权", "market": "crypto", "default_unit": 100},
    {"symbol": "DOGEUSDT", "asset": "DOGE", "name": "狗狗币期权", "market": "crypto", "default_unit": 1000},
    {"symbol": "XAUUSDT", "asset": "XAU", "name": "黄金期权", "market": "commodity", "default_unit": 1},
    {"symbol": "XAGUSDT", "asset": "XAG", "name": "白银期权", "market": "commodity", "default_unit": 1},
)

BINANCE_BY_SYMBOL: Dict[str, Dict[str, Any]] = {x["symbol"]: x for x in BINANCE_UNIVERSE_SPECS}

SYMBOL_ALIASES: Dict[str, str] = {
    "BTC": "BTCUSDT",
    "BTC-USD": "BTCUSDT",
    "BTCUSD": "BTCUSDT",
    "ETH": "ETHUSDT",
    "ETH-USD": "ETHUSDT",
    "ETHUSD": "ETHUSDT",
    "SOL": "SOLUSDT",
    "SOL-USD": "SOLUSDT",
    "BNB": "BNBUSDT",
    "BNB-USD": "BNBUSDT",
    "XRP": "XRPUSDT",
    "XRP-USD": "XRPUSDT",
    "DOGE": "DOGEUSDT",
    "DOGE-USD": "DOGEUSDT",
    "XAU": "XAUUSDT",
    "GOLD": "XAUUSDT",
    "XAG": "XAGUSDT",
    "SILVER": "XAGUSDT",
    "SPX": "^SPX",
    "NDX": "^NDX",
    "RUT": "^RUT",
    "VIX": "^VIX",
}

US_SYMBOL_RE = re.compile(r"^\^?[A-Z]{1,6}(?:[.-][A-Z]{1,2})?$")
CN_LIKE_RE = re.compile(r"^(?:SH|SZ|BJ)?\d{6}(?:\.(?:SS|SZ|BJ))?$", re.IGNORECASE)
EXPIRY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SQRT_2PI = math.sqrt(2.0 * math.pi)
_SQRT_2 = math.sqrt(2.0)


def _finite_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except Exception:
        return default


def _round_clean(val: Any, digits: int = 4, default: float = 0.0) -> float:
    f = _finite_float(val, default)
    return round(f, digits)


def _round_opt(val: Any, digits: int = 4) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, digits)
    except Exception:
        return None


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    if abs(x) > 40.0:
        return 0.0
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def bs_price_and_greeks(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    side: str,
    r: float = 0.0,
) -> Dict[str, float]:
    """
    标准 Black-Scholes 欧式期权定价与 Greeks（按 1 单位标的物口径）：
    - price: 理论权利金（每股 / 每 1 个标的）
    - delta: Call in [0, 1], Put in [-1, 0]
    - gamma: dDelta / dS（与 Call/Put 同值）
    - theta: 每日时间价值衰减（/ 365）
    - vega: 隐含波动率变动 1%（0.01）对应的价格变化（/ 100）
    """
    s = max(1e-9, float(spot))
    k = max(1e-9, float(strike))
    t = max(1.0 / (365.0 * 24.0), float(t_years))
    sigma = max(0.005, min(5.0, float(iv)))
    is_call = str(side or "C").upper().startswith("C")

    sqrt_t = math.sqrt(t)
    sig_sqrt_t = sigma * sqrt_t
    d1 = (math.log(s / k) + (r + 0.5 * sigma * sigma) * t) / sig_sqrt_t
    d2 = d1 - sig_sqrt_t
    disc = math.exp(-r * t)
    pdf_d1 = _norm_pdf(d1)

    if is_call:
        nd1 = _norm_cdf(d1)
        nd2 = _norm_cdf(d2)
        price = max(0.0, s * nd1 - k * disc * nd2)
        delta = nd1
        theta_annual = -(s * pdf_d1 * sigma) / (2.0 * sqrt_t) - r * k * disc * nd2
    else:
        n_neg_d1 = _norm_cdf(-d1)
        n_neg_d2 = _norm_cdf(-d2)
        price = max(0.0, k * disc * n_neg_d2 - s * n_neg_d1)
        delta = _norm_cdf(d1) - 1.0
        theta_annual = -(s * pdf_d1 * sigma) / (2.0 * sqrt_t) + r * k * disc * n_neg_d2

    gamma = pdf_d1 / (s * sig_sqrt_t)
    theta_daily = theta_annual / 365.0
    vega_1pct = (s * pdf_d1 * sqrt_t) / 100.0

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta": theta_daily,
        "vega": vega_1pct,
    }


def _implied_vol_bisect(
    target_price: float,
    spot: float,
    strike: float,
    t_years: float,
    side: str,
    r: float,
) -> Optional[float]:
    if target_price <= 0 or spot <= 0 or strike <= 0:
        return None
    is_call = str(side).upper().startswith("C")
    disc = math.exp(-r * max(1.0 / (365.0 * 24.0), t_years))
    intrinsic = max(0.0, (spot - strike * disc) if is_call else (strike * disc - spot))
    if target_price <= intrinsic * 1.0001:
        return None
    lo, hi = 0.02, 4.0
    for _ in range(24):
        mid = 0.5 * (lo + hi)
        val = bs_price_and_greeks(spot, strike, t_years, mid, side, r=r)["price"]
        if abs(val - target_price) < 1e-4:
            return mid
        if val > target_price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


class _SingleFlightTTLCache:
    """线程安全的 TTL + Single-Flight 并发去重内存缓存。"""

    def __init__(self, clock: Callable[[], float] = time.time, max_entries: int = 256) -> None:
        self._clock = clock
        self._max_entries = max(16, int(max_entries))
        self._data_lock = threading.Lock()
        self._entries: Dict[str, Tuple[float, Any]] = {}
        self._key_locks: Dict[str, threading.Lock] = {}

    def _get_key_lock(self, key: str) -> threading.Lock:
        with self._data_lock:
            lk = self._key_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._key_locks[key] = lk
            return lk

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._entries.items() if exp <= now]
        for k in expired:
            self._entries.pop(k, None)
        if len(self._entries) > self._max_entries:
            oldest = sorted(self._entries.items(), key=lambda kv: kv[1][0])
            for k, _ in oldest[: len(self._entries) - self._max_entries]:
                self._entries.pop(k, None)

    def get_or_load(self, key: str, ttl_sec: float, loader: Callable[[], Any]) -> Any:
        now = float(self._clock())
        with self._data_lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] > now:
                return cached[1]

        key_lock = self._get_key_lock(key)
        with key_lock:
            now_inner = float(self._clock())
            with self._data_lock:
                cached = self._entries.get(key)
                if cached is not None and cached[0] > now_inner:
                    return cached[1]

            val = loader()
            now_done = float(self._clock())
            with self._data_lock:
                self._prune_locked(now_done)
                self._entries[key] = (now_done + max(0.0, float(ttl_sec)), val)
            return val


def resolve_options_symbol(raw_symbol: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    解析并校验期权标的：
    返回 (canonical_symbol, adapter ('binance' | 'yahoo'), error_code)
    """
    s = str(raw_symbol or "").strip().upper()
    if not s:
        return None, None, "empty_symbol"
    if ".." in s or "/" in s or "\\" in s:
        return None, None, "invalid_symbol"

    s = SYMBOL_ALIASES.get(s, s)
    if s in BINANCE_BY_SYMBOL:
        return s, "binance", None

    if CN_LIKE_RE.match(s) or s in ("SAMSUNG", "SKHYNIX", "HSTECH"):
        return None, None, "unsupported_market"

    if s.endswith(("USDT", "-USD")) and s not in BINANCE_BY_SYMBOL:
        return None, None, "unsupported_crypto"

    if US_SYMBOL_RE.match(s):
        return s, "yahoo", None

    return None, None, "invalid_symbol"


def _compute_ny_dte_days(expiry_str: str, now_ts: float) -> float:
    try:
        ny_tz = ZoneInfo("America/New_York")
        exp_date = datetime.strptime(expiry_str, "%Y-%m-%d").date()
        exp_dt = datetime(exp_date.year, exp_date.month, exp_date.day, 16, 0, tzinfo=ny_tz)
        now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone(ny_tz)
        diff_days = (exp_dt - now_dt).total_seconds() / 86400.0
        return max(1.0 / 24.0, diff_days)
    except Exception:
        return 1.0


def _compute_binance_dte_days(expiry_ms: int, expiry_str: str, now_ts: float) -> float:
    if expiry_ms > 0:
        diff_days = ((expiry_ms / 1000.0) - now_ts) / 86400.0
        return max(1.0 / 24.0, diff_days)
    try:
        exp_dt = datetime.strptime(expiry_str, "%Y-%m-%d").replace(hour=8, minute=0, tzinfo=timezone.utc)
        diff_days = (exp_dt.timestamp() - now_ts) / 86400.0
        return max(1.0 / 24.0, diff_days)
    except Exception:
        return 1.0


def _format_expiry_label(expiry_str: str, dte_days: float) -> str:
    mmdd = expiry_str[5:] if len(expiry_str) >= 10 else expiry_str
    d_label = max(0, int(round(dte_days)))
    return f"{mmdd} ({d_label}D)"


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_max_pain(strikes_oi: Dict[float, Tuple[float, float]]) -> Optional[float]:
    """
    在所有行权价上寻找使期权买方到期总内在价值最小（卖方/做市商赔付最小）的行权价：
    loss(P) = Σ max(0, P - K) * Call_OI_Underlying + Σ max(0, K - P) * Put_OI_Underlying
    """
    candidates = sorted(k for k, (coi, poi) in strikes_oi.items() if (coi > 0 or poi > 0))
    if not candidates:
        return None
    best_strike = candidates[0]
    best_loss: Optional[float] = None
    for p in candidates:
        loss = 0.0
        for k, (coi, poi) in strikes_oi.items():
            if coi > 0 and p > k:
                loss += (p - k) * coi
            if poi > 0 and k > p:
                loss += (k - p) * poi
        if best_loss is None or loss < best_loss:
            best_loss = loss
            best_strike = p
    return best_strike


def _compute_gamma_flip(
    gex_components: List[Dict[str, float]],
    spot: float,
    r: float,
) -> Optional[float]:
    """
    在现价上下合理网格上用 Black-Scholes 重算总 Net GEX(S_grid)，
    线性插值寻找距离现价 S 最近的过零点作为 Gamma Flip。
    每条 component 含: strike, t_years, iv, call_oi_u, put_oi_u
    """
    if spot <= 0 or not gex_components:
        return None
    low = spot * 0.80
    high = spot * 1.20
    n_grid = 41
    step = (high - low) / (n_grid - 1)
    if step <= 0:
        return None

    grid_s = [low + i * step for i in range(n_grid)]
    grid_net: List[float] = []
    for s_val in grid_s:
        total_net = 0.0
        s2_01 = s_val * s_val * 0.01
        for comp in gex_components:
            gamma = bs_price_and_greeks(
                s_val,
                comp["strike"],
                comp["t_years"],
                comp["iv"],
                "C",
                r=r,
            )["gamma"]
            total_net += (comp["call_oi_u"] - comp["put_oi_u"]) * gamma * s2_01
        grid_net.append(total_net)

    crossings: List[float] = []
    for i in range(len(grid_s) - 1):
        g0 = grid_net[i]
        g1 = grid_net[i + 1]
        if g0 == 0.0:
            crossings.append(grid_s[i])
        elif (g0 < 0.0 < g1) or (g0 > 0.0 > g1):
            frac = abs(g0) / (abs(g0) + abs(g1))
            crossings.append(grid_s[i] + frac * (grid_s[i + 1] - grid_s[i]))

    if not crossings:
        return None
    return min(crossings, key=lambda x: abs(x - spot))


def _pick_walls_from_rows(
    strike_rows: List[Dict[str, Any]],
    spot: float,
) -> Tuple[Optional[float], Optional[float]]:
    """
    Call Wall: 优先取 strike >= 0.95*spot 区间内 call_gex 最大值（若全 0 回退 call_oi 最大；无候选则全量取最大）。
    Put Wall:  优先取 strike <= 1.05*spot 区间内 abs(put_gex) 最大值（若全 0 回退 put_oi 最大；无候选则全量取最大）。
    """
    if not strike_rows:
        return None, None

    c_band = [r for r in strike_rows if r["strike"] >= spot * 0.95 and (r["call_gex"] > 0 or r["call_oi"] > 0)]
    if not c_band:
        c_band = [r for r in strike_rows if r["call_gex"] > 0 or r["call_oi"] > 0]
    call_wall = None
    if c_band:
        best_c = max(c_band, key=lambda r: (r["call_gex"], r["call_oi"]))
        call_wall = best_c["strike"]

    p_band = [r for r in strike_rows if r["strike"] <= spot * 1.05 and (abs(r["put_gex"]) > 0 or r["put_oi"] > 0)]
    if not p_band:
        p_band = [r for r in strike_rows if abs(r["put_gex"]) > 0 or r["put_oi"] > 0]
    put_wall = None
    if p_band:
        best_p = max(p_band, key=lambda r: (abs(r["put_gex"]), r["put_oi"]))
        put_wall = best_p["strike"]

    return call_wall, put_wall


def _price_digits_for_spot(spot: float) -> int:
    if spot >= 100.0:
        return 2
    if spot >= 1.0:
        return 3
    return 4


def _focus_strike_rows(rows: List[Dict[str, Any]], spot: float, max_rows: int = 44) -> List[Dict[str, Any]]:
    if len(rows) <= max_rows or spot <= 0:
        return rows
    band = [r for r in rows if spot * 0.72 <= r["strike"] <= spot * 1.28]
    if len(band) >= 12:
        rows = band
    if len(rows) <= max_rows:
        return rows
    ranked_top = sorted(
        rows,
        key=lambda r: (abs(r["call_gex"]) + abs(r["put_gex"]), r["call_oi"] + r["put_oi"]),
        reverse=True,
    )[:max_rows]
    ranked_top.sort(key=lambda r: r["strike"])
    return ranked_top


class OptionsHubEngine:
    """
    ZenoView 统一免费期权专区后端引擎。
    支持可注入时钟与 fetcher，便于全量单元测试覆盖。
    """

    def __init__(
        self,
        cache_dir: str = "",
        clock: Optional[Callable[[], float]] = None,
        http_get_json: Optional[Callable[[str], Any]] = None,
        yf_ticker_factory: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.cache_dir = os.path.realpath(cache_dir) if cache_dir else ""
        self._clock: Callable[[], float] = clock or time.time
        self._http_get_json = http_get_json or self._default_http_get_json
        self._yf_ticker_factory = yf_ticker_factory or self._default_yf_ticker_factory
        self._ttl_cache = _SingleFlightTTLCache(clock=self._clock, max_entries=256)

        self._live_lock = threading.Lock()
        self._live_mtime: float = -1.0
        self._live_prices: Dict[str, float] = {}

        self._snap_lock = threading.Lock()
        self._mem_snapshots: Dict[str, Dict[str, Any]] = {}
        self._snap_dir = os.path.join(self.cache_dir, "options_hub_snapshots") if self.cache_dir else ""

    @staticmethod
    def _default_http_get_json(url: str) -> Any:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (ZenoViewOptionsHub/1.0)",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    @staticmethod
    def _default_yf_ticker_factory(yf_symbol: str) -> Any:
        import yfinance as yf

        return yf.Ticker(yf_symbol)

    def _read_live_us_spot(self, symbol: str) -> Optional[float]:
        if not self.cache_dir:
            return None
        path = os.path.join(self.cache_dir, "live_quotes.json")
        if not os.path.exists(path):
            return None
        try:
            st_mtime = float(os.stat(path).st_mtime)
        except OSError:
            return None

        with self._live_lock:
            if st_mtime != self._live_mtime:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                    q = doc.get("q") if isinstance(doc, dict) else {}
                    parsed: Dict[str, float] = {}
                    if isinstance(q, dict):
                        for k, row in q.items():
                            if isinstance(row, dict):
                                p = _finite_float(row.get("p"), 0.0)
                                if p > 0:
                                    parsed[str(k).strip().upper()] = p
                    self._live_prices = parsed
                    self._live_mtime = st_mtime
                except Exception:
                    return None
            clean = symbol.lstrip("^").upper()
            return self._live_prices.get(symbol.upper()) or self._live_prices.get(clean)

    def _snapshot_path(self, key: str) -> str:
        safe = re.sub(r"[^A-Z0-9_\-.]", "_", key.upper())
        return os.path.join(self._snap_dir, f"{safe}.json")

    def _save_valid_snapshot(self, key: str, snapshot_data: Dict[str, Any]) -> None:
        with self._snap_lock:
            self._mem_snapshots[key] = snapshot_data
            if len(self._mem_snapshots) > MAX_DISK_SNAPSHOT_FILES:
                oldest_k = next(iter(self._mem_snapshots))
                self._mem_snapshots.pop(oldest_k, None)
        if not self._snap_dir:
            return
        try:
            os.makedirs(self._snap_dir, exist_ok=True)
            target = self._snapshot_path(key)
            tmp = f"{target}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot_data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, target)
            files = sorted(
                Path(self._snap_dir).glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[MAX_DISK_SNAPSHOT_FILES:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    def _load_valid_snapshot(self, key: str) -> Optional[Dict[str, Any]]:
        with self._snap_lock:
            snap = self._mem_snapshots.get(key)
            if snap is not None:
                return snap
        if not self._snap_dir:
            return None
        path = self._snapshot_path(key)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            if isinstance(doc, dict):
                with self._snap_lock:
                    self._mem_snapshots[key] = doc
                return doc
        except Exception:
            return None
        return None

    # ------------------------------------------------------------------
    # Binance eapi adapter
    # ------------------------------------------------------------------
    def _get_binance_exchange_info(self) -> Dict[str, Any]:
        return self._ttl_cache.get_or_load(
            "binance:exchangeInfo",
            BINANCE_EXCHANGE_INFO_TTL_SEC,
            lambda: self._http_get_json(f"{BINANCE_EAPI_BASE}/eapi/v1/exchangeInfo"),
        )

    def _get_binance_marks(self) -> Dict[str, Dict[str, Any]]:
        def _load() -> Dict[str, Dict[str, Any]]:
            raw = self._http_get_json(f"{BINANCE_EAPI_BASE}/eapi/v1/mark")
            out: Dict[str, Dict[str, Any]] = {}
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("symbol"):
                        out[str(item["symbol"])] = item
            return out

        return self._ttl_cache.get_or_load("binance:mark", BINANCE_LIVE_TTL_SEC, _load)

    def _get_binance_tickers(self) -> Dict[str, Dict[str, Any]]:
        def _load() -> Dict[str, Dict[str, Any]]:
            raw = self._http_get_json(f"{BINANCE_EAPI_BASE}/eapi/v1/ticker")
            out: Dict[str, Dict[str, Any]] = {}
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("symbol"):
                        out[str(item["symbol"])] = item
            return out

        return self._ttl_cache.get_or_load("binance:ticker", BINANCE_LIVE_TTL_SEC, _load)

    def _get_binance_index(self, underlying: str) -> float:
        def _load() -> float:
            raw = self._http_get_json(f"{BINANCE_EAPI_BASE}/eapi/v1/index?underlying={underlying}")
            if isinstance(raw, dict):
                return _finite_float(raw.get("indexPrice"), 0.0)
            return 0.0

        return float(self._ttl_cache.get_or_load(f"binance:index:{underlying}", BINANCE_LIVE_TTL_SEC, _load))

    def _get_binance_open_interest(self, asset: str, yymmdd: str) -> Dict[str, float]:
        def _load() -> Dict[str, float]:
            raw = self._http_get_json(
                f"{BINANCE_EAPI_BASE}/eapi/v1/openInterest?underlyingAsset={asset}&expiration={yymmdd}"
            )
            out: Dict[str, float] = {}
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("symbol"):
                        out[str(item["symbol"])] = max(0.0, _finite_float(item.get("sumOpenInterest"), 0.0))
            return out

        return self._ttl_cache.get_or_load(f"binance:oi:{asset}:{yymmdd}", BINANCE_OI_TTL_SEC, _load)

    def _fetch_universe(self) -> Dict[str, Any]:
        unit_by_underlying: Dict[str, int] = {}
        try:
            ex = self._get_binance_exchange_info()
            for sym_obj in ex.get("optionSymbols") or []:
                if isinstance(sym_obj, dict) and sym_obj.get("underlying"):
                    u_val = int(round(_finite_float(sym_obj.get("unit"), 0.0)))
                    if u_val > 0:
                        unit_by_underlying[str(sym_obj["underlying"])] = u_val
        except Exception:
            pass

        us_list = [{"symbol": sym, "name": name, "market": "us"} for sym, name in US_POPULAR_SYMBOLS]
        crypto_list = []
        commodity_list = []
        for spec in BINANCE_UNIVERSE_SPECS:
            item = {
                "symbol": spec["symbol"],
                "name": spec["name"],
                "market": spec["market"],
                "unit": unit_by_underlying.get(spec["symbol"], spec["default_unit"]),
            }
            if spec["market"] == "crypto":
                crypto_list.append(item)
            else:
                commodity_list.append(item)

        return {
            "ok": True,
            "us": us_list,
            "crypto": crypto_list,
            "commodity": commodity_list,
        }

    def get_universe_bytes(self) -> Tuple[int, bytes]:
        doc = self._fetch_universe()
        return 200, json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def _build_binance_hub(
        self,
        symbol: str,
        requested_expiry: str = "",
        mode: str = "single",
    ) -> Tuple[int, Dict[str, Any]]:
        now_ts = float(self._clock())
        spec = BINANCE_BY_SYMBOL[symbol]
        asset = spec["asset"]

        ex = self._get_binance_exchange_info()
        all_syms = [
            s
            for s in (ex.get("optionSymbols") or [])
            if isinstance(s, dict)
            and str(s.get("underlying") or "") == symbol
            and str(s.get("status") or "TRADING").upper() == "TRADING"
            and int(_finite_float(s.get("expiryDate"), 0.0)) > int((now_ts - 60.0) * 1000)
        ]
        if not all_syms:
            return 200, {
                "ok": False,
                "has_options": False,
                "symbol": symbol,
                "display_name": spec["name"],
                "market": spec["market"],
                "source": "binance_eapi",
                "error": "no_active_contracts",
                "message": f"{symbol} 当前无可交易期权合约",
            }

        # 动态读取 exchangeInfo 的 unit（严禁写死）
        unit_candidates = [
            _finite_float(s.get("unit"), 0.0) for s in all_syms if _finite_float(s.get("unit"), 0.0) > 0
        ]
        unit = unit_candidates[0] if unit_candidates else float(spec["default_unit"])

        marks = self._get_binance_marks()
        tickers = self._get_binance_tickers()
        spot = self._get_binance_index(symbol)
        if spot <= 0:
            # 回退 ticker.exercisePrice
            for s in all_syms:
                t_row = tickers.get(str(s.get("symbol")))
                if t_row:
                    ep = _finite_float(t_row.get("exercisePrice"), 0.0)
                    if ep > 0:
                        spot = ep
                        break
        if spot <= 0:
            return 502, {
                "ok": False,
                "has_options": False,
                "symbol": symbol,
                "error": "invalid_spot",
                "message": f"{symbol} 无法获取有效现价",
            }

        # 按 YYMMDD 分组整理到期日
        exp_meta_map: Dict[str, Tuple[str, int]] = {}
        for s in all_syms:
            sym_name = str(s.get("symbol") or "")
            parts = sym_name.split("-")
            if len(parts) < 4:
                continue
            yymmdd = parts[1]
            iso_exp = f"20{yymmdd[:2]}-{yymmdd[2:4]}-{yymmdd[4:6]}"
            exp_ms = int(_finite_float(s.get("expiryDate"), 0.0))
            exp_meta_map[iso_exp] = (yymmdd, exp_ms)

        sorted_isos = sorted(exp_meta_map.keys())
        expirations: List[Dict[str, Any]] = []
        for iso_exp in sorted_isos:
            yymmdd, exp_ms = exp_meta_map[iso_exp]
            dte = _compute_binance_dte_days(exp_ms, iso_exp, now_ts)
            expirations.append({"expiry": iso_exp, "dte": round(dte, 2), "label": _format_expiry_label(iso_exp, dte)})

        if requested_expiry and requested_expiry in exp_meta_map:
            chain_expiry = requested_expiry
        else:
            # 优先挑 dte >= 1 天的最近主力周期，没有就选第 1 个
            later = [e["expiry"] for e in expirations if e["dte"] >= 0.8]
            chain_expiry = later[0] if later else sorted_isos[0]

        agg_mode = "all" if str(mode or "").lower() == "all" else "single"
        target_isos = sorted_isos if agg_mode == "all" else [chain_expiry]

        # 并发拉取目标到期日 OI（已内置 60s 缓存 + single-flight）
        oi_by_symbol: Dict[str, float] = {}
        target_yymmdds = [exp_meta_map[iso_e][0] for iso_e in target_isos]
        if len(target_yymmdds) == 1:
            oi_by_symbol.update(self._get_binance_open_interest(asset, target_yymmdds[0]))
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(target_yymmdds))) as pool:
                futs = [pool.submit(self._get_binance_open_interest, asset, ymd) for ymd in target_yymmdds]
                for fut in futs:
                    try:
                        oi_by_symbol.update(fut.result())
                    except Exception:
                        pass

        target_set = set(target_isos)
        p_digits = _price_digits_for_spot(spot)
        strike_agg: Dict[float, Dict[str, Any]] = {}
        strikes_oi_for_pain: Dict[float, Tuple[float, float]] = {}
        gex_components: List[Dict[str, float]] = []
        contracts_out: List[Dict[str, Any]] = []

        total_call_oi_u = 0.0
        total_put_oi_u = 0.0
        total_call_vol_u = 0.0
        total_put_vol_u = 0.0
        call_gex_total = 0.0
        put_gex_total = 0.0

        for s in all_syms:
            csym = str(s.get("symbol") or "")
            parts = csym.split("-")
            if len(parts) < 4:
                continue
            yymmdd = parts[1]
            iso_exp = f"20{yymmdd[:2]}-{yymmdd[2:4]}-{yymmdd[4:6]}"
            if iso_exp not in target_set:
                continue

            side_raw = str(s.get("side") or "").upper()
            side = "C" if side_raw.startswith("C") else "P"
            strike = _finite_float(s.get("strikePrice"), 0.0)
            if strike <= 0:
                continue
            c_unit = _finite_float(s.get("unit"), unit)
            if c_unit <= 0:
                c_unit = unit

            exp_ms = int(_finite_float(s.get("expiryDate"), 0.0))
            dte_days = _compute_binance_dte_days(exp_ms, iso_exp, now_ts)
            t_years = max(1.0 / (365.0 * 24.0), dte_days / 365.0)

            m_row = marks.get(csym, {})
            t_row = tickers.get(csym, {})

            mark_iv = _finite_float(m_row.get("markIV"), 0.0)
            if mark_iv <= 0.005 or mark_iv > 5.0:
                mark_iv = 0.65

            mark_price = max(0.0, _finite_float(m_row.get("markPrice"), 0.0))
            bid = max(0.0, _finite_float(t_row.get("bidPrice"), 0.0))
            ask = max(0.0, _finite_float(t_row.get("askPrice"), 0.0))
            last = max(0.0, _finite_float(t_row.get("lastPrice"), 0.0))
            vol_u = max(0.0, _finite_float(t_row.get("volume"), 0.0))

            # 实测 /eapi/v1/openInterest 返回的 sumOpenInterest 已是标的物数量（非张数）
            oi_u = max(0.0, _finite_float(oi_by_symbol.get(csym), 0.0))
            oi_contracts = oi_u / c_unit

            bs = bs_price_and_greeks(spot, strike, t_years, mark_iv, side, r=CRYPTO_RISK_FREE_RATE)
            delta = _finite_float(m_row.get("delta"), bs["delta"])
            gamma = max(0.0, _finite_float(m_row.get("gamma"), bs["gamma"]))
            theta = _finite_float(m_row.get("theta"), bs["theta"])
            vega = _finite_float(m_row.get("vega"), bs["vega"])
            theo_mark_contract = bs["price"] * c_unit
            if mark_price <= 0:
                mark_price = theo_mark_contract

            # 统一 GEX 公式：± (oi_contracts * c_unit * gamma_per_unit) * S^2 * 0.01
            # 因为 oi_contracts * c_unit == oi_u，所以不同 unit 标的量纲完全一致（USD per 1% move）
            gex_mag = (oi_contracts * c_unit * gamma) * (spot * spot) * 0.01
            signed_gex = gex_mag if side == "C" else -gex_mag

            slot = strike_agg.setdefault(
                strike,
                {
                    "strike": round(strike, p_digits),
                    "call_oi": 0.0,
                    "put_oi": 0.0,
                    "call_vol": 0.0,
                    "put_vol": 0.0,
                    "call_gex": 0.0,
                    "put_gex": 0.0,
                    "net_gex": 0.0,
                },
            )
            prev_c, prev_p = strikes_oi_for_pain.get(strike, (0.0, 0.0))
            if side == "C":
                slot["call_oi"] += oi_u
                slot["call_vol"] += vol_u
                slot["call_gex"] += signed_gex
                total_call_oi_u += oi_u
                total_call_vol_u += vol_u
                call_gex_total += signed_gex
                strikes_oi_for_pain[strike] = (prev_c + oi_u, prev_p)
                gex_components.append(
                    {"strike": strike, "t_years": t_years, "iv": mark_iv, "call_oi_u": oi_u, "put_oi_u": 0.0}
                )
            else:
                slot["put_oi"] += oi_u
                slot["put_vol"] += vol_u
                slot["put_gex"] += signed_gex
                total_put_oi_u += oi_u
                total_put_vol_u += vol_u
                put_gex_total += signed_gex
                strikes_oi_for_pain[strike] = (prev_c, prev_p + oi_u)
                gex_components.append(
                    {"strike": strike, "t_years": t_years, "iv": mark_iv, "call_oi_u": 0.0, "put_oi_u": oi_u}
                )

            c_min_qty = max(0.001, _finite_float(s.get("minQty"), 0.01))
            if iso_exp == chain_expiry:
                contracts_out.append(
                    {
                        "contract_symbol": csym,
                        "expiry": iso_exp,
                        "dte": round(dte_days, 2),
                        "side": side,
                        "strike": round(strike, p_digits),
                        "bid": _round_clean(bid, max(2, p_digits)),
                        "ask": _round_clean(ask, max(2, p_digits)),
                        "last": _round_clean(last, max(2, p_digits)),
                        "mark": _round_clean(mark_price, max(2, p_digits)),
                        "theo_mark": _round_clean(theo_mark_contract, max(2, p_digits)),
                        "iv": _round_clean(mark_iv, 4),
                        "delta": _round_clean(delta, 4),
                        "gamma": _round_clean(gamma, 6),
                        "theta": _round_clean(theta, 5),
                        "vega": _round_clean(vega, 5),
                        "oi": _round_clean(oi_contracts, 2),
                        "oi_underlying": _round_clean(oi_u, 2),
                        "volume": _round_clean(vol_u, 2),
                        "gex": _round_clean(signed_gex, 2),
                        "contract_multiplier": int(round(c_unit)) if abs(c_unit - round(c_unit)) < 1e-6 else c_unit,
                        "min_qty": c_min_qty,
                        "price_quote_basis": "per_contract",
                    }
                )

        strike_rows: List[Dict[str, Any]] = []
        for st_k in sorted(strike_agg.keys()):
            r_obj = strike_agg[st_k]
            c_g = r_obj["call_gex"]
            p_g = r_obj["put_gex"]
            strike_rows.append(
                {
                    "strike": r_obj["strike"],
                    "call_oi": _round_clean(r_obj["call_oi"], 2),
                    "put_oi": _round_clean(r_obj["put_oi"], 2),
                    "call_vol": _round_clean(r_obj["call_vol"], 2),
                    "put_vol": _round_clean(r_obj["put_vol"], 2),
                    "call_gex": _round_clean(c_g, 2),
                    "put_gex": _round_clean(p_g, 2),
                    "net_gex": _round_clean(c_g + p_g, 2),
                }
            )

        call_wall, put_wall = _pick_walls_from_rows(strike_rows, spot)
        max_pain = _compute_max_pain(strikes_oi_for_pain)
        gamma_flip = _compute_gamma_flip(gex_components, spot, r=CRYPTO_RISK_FREE_RATE)
        net_gex_total = call_gex_total + put_gex_total

        # ATM IV & Expected Move (以 chain_expiry 合约计算)
        atm_iv, exp_move_pct, exp_move_abs = _compute_atm_stats(contracts_out, spot, unit, price_quote_basis="per_contract")
        contracts_out.sort(key=lambda c: (c["strike"], 0 if c["side"] == "C" else 1))

        focused_strikes = _focus_strike_rows(strike_rows, spot)
        unit_display = int(round(unit)) if abs(unit - round(unit)) < 1e-6 else unit

        return 200, {
            "ok": True,
            "has_options": True,
            "symbol": symbol,
            "display_name": spec["name"],
            "market": spec["market"],
            "source": "binance_eapi",
            "spot": _round_clean(spot, p_digits),
            "spot_source": "binance_index",
            "mode": agg_mode,
            "selected_expiry": "all" if agg_mode == "all" else chain_expiry,
            "chain_expiry": chain_expiry,
            "expirations": expirations,
            "contract_multiplier": unit_display,
            "price_quote_basis": "per_contract",
            "summary": {
                "call_wall": _round_opt(call_wall, p_digits),
                "put_wall": _round_opt(put_wall, p_digits),
                "gamma_flip": _round_opt(gamma_flip, p_digits),
                "max_pain": _round_opt(max_pain, p_digits),
                "net_gex_total": _round_clean(net_gex_total, 2),
                "call_gex_total": _round_clean(call_gex_total, 2),
                "put_gex_total": _round_clean(put_gex_total, 2),
                "gamma_regime": "positive" if net_gex_total >= 0 else "negative",
                "total_call_oi": _round_clean(total_call_oi_u, 2),
                "total_put_oi": _round_clean(total_put_oi_u, 2),
                "pcr_oi": _round_opt(total_put_oi_u / total_call_oi_u, 2) if total_call_oi_u > 0 else None,
                "pcr_vol": _round_opt(total_put_vol_u / total_call_vol_u, 2) if total_call_vol_u > 0 else None,
                "atm_iv": atm_iv,
                "expected_move_pct": exp_move_pct,
                "expected_move_abs": exp_move_abs,
            },
            "strikes": focused_strikes,
            "contracts": contracts_out,
            "meta": {
                "is_realtime": True,
                "delay_badge": "币安 eapi 0延迟实时",
                "updated_at_utc": _utc_iso(now_ts),
                "cache_ttl_sec": int(BINANCE_LIVE_TTL_SEC),
                "snapshot_fallback": False,
                "snapshot_at_utc": None,
                "aggregated_expiries_count": len(target_isos),
                "methodology": (
                    f"GEX = ±(OI张数 × 乘数unit({unit_display}) × Gamma) × S² × 0.01（假设做市商净多Call/净空Put）；"
                    "币安 openInterest 已按标的物数量统计，报价与理论价均按每张合约（unit 单位）计价。"
                ),
            },
        }

    # ------------------------------------------------------------------
    # Yahoo US Equities adapter
    # ------------------------------------------------------------------
    @staticmethod
    def _df_to_clean_records(df: Any, side: str) -> List[Dict[str, Any]]:
        if df is None:
            return []
        if isinstance(df, list):
            rows = df
        elif hasattr(df, "to_dict"):
            rows = df.to_dict(orient="records")
        else:
            return []
        cleaned: List[Dict[str, Any]] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            strike = _finite_float(r.get("strike"), 0.0)
            if strike <= 0:
                continue
            cleaned.append(
                {
                    "contractSymbol": str(r.get("contractSymbol") or ""),
                    "side": side,
                    "strike": strike,
                    "bid": max(0.0, _finite_float(r.get("bid"), 0.0)),
                    "ask": max(0.0, _finite_float(r.get("ask"), 0.0)),
                    "lastPrice": max(0.0, _finite_float(r.get("lastPrice"), 0.0)),
                    "impliedVolatility": _finite_float(r.get("impliedVolatility"), 0.0),
                    "openInterest": max(0.0, _finite_float(r.get("openInterest"), 0.0)),
                    "volume": max(0.0, _finite_float(r.get("volume"), 0.0)),
                }
            )
        return cleaned

    def _fetch_yahoo_bundle(self, symbol: str) -> Dict[str, Any]:
        """从 yfinance 拉取可用到期日与参考现价，90s 缓存 + Single-Flight。"""
        def _load() -> Dict[str, Any]:
            tk = self._yf_ticker_factory(symbol)
            exps = [str(e) for e in (getattr(tk, "options", None) or []) if EXPIRY_DATE_RE.match(str(e))]
            spot = 0.0
            display_name = ""
            try:
                fi = getattr(tk, "fast_info", None)
                if fi is not None:
                    if isinstance(fi, dict):
                        spot = _finite_float(fi.get("lastPrice") or fi.get("last_price") or fi.get("previousClose"), 0.0)
                    else:
                        spot = _finite_float(
                            getattr(fi, "last_price", None)
                            or getattr(fi, "lastPrice", None)
                            or getattr(fi, "previous_close", None),
                            0.0,
                        )
            except Exception:
                pass
            if spot <= 0:
                try:
                    hist = tk.history(period="5d")
                    if hist is not None and len(hist) > 0:
                        spot = _finite_float(hist["Close"].iloc[-1], 0.0)
                except Exception:
                    pass
            return {"tk": tk, "expirations": exps, "yf_spot": spot, "display_name": display_name}

        return self._ttl_cache.get_or_load(f"yahoo:meta:{symbol}", YAHOO_CHAIN_TTL_SEC, _load)

    def _fetch_yahoo_chain(self, symbol: str, expiry: str) -> Dict[str, Any]:
        def _load() -> Dict[str, Any]:
            bundle = self._fetch_yahoo_bundle(symbol)
            tk = bundle.get("tk") or self._yf_ticker_factory(symbol)
            chain = tk.option_chain(expiry)
            calls = self._df_to_clean_records(getattr(chain, "calls", None), "C")
            puts = self._df_to_clean_records(getattr(chain, "puts", None), "P")
            return {
                "expiry": expiry,
                "calls": calls,
                "puts": puts,
                "fetched_at_utc": _utc_iso(self._clock()),
            }

        return self._ttl_cache.get_or_load(f"yahoo:chain:{symbol}:{expiry}", YAHOO_CHAIN_TTL_SEC, _load)

    @staticmethod
    def _is_chain_dirty_zero(calls: List[Dict[str, Any]], puts: List[Dict[str, Any]]) -> bool:
        rows = calls + puts
        if not rows:
            return True
        total_oi = sum(r["openInterest"] for r in rows)
        if total_oi <= 0:
            return True
        dead_cnt = sum(1 for r in rows if r["bid"] <= 0 and r["ask"] <= 0 and r["openInterest"] <= 0)
        return (dead_cnt / len(rows)) >= 0.85

    def _build_yahoo_hub(
        self,
        symbol: str,
        requested_expiry: str = "",
        mode: str = "single",
    ) -> Tuple[int, Dict[str, Any]]:
        now_ts = float(self._clock())
        live_spot = self._read_live_us_spot(symbol)
        spot_source = "live_quotes" if (live_spot and live_spot > 0) else "yahoo"

        snapshot_fallback = False
        snapshot_at_utc: Optional[str] = None
        exps: List[str] = []
        yf_spot = 0.0

        try:
            bundle = self._fetch_yahoo_bundle(symbol)
            exps = list(bundle.get("expirations") or [])
            yf_spot = _finite_float(bundle.get("yf_spot"), 0.0)
        except Exception:
            exps = []

        spot = live_spot if (live_spot and live_spot > 0) else yf_spot
        agg_mode = "all" if str(mode or "").lower() == "all" else "single"
        snap_key = f"YAHOO_{symbol}_{requested_expiry or 'AUTO'}_{agg_mode}"

        if not exps:
            snap = self._load_valid_snapshot(snap_key) or self._load_valid_snapshot(f"YAHOO_{symbol}_AUTO_{agg_mode}")
            if snap:
                exps = list(snap.get("expirations") or [])
                if spot <= 0:
                    spot = _finite_float(snap.get("spot"), 0.0)
                snapshot_fallback = True
                snapshot_at_utc = snap.get("snapshot_at_utc")
            else:
                return 200, {
                    "ok": False,
                    "has_options": False,
                    "symbol": symbol,
                    "display_name": dict(US_POPULAR_SYMBOLS).get(symbol, symbol),
                    "market": "us",
                    "source": "yahoo",
                    "error": "no_listed_options",
                    "message": f"{symbol} 暂未查询到可用美股期权链",
                }

        # 过滤未过期到期日
        today_ny = datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone(ZoneInfo("America/New_York")).date()
        valid_exps: List[str] = []
        for e in exps:
            try:
                ed = datetime.strptime(e, "%Y-%m-%d").date()
                if ed >= today_ny:
                    valid_exps.append(e)
            except Exception:
                continue
        if not valid_exps:
            valid_exps = exps[:8]
        valid_exps = valid_exps[:16]

        expirations = []
        for e in valid_exps:
            dte = _compute_ny_dte_days(e, now_ts)
            expirations.append({"expiry": e, "dte": round(dte, 2), "label": _format_expiry_label(e, dte)})

        if requested_expiry and requested_expiry in valid_exps:
            chain_expiry = requested_expiry
        else:
            # 优选 1~10 天内的主力期权，否则取第 1 个
            preferred = [e["expiry"] for e in expirations if 0.8 <= e["dte"] <= 10.5]
            chain_expiry = preferred[0] if preferred else valid_exps[0]

        target_exps = valid_exps[:MAX_AGG_EXPIRIES_US] if agg_mode == "all" else [chain_expiry]
        if chain_expiry not in target_exps:
            target_exps = [chain_expiry] + target_exps[:-1]

        chains_by_exp: Dict[str, Dict[str, Any]] = {}
        try:
            if len(target_exps) == 1:
                chains_by_exp[target_exps[0]] = self._fetch_yahoo_chain(symbol, target_exps[0])
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(target_exps))) as pool:
                    futs = {pool.submit(self._fetch_yahoo_chain, symbol, e): e for e in target_exps}
                    for fut, e in futs.items():
                        try:
                            chains_by_exp[e] = fut.result()
                        except Exception:
                            pass
        except Exception:
            pass

        primary_chain = chains_by_exp.get(chain_expiry)
        is_dirty = (
            primary_chain is None
            or self._is_chain_dirty_zero(primary_chain.get("calls", []), primary_chain.get("puts", []))
        )

        if is_dirty:
            snap = self._load_valid_snapshot(snap_key) or self._load_valid_snapshot(f"YAHOO_{symbol}_AUTO_{agg_mode}")
            if snap and isinstance(snap.get("chains_by_exp"), dict) and snap["chains_by_exp"]:
                chains_by_exp = snap["chains_by_exp"]
                chain_expiry = snap.get("chain_expiry") or chain_expiry
                if spot <= 0:
                    spot = _finite_float(snap.get("spot"), 0.0)
                snapshot_fallback = True
                snapshot_at_utc = snap.get("snapshot_at_utc")

        # 若仍缺现价，从行权价中位数估算兜底
        if spot <= 0:
            all_k = [
                r["strike"]
                for ch in chains_by_exp.values()
                for r in (ch.get("calls", []) + ch.get("puts", []))
                if r.get("openInterest", 0) > 0
            ]
            if not all_k:
                all_k = [
                    r["strike"]
                    for ch in chains_by_exp.values()
                    for r in (ch.get("calls", []) + ch.get("puts", []))
                ]
            if all_k:
                all_k.sort()
                spot = all_k[len(all_k) // 2]

        if spot <= 0 or not chains_by_exp:
            return 502, {
                "ok": False,
                "has_options": False,
                "symbol": symbol,
                "error": "upstream_empty",
                "message": f"{symbol} 暂时无法加载有效美股期权链，请稍后重试",
            }

        # 如果拿到干净有效链，保存快照供盘前/盘后全 0 兜底
        if not snapshot_fallback and primary_chain and not self._is_chain_dirty_zero(
            primary_chain.get("calls", []), primary_chain.get("puts", [])
        ):
            self._save_valid_snapshot(
                snap_key,
                {
                    "spot": spot,
                    "expirations": valid_exps,
                    "chain_expiry": chain_expiry,
                    "chains_by_exp": chains_by_exp,
                    "snapshot_at_utc": _utc_iso(now_ts),
                },
            )
            if snap_key != f"YAHOO_{symbol}_AUTO_{agg_mode}":
                self._save_valid_snapshot(
                    f"YAHOO_{symbol}_AUTO_{agg_mode}",
                    {
                        "spot": spot,
                        "expirations": valid_exps,
                        "chain_expiry": chain_expiry,
                        "chains_by_exp": chains_by_exp,
                        "snapshot_at_utc": _utc_iso(now_ts),
                    },
                )

        # 统计全链合理 IV 中位数，用于替换异常 IV (<=0.005 或 >5.0)
        raw_ivs = [
            r["impliedVolatility"]
            for ch in chains_by_exp.values()
            for r in (ch.get("calls", []) + ch.get("puts", []))
            if 0.03 <= _finite_float(r.get("impliedVolatility"), 0.0) <= 3.5
        ]
        raw_ivs.sort()
        fallback_iv = raw_ivs[len(raw_ivs) // 2] if raw_ivs else 0.35

        multiplier = 100.0
        p_digits = _price_digits_for_spot(spot)
        strike_agg: Dict[float, Dict[str, Any]] = {}
        strikes_oi_for_pain: Dict[float, Tuple[float, float]] = {}
        gex_components: List[Dict[str, float]] = []
        contracts_out: List[Dict[str, Any]] = []

        total_call_oi_u = 0.0
        total_put_oi_u = 0.0
        total_call_vol_u = 0.0
        total_put_vol_u = 0.0
        call_gex_total = 0.0
        put_gex_total = 0.0

        for exp_str, ch in chains_by_exp.items():
            dte_days = _compute_ny_dte_days(exp_str, now_ts)
            t_years = max(1.0 / (365.0 * 24.0), dte_days / 365.0)
            for row in ch.get("calls", []) + ch.get("puts", []):
                side = str(row.get("side") or "C")
                strike = _finite_float(row.get("strike"), 0.0)
                if strike <= 0:
                    continue
                bid = max(0.0, _finite_float(row.get("bid"), 0.0))
                ask = max(0.0, _finite_float(row.get("ask"), 0.0))
                last = max(0.0, _finite_float(row.get("lastPrice"), 0.0))
                oi_c = max(0.0, _finite_float(row.get("openInterest"), 0.0))
                vol_c = max(0.0, _finite_float(row.get("volume"), 0.0))
                oi_u = oi_c * multiplier

                mid = 0.5 * (bid + ask) if (bid > 0 and ask > 0) else (last if last > 0 else max(bid, ask))
                raw_iv = _finite_float(row.get("impliedVolatility"), 0.0)
                if 0.01 < raw_iv <= 4.5:
                    eff_iv = raw_iv
                else:
                    bisected = _implied_vol_bisect(mid, spot, strike, t_years, side, r=US_RISK_FREE_RATE)
                    eff_iv = bisected if (bisected is not None and 0.01 < bisected <= 4.5) else fallback_iv

                # 用实时正股价 S + eff_iv 重算 BS Greeks 与理论价
                bs = bs_price_and_greeks(spot, strike, t_years, eff_iv, side, r=US_RISK_FREE_RATE)
                theo_mark = bs["price"]
                mark_display = mid if mid > 0 else theo_mark

                gex_mag = (oi_c * multiplier * bs["gamma"]) * (spot * spot) * 0.01
                signed_gex = gex_mag if side == "C" else -gex_mag

                slot = strike_agg.setdefault(
                    strike,
                    {
                        "strike": round(strike, p_digits),
                        "call_oi": 0.0,
                        "put_oi": 0.0,
                        "call_vol": 0.0,
                        "put_vol": 0.0,
                        "call_gex": 0.0,
                        "put_gex": 0.0,
                        "net_gex": 0.0,
                    },
                )
                prev_c, prev_p = strikes_oi_for_pain.get(strike, (0.0, 0.0))
                if side == "C":
                    slot["call_oi"] += oi_c
                    slot["call_vol"] += vol_c
                    slot["call_gex"] += signed_gex
                    total_call_oi_u += oi_c
                    total_call_vol_u += vol_c
                    call_gex_total += signed_gex
                    strikes_oi_for_pain[strike] = (prev_c + oi_u, prev_p)
                    gex_components.append(
                        {"strike": strike, "t_years": t_years, "iv": eff_iv, "call_oi_u": oi_u, "put_oi_u": 0.0}
                    )
                else:
                    slot["put_oi"] += oi_c
                    slot["put_vol"] += vol_c
                    slot["put_gex"] += signed_gex
                    total_put_oi_u += oi_c
                    total_put_vol_u += vol_c
                    put_gex_total += signed_gex
                    strikes_oi_for_pain[strike] = (prev_c, prev_p + oi_u)
                    gex_components.append(
                        {"strike": strike, "t_years": t_years, "iv": eff_iv, "call_oi_u": 0.0, "put_oi_u": oi_u}
                    )

                if exp_str == chain_expiry:
                    contracts_out.append(
                        {
                            "contract_symbol": str(row.get("contractSymbol") or f"{symbol}_{exp_str}_{strike}_{side}"),
                            "expiry": exp_str,
                            "dte": round(dte_days, 2),
                            "side": side,
                            "strike": round(strike, p_digits),
                            "bid": _round_clean(bid, max(2, p_digits)),
                            "ask": _round_clean(ask, max(2, p_digits)),
                            "last": _round_clean(last, max(2, p_digits)),
                            "mark": _round_clean(mark_display, max(2, p_digits)),
                            "theo_mark": _round_clean(theo_mark, max(2, p_digits)),
                            "iv": _round_clean(eff_iv, 4),
                            "delta": _round_clean(bs["delta"], 4),
                            "gamma": _round_clean(bs["gamma"], 6),
                            "theta": _round_clean(bs["theta"], 5),
                            "vega": _round_clean(bs["vega"], 5),
                            "oi": int(round(oi_c)),
                            "oi_underlying": int(round(oi_u)),
                            "volume": int(round(vol_c)),
                            "gex": _round_clean(signed_gex, 2),
                            "contract_multiplier": 100,
                            "min_qty": 1,
                            "price_quote_basis": "per_unit",
                        }
                    )

        strike_rows: List[Dict[str, Any]] = []
        for st_k in sorted(strike_agg.keys()):
            r_obj = strike_agg[st_k]
            c_g = r_obj["call_gex"]
            p_g = r_obj["put_gex"]
            strike_rows.append(
                {
                    "strike": r_obj["strike"],
                    "call_oi": int(round(r_obj["call_oi"])),
                    "put_oi": int(round(r_obj["put_oi"])),
                    "call_vol": int(round(r_obj["call_vol"])),
                    "put_vol": int(round(r_obj["put_vol"])),
                    "call_gex": _round_clean(c_g, 2),
                    "put_gex": _round_clean(p_g, 2),
                    "net_gex": _round_clean(c_g + p_g, 2),
                }
            )

        call_wall, put_wall = _pick_walls_from_rows(strike_rows, spot)
        max_pain = _compute_max_pain(strikes_oi_for_pain)
        gamma_flip = _compute_gamma_flip(gex_components, spot, r=US_RISK_FREE_RATE)
        net_gex_total = call_gex_total + put_gex_total

        atm_iv, exp_move_pct, exp_move_abs = _compute_atm_stats(contracts_out, spot, 100.0, price_quote_basis="per_unit")
        contracts_out.sort(key=lambda c: (c["strike"], 0 if c["side"] == "C" else 1))
        focused_strikes = _focus_strike_rows(strike_rows, spot)

        display_name = dict(US_POPULAR_SYMBOLS).get(symbol, symbol)
        return 200, {
            "ok": True,
            "has_options": True,
            "symbol": symbol,
            "display_name": display_name,
            "market": "us",
            "source": "yahoo",
            "spot": _round_clean(spot, p_digits),
            "spot_source": spot_source,
            "mode": agg_mode,
            "selected_expiry": "all" if agg_mode == "all" else chain_expiry,
            "chain_expiry": chain_expiry,
            "expirations": expirations,
            "contract_multiplier": 100,
            "price_quote_basis": "per_unit",
            "summary": {
                "call_wall": _round_opt(call_wall, p_digits),
                "put_wall": _round_opt(put_wall, p_digits),
                "gamma_flip": _round_opt(gamma_flip, p_digits),
                "max_pain": _round_opt(max_pain, p_digits),
                "net_gex_total": _round_clean(net_gex_total, 2),
                "call_gex_total": _round_clean(call_gex_total, 2),
                "put_gex_total": _round_clean(put_gex_total, 2),
                "gamma_regime": "positive" if net_gex_total >= 0 else "negative",
                "total_call_oi": int(round(total_call_oi_u)),
                "total_put_oi": int(round(total_put_oi_u)),
                "pcr_oi": _round_opt(total_put_oi_u / total_call_oi_u, 2) if total_call_oi_u > 0 else None,
                "pcr_vol": _round_opt(total_put_vol_u / total_call_vol_u, 2) if total_call_vol_u > 0 else None,
                "atm_iv": atm_iv,
                "expected_move_pct": exp_move_pct,
                "expected_move_abs": exp_move_abs,
            },
            "strikes": focused_strikes,
            "contracts": contracts_out,
            "meta": {
                "is_realtime": False,
                "delay_badge": "报价延迟 ~15m · GEX 按实时现价 S 重算",
                "updated_at_utc": _utc_iso(now_ts),
                "cache_ttl_sec": int(YAHOO_CHAIN_TTL_SEC),
                "snapshot_fallback": snapshot_fallback,
                "snapshot_at_utc": snapshot_at_utc,
                "aggregated_expiries_count": len(chains_by_exp),
                "methodology": (
                    "GEX = ±(OI张数 × 乘数100 × BS_Gamma(实时S)) × S² × 0.01（假设做市商净多Call/净空Put）；"
                    "Call Wall / Put Wall 分别取现价上方最大正GEX与下方最大负GEX行权价；"
                    "Gamma Flip 为总净GEX随现价变动的过零翻转点。"
                ),
            },
        }

    def get_options_hub(
        self,
        symbol: str,
        expiry: str = "",
        mode: str = "single",
    ) -> Tuple[int, Dict[str, Any]]:
        canon_sym, adapter, err_code = resolve_options_symbol(symbol)
        if not canon_sym or not adapter:
            msg = (
                "暂不支持 A股/亚太标的期权，请输入美股代码（如 SPY、NVDA、SPX）或选择币安加密/贵金属期权"
                if err_code in ("unsupported_market", "unsupported_crypto")
                else "请提供合法的美股期权代码（如 SPY、NVDA、^SPX）或币安期权代码（如 BTCUSDT、XAUUSDT）"
            )
            return 400, {
                "ok": False,
                "has_options": False,
                "error": err_code or "invalid_symbol",
                "message": msg,
            }

        req_exp = str(expiry or "").strip()
        if req_exp and not EXPIRY_DATE_RE.match(req_exp):
            req_exp = ""
        req_mode = "all" if str(mode or "").strip().lower() == "all" else "single"

        try:
            if adapter == "binance":
                return self._build_binance_hub(canon_sym, requested_expiry=req_exp, mode=req_mode)
            return self._build_yahoo_hub(canon_sym, requested_expiry=req_exp, mode=req_mode)
        except Exception as exc:
            return 502, {
                "ok": False,
                "has_options": False,
                "symbol": canon_sym,
                "error": "upstream_error",
                "message": f"上游期权数据拉取失败（{type(exc).__name__}），请稍后重试",
            }

    def get_options_hub_bytes(
        self,
        symbol: str,
        expiry: str = "",
        mode: str = "single",
    ) -> Tuple[int, bytes]:
        status, doc = self.get_options_hub(symbol=symbol, expiry=expiry, mode=mode)
        return status, json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _compute_atm_stats(
    contracts: List[Dict[str, Any]],
    spot: float,
    multiplier: float,
    price_quote_basis: str,
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    if not contracts or spot <= 0:
        return None, None, None
    calls = [c for c in contracts if c["side"] == "C"]
    puts = [c for c in contracts if c["side"] == "P"]
    if not calls or not puts:
        return None, None, None
    atm_c = min(calls, key=lambda c: abs(c["strike"] - spot))
    atm_p = min(puts, key=lambda c: abs(c["strike"] - spot))

    ivs = [v for v in (atm_c.get("iv", 0.0), atm_p.get("iv", 0.0)) if 0.01 < v <= 4.5]
    atm_iv = _round_opt(sum(ivs) / len(ivs) * 100.0, 1) if ivs else None

    c_px = atm_c.get("mark") or atm_c.get("theo_mark") or 0.0
    p_px = atm_p.get("mark") or atm_p.get("theo_mark") or 0.0
    if price_quote_basis == "per_contract" and multiplier > 0:
        c_px = c_px / multiplier
        p_px = p_px / multiplier
    straddle = c_px + p_px
    if straddle > 0:
        exp_abs = round(straddle * 0.85, _price_digits_for_spot(spot))
        exp_pct = round(min(45.0, (exp_abs / spot) * 100.0), 2)
        return atm_iv, exp_pct, exp_abs
    return atm_iv, None, None
