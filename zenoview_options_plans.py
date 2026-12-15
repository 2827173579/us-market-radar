# -*- coding: utf-8 -*-
"""
ZenoView (芝诺视界) — 期权量化参考推演与今日广场异步预扫引擎 (zenoview_options_plans.py)

核心风控与白盒准则：
1. 宁缺毋滥、严禁双头下注：
   - 单票顶部仅生成 1 张顺势主推演卡（CALL 或 PUT）；反向防守对冲视角单独折叠；
   - 必须同时满足「趋势结构清晰 + 流动性达标 + DTE >= 7 + 扣减持仓 Theta 后盈亏比 >= 1.8」，
     不达标一律归入观望区（`status="watch"`）并说明原因，绝不凑数。
2. 严禁强推末日期权 & 扣减 Theta 的真实 BS 测算：
   - 优先选取 10–35 DTE（严格剔除 < 7 DTE 末日合约）、|Delta| ∈ [0.40, 0.65]、
     Bid > 0、买卖点差 (Ask - Bid)/Mid <= 12%、高流动性合约（币安按动态 unit 校验深度）；
   - 目标价 1 / 目标价 2 使用 Black-Scholes 扣减预期持仓天数（默认 T1 扣 2 天、T2 扣 4 天 Theta）计算，
     严禁按 0 时间损耗虚标收益。
3. 后台异步预扫 + 休市智能排序：
   - 广场扫描池（7 只热门美股 + 5 只币安 0 延迟）由后台守护线程异步预扫进内存缓存
     （币安 60s 刷新、美股盘中 180s / 休市 600s 刷新），前端 `/api/options_hub/feed` 直接读缓存秒出；
   - 美股非盘中（休市/盘前/盘后/周末）自动将币安 0 延迟推演卡置顶，美股卡片明确标注「美股休市 · 静态推演」。
4. 财报避雷联动：
   - 非 ETF 美股 7 天内存在财报时，自动打标 `⚠️ 临近财报 · 注意 IV Crush`。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from zenoview_options_hub import (
    BINANCE_BY_SYMBOL,
    CRYPTO_RISK_FREE_RATE,
    US_RISK_FREE_RATE,
    OptionsHubEngine,
    _SingleFlightTTLCache,
    _finite_float,
    _price_digits_for_spot,
    _round_clean,
    _utc_iso,
    bs_price_and_greeks,
    resolve_options_symbol,
)

FEED_US_POOL: Tuple[str, ...] = ("SPY", "QQQ", "NVDA", "TSLA", "MU", "AAPL", "AMD")
FEED_BINANCE_POOL: Tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XAUUSDT", "XAGUSDT")
FEED_ALL_POOL: Tuple[str, ...] = FEED_US_POOL + FEED_BINANCE_POOL

NON_EARNINGS_US_ETFS = frozenset({
    "SPY", "QQQ", "IWM", "DIA", "^SPX", "^NDX", "^RUT", "^VIX",
    "SMH", "SOXX", "SOXL", "TQQQ", "SQQQ", "XLF", "XLK", "XLE", "XLV",
    "XLY", "XLP", "XLI", "XLB", "XLU", "GLD", "SLV", "TLT", "HYG", "IEF",
})

BINANCE_FEED_TTL_SEC = 60.0
US_FEED_RTH_TTL_SEC = 180.0
US_FEED_CLOSED_TTL_SEC = 600.0
EARNINGS_TTL_SEC = 12 * 3600.0
CUSTOM_PLAN_TTL_SEC = 90.0
KLINES_TTL_SEC = 60.0

MIN_ALLOWED_DTE = 7.0
PREFERRED_MIN_DTE = 10.0
PREFERRED_MAX_DTE = 35.0
FALLBACK_MAX_DTE = 45.0
MIN_ABS_DELTA = 0.40
MAX_ABS_DELTA = 0.65
MAX_SPREAD_PCT = 0.12
MIN_US_OI_CONTRACTS = 100.0
MIN_BINANCE_OI_CONTRACTS = 100.0
MIN_BINANCE_NOTIONAL_USD = 50000.0
MIN_REWARD_RISK_T1 = 1.2
MIN_REWARD_RISK_BLENDED = 1.8


def _fmt_spot_comma(val: float, ref_spot: float) -> str:
    digits = _price_digits_for_spot(ref_spot)
    return f"{float(val):,.{digits}f}"

_NY_TZ = ZoneInfo("America/New_York")


def get_us_market_session(now_ts: float) -> Tuple[str, bool, str]:
    """
    判定美股当前交易时段（基于美东时间 America/New_York）：
    返回 (session_code, is_closed_for_regular_rth, badge_label)
    """
    try:
        dt = datetime.fromtimestamp(float(now_ts), tz=timezone.utc).astimezone(_NY_TZ)
    except Exception:
        return "REGULAR", False, ""
    if dt.weekday() >= 5:
        return "CLOSED", True, "美股休市 · 静态推演"
    hm = dt.hour * 60 + dt.minute
    if 9 * 60 + 30 <= hm < 16 * 60:
        return "REGULAR", False, ""
    if 4 * 60 <= hm < 9 * 60 + 30:
        return "PRE", True, "美股盘前 · 静态推演"
    if 16 * 60 <= hm < 20 * 60:
        return "POST", True, "美股盘后 · 静态推演"
    return "CLOSED", True, "美股休市 · 静态推演"


def _ema_last(values: List[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def _parse_date_str(raw: Any) -> Optional[date]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    s = str(raw).strip()[:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            continue
    return None


class OptionsPlanEngine:
    """
    ZenoView 期权参考推演与今日广场异步预扫引擎。
    """

    def __init__(
        self,
        hub_engine: OptionsHubEngine,
        cache_dir: str = "",
        clock: Optional[Callable[[], float]] = None,
        earnings_fetcher: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        klines_fetcher: Optional[Callable[[str], List[Dict[str, float]]]] = None,
        enable_background_scanner: bool = False,
    ) -> None:
        self.hub = hub_engine
        self.cache_dir = os.path.realpath(cache_dir) if cache_dir else hub_engine.cache_dir
        self._clock: Callable[[], float] = clock or hub_engine._clock
        self._earnings_fetcher = earnings_fetcher or self._default_earnings_fetcher
        self._klines_fetcher = klines_fetcher or self._default_klines_fetcher
        self._cache = _SingleFlightTTLCache(clock=self._clock, max_entries=256)

        self._ctx_lock = threading.Lock()
        self._ctx_mtimes: Tuple[float, float, float] = (-2.0, -2.0, -2.0)
        self._dash_by_sym: Dict[str, Dict[str, Any]] = {}
        self._snap_by_sym: Dict[str, Dict[str, Any]] = {}
        self._sr_by_sym: Dict[str, Dict[str, Any]] = {}
        self._macro_light: str = ""
        self._macro_banner: str = ""

        self._feed_lock = threading.Lock()
        self._binance_plans: Dict[str, Dict[str, Any]] = {}
        self._us_plans: Dict[str, Dict[str, Any]] = {}
        self._last_binance_scan_ts: float = 0.0
        self._last_us_scan_ts: float = 0.0
        self._scan_inflight_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._scanner_thread: Optional[threading.Thread] = None

        if enable_background_scanner:
            self.start_background_scanner()

    def start_background_scanner(self) -> None:
        if self._scanner_thread is not None and self._scanner_thread.is_alive():
            return
        self._stop_event.clear()
        th = threading.Thread(target=self._scanner_loop, name="zenoview-options-scanner", daemon=True)
        self._scanner_thread = th
        th.start()

    def stop_background_scanner(self) -> None:
        self._stop_event.set()

    def _scanner_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now_ts = float(self._clock())
                _, us_closed, _ = get_us_market_session(now_ts)
                us_ttl = US_FEED_CLOSED_TTL_SEC if us_closed else US_FEED_RTH_TTL_SEC
                need_b = (now_ts - self._last_binance_scan_ts) >= BINANCE_FEED_TTL_SEC
                need_u = (now_ts - self._last_us_scan_ts) >= us_ttl
                if need_b or need_u:
                    self.refresh_feed_cache(force_binance=need_b, force_us=need_u)
            except Exception:
                pass
            self._stop_event.wait(10.0)

    # ------------------------------------------------------------------
    # 只读本地上下文与外部轻接口
    # ------------------------------------------------------------------
    def _reload_local_context(self) -> None:
        if not self.cache_dir:
            return
        p_dash = os.path.join(self.cache_dir, "zenoview_dashboard.json")
        p_snap = os.path.join(self.cache_dir, "latest_radar_snapshot.json")
        p_sr = os.path.join(self.cache_dir, "daily_sr_anchors.json")

        def _mtime(p: str) -> float:
            try:
                return float(os.stat(p).st_mtime) if os.path.exists(p) else -1.0
            except OSError:
                return -1.0

        sig = (_mtime(p_dash), _mtime(p_snap), _mtime(p_sr))
        with self._ctx_lock:
            if sig == self._ctx_mtimes:
                return
            dash_map: Dict[str, Dict[str, Any]] = {}
            snap_map: Dict[str, Dict[str, Any]] = {}
            sr_map: Dict[str, Dict[str, Any]] = {}
            macro_light = ""
            macro_banner = ""
            try:
                if sig[0] >= 0:
                    with open(p_dash, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                    ms = doc.get("market_stance") if isinstance(doc, dict) else None
                    if isinstance(ms, dict):
                        macro_light = str(ms.get("light") or "").strip().lower()
                        macro_banner = str(ms.get("banner_text") or ms.get("status_label") or "").strip()
                    for row in (doc.get("universe") or []) if isinstance(doc, dict) else []:
                        if isinstance(row, dict) and row.get("symbol"):
                            dash_map[str(row["symbol"]).upper()] = row
            except Exception:
                pass
            try:
                if sig[1] >= 0:
                    with open(p_snap, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                    tks = doc.get("tickers") if isinstance(doc, dict) else {}
                    if isinstance(tks, dict):
                        for k, row in tks.items():
                            if isinstance(row, dict):
                                snap_map[str(k).upper()] = row
            except Exception:
                pass
            try:
                if sig[2] >= 0:
                    with open(p_sr, "r", encoding="utf-8") as f:
                        doc = json.load(f)
                    anc = doc.get("anchors") if isinstance(doc, dict) else {}
                    if isinstance(anc, dict):
                        for k, row in anc.items():
                            if isinstance(row, dict):
                                sr_map[str(k).upper()] = row
            except Exception:
                pass
            self._dash_by_sym = dash_map
            self._snap_by_sym = snap_map
            self._sr_by_sym = sr_map
            self._macro_light = macro_light
            self._macro_banner = macro_banner
            self._ctx_mtimes = sig

    def _is_macro_defensive(self) -> bool:
        self._reload_local_context()
        return (
            self._macro_light == "red"
            or ("防守" in self._macro_banner)
            or ("调整" in self._macro_banner)
        )

    @staticmethod
    def _default_earnings_fetcher(symbol: str) -> Optional[Dict[str, Any]]:
        try:
            import yfinance as yf

            tk = yf.Ticker(symbol)
            cal = getattr(tk, "calendar", None)
            if cal is None:
                return None
            raw_date = None
            if isinstance(cal, dict):
                ed = cal.get("Earnings Date") or cal.get("earningsDate")
                if isinstance(ed, (list, tuple)) and ed:
                    raw_date = ed[0]
                else:
                    raw_date = ed
            elif hasattr(cal, "to_dict"):
                d = cal.to_dict()
                if isinstance(d, dict):
                    first_val = next(iter(d.values()), None)
                    if isinstance(first_val, dict):
                        raw_date = first_val.get("Earnings Date")
            if raw_date is None:
                return None
            parsed = _parse_date_str(raw_date)
            if parsed is None:
                return None
            return {"earnings_date": parsed.strftime("%Y-%m-%d")}
        except Exception:
            return None

    def _get_earnings_warning(self, symbol: str, now_ts: float) -> Optional[Dict[str, Any]]:
        clean = symbol.lstrip("^").upper()
        if clean in NON_EARNINGS_US_ETFS or symbol.startswith("^"):
            return None
        info = self._cache.get_or_load(
            f"plan:earnings:{clean}",
            EARNINGS_TTL_SEC,
            lambda: self._earnings_fetcher(clean),
        )
        if not isinstance(info, dict):
            return None
        ed_str = info.get("earnings_date")
        ed_date = _parse_date_str(ed_str)
        if ed_date is None:
            return None
        today_ny = datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone(_NY_TZ).date()
        days_to = (ed_date - today_ny).days
        if 0 <= days_to <= 7:
            return {
                "within_7d": True,
                "earnings_date": ed_date.strftime("%Y-%m-%d"),
                "days_to_earnings": int(days_to),
                "badge": f"⚠️ 临近财报 ({ed_date.strftime('%m-%d')}) · 注意 IV Crush",
            }
        return None

    @staticmethod
    def _default_klines_fetcher(symbol: str) -> List[Dict[str, float]]:
        for base in ("https://api.binance.com", "https://data-api.binance.vision"):
            try:
                url = f"{base}/api/v3/klines?symbol={symbol}&interval=1d&limit=60"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    rows = json.loads(resp.read().decode("utf-8"))
                out = []
                for r in rows:
                    if isinstance(r, list) and len(r) >= 5:
                        out.append(
                            {
                                "high": _finite_float(r[2], 0.0),
                                "low": _finite_float(r[3], 0.0),
                                "close": _finite_float(r[4], 0.0),
                            }
                        )
                if len(out) >= 15:
                    return out
            except Exception:
                continue
        return []

    def _build_trend_and_sr(self, symbol: str, hub_doc: Dict[str, Any]) -> Dict[str, Any]:
        market = str(hub_doc.get("market") or "us")
        spot = _finite_float(hub_doc.get("spot"), 0.0)
        summary = hub_doc.get("summary") or {}
        call_wall = _finite_float(summary.get("call_wall"), 0.0)
        put_wall = _finite_float(summary.get("put_wall"), 0.0)
        gamma_flip = _finite_float(summary.get("gamma_flip"), 0.0)
        exp_move_abs = _finite_float(summary.get("expected_move_abs"), 0.0)

        if market in ("crypto", "commodity"):
            klines = self._cache.get_or_load(
                f"plan:klines:{symbol}",
                KLINES_TTL_SEC,
                lambda: self._klines_fetcher(symbol),
            )
            closes = [k["close"] for k in klines if k.get("close", 0) > 0]
            ema10 = _ema_last(closes, 10)
            ema20 = _ema_last(closes, 20)
            sma50 = sum(closes[-50:]) / min(50, len(closes)) if len(closes) >= 20 else None
            trs = [max(0.0, k["high"] - k["low"]) for k in klines[-14:]]
            atr14 = (sum(trs) / len(trs)) if trs else max(exp_move_abs * 0.45, spot * 0.025)

            high20 = max((k["high"] for k in klines[-20:]), default=spot * 1.06)
            low20 = min((k["low"] for k in klines[-20:]), default=spot * 0.94)

            if ema10 and ema20:
                if spot >= ema20 and ema10 >= ema20 * 0.995:
                    bias = "CALL"
                    trend_label = "多头趋势（现价站稳 20 日均线）"
                elif spot < ema20 and ema10 <= ema20 * 1.005:
                    bias = "PUT"
                    trend_label = "空头弱势（现价压制于 20 日均线下方）"
                else:
                    bias = "NEUTRAL"
                    trend_label = "均线交织震荡"
            elif gamma_flip > 0:
                if spot >= gamma_flip:
                    bias = "CALL"
                    trend_label = "站上 Gamma Flip 正向结构"
                else:
                    bias = "PUT"
                    trend_label = "位于 Gamma Flip 下方弱势结构"
            else:
                bias = "NEUTRAL"
                trend_label = "缺乏明确趋势依据"

            return {
                "bias": bias,
                "trend_label": trend_label,
                "ema10": ema10,
                "ema20": ema20,
                "sma50": sma50,
                "atr14": atr14,
                "s1": put_wall if (0 < put_wall < spot) else low20,
                "s2": low20 * 0.97,
                "sl": low20,
                "r1": call_wall if call_wall > spot else high20,
                "r2": high20 * 1.03,
                "zeno_score": None,
                "stage": None,
                "daily_signal": None,
            }

        # US Equities context
        self._reload_local_context()
        clean = symbol.lstrip("^").upper()
        dash = self._dash_by_sym.get(clean, {})
        snap = self._snap_by_sym.get(clean, {})
        sr = self._sr_by_sym.get(clean, {})

        stage = dash.get("stage")
        zeno_score = dash.get("zeno_score")
        daily_signal = dash.get("daily_signal")
        ema10 = _finite_float(dash.get("ema10"), 0.0) or None
        ema20 = _finite_float(snap.get("ema20"), 0.0) or None
        sma50 = _finite_float(dash.get("sma50"), 0.0) or None
        atr14 = _finite_float(dash.get("atr14"), 0.0) or max(exp_move_abs * 0.4, spot * 0.02)

        # 自定义搜票未入本地大盘池时，用 yfinance 近期日线兜底计算 EMA
        if not dash and not snap:
            hist_ctx = self._compute_yf_trend_fallback(symbol, spot)
            ema10 = hist_ctx.get("ema10")
            ema20 = hist_ctx.get("ema20")
            sma50 = hist_ctx.get("sma50")
            atr14 = hist_ctx.get("atr14") or atr14
            stage = hist_ctx.get("stage")

        is_bull_flag = bool(snap.get("is_bull_trend", False))
        bias = "NEUTRAL"
        trend_label = "方向分歧"
        if stage in (1, 2) or is_bull_flag or (daily_signal == "BUY"):
            if (ema20 and spot >= ema20 * 0.985) or (ema10 and spot >= ema10 * 0.99) or stage == 2:
                bias = "CALL"
                trend_label = f"第 {stage or 2} 阶段多头结构" + (f" · Zeno {zeno_score}" if zeno_score else "")
        elif stage in (3, 4) or (ema10 and ema20 and spot < ema20 and ema10 <= ema20):
            bias = "PUT"
            trend_label = f"第 {stage or 4} 阶段弱势破位结构" + (f" · Zeno {zeno_score}" if zeno_score else "")
        elif ema10 and ema20:
            if spot >= ema20 and ema10 >= ema20:
                bias = "CALL"
                trend_label = "现价站稳 20 日均线多头"
            elif spot < ema20 and ema10 < ema20:
                bias = "PUT"
                trend_label = "现价压制 20 日均线偏空"

        return {
            "bias": bias,
            "trend_label": trend_label,
            "ema10": ema10,
            "ema20": ema20,
            "sma50": sma50,
            "atr14": atr14,
            "s1": _finite_float(sr.get("anchor_s1") or snap.get("anchor_s1"), 0.0) or put_wall or None,
            "s2": _finite_float(sr.get("anchor_s2"), 0.0) or None,
            "sl": _finite_float(sr.get("anchor_sl"), 0.0) or None,
            "r1": _finite_float(sr.get("anchor_r1") or snap.get("anchor_r1"), 0.0) or call_wall or None,
            "r2": _finite_float(sr.get("anchor_r2"), 0.0) or None,
            "zeno_score": zeno_score,
            "stage": stage,
            "daily_signal": daily_signal,
        }

    def _compute_yf_trend_fallback(self, symbol: str, spot: float) -> Dict[str, Any]:
        def _load() -> Dict[str, Any]:
            try:
                tk = self.hub._yf_ticker_factory(symbol)
                hist = tk.history(period="3mo")
                if hist is None or len(hist) < 20:
                    return {}
                closes = [float(x) for x in hist["Close"].tolist() if _finite_float(x, 0.0) > 0]
                highs = [float(x) for x in hist["High"].tolist()]
                lows = [float(x) for x in hist["Low"].tolist()]
                ema10 = _ema_last(closes, 10)
                ema20 = _ema_last(closes, 20)
                sma50 = sum(closes[-50:]) / 50.0 if len(closes) >= 50 else None
                trs = [max(0.0, h - l) for h, l in zip(highs[-14:], lows[-14:])]
                atr14 = sum(trs) / len(trs) if trs else None
                stage = 2 if (ema10 and ema20 and spot >= ema20 and ema10 >= ema20) else (4 if (ema20 and spot < ema20) else 1)
                return {"ema10": ema10, "ema20": ema20, "sma50": sma50, "atr14": atr14, "stage": stage}
            except Exception:
                return {}

        return self._cache.get_or_load(f"plan:yf_hist:{symbol}", 300.0, _load)

    # ------------------------------------------------------------------
    # 核心：单方向量化推演卡评估（含 DTE / 流动性 / Theta 扣减 / RR >= 1.8）
    # ------------------------------------------------------------------
    @staticmethod
    def _pick_target_expiry(expirations: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        eligible = [e for e in expirations if _finite_float(e.get("dte"), 0.0) >= MIN_ALLOWED_DTE]
        if not eligible:
            return None, "当前挂牌到期日均 < 7 DTE（末日高损耗期），按风控门槛暂不推演"
        preferred = [
            e for e in eligible if PREFERRED_MIN_DTE <= _finite_float(e.get("dte"), 0.0) <= PREFERRED_MAX_DTE
        ]
        if preferred:
            best = min(preferred, key=lambda e: abs(_finite_float(e.get("dte"), 18.0) - 18.0))
            return best, None
        secondary = [e for e in eligible if _finite_float(e.get("dte"), 0.0) <= FALLBACK_MAX_DTE]
        if secondary:
            best = min(secondary, key=lambda e: abs(_finite_float(e.get("dte"), 21.0) - 21.0))
            return best, None
        best = min(eligible, key=lambda e: _finite_float(e.get("dte"), 999.0))
        return best, None

    @staticmethod
    def _solve_spot_for_opt_price(
        target_opt_price: float,
        low_spot: float,
        high_spot: float,
        strike: float,
        t_yr: float,
        iv: float,
        side_code: str,
        r: float,
        quote_scale: float,
    ) -> float:
        lo = min(low_spot, high_spot)
        hi = max(low_spot, high_spot)
        if hi <= lo + 1e-6:
            return lo
        for _ in range(18):
            mid = 0.5 * (lo + hi)
            px = bs_price_and_greeks(mid, strike, t_yr, iv, side_code, r=r)["price"] * quote_scale
            if side_code == "C":
                if px < target_opt_price:
                    lo = mid
                else:
                    hi = mid
            else:
                if px > target_opt_price:
                    lo = mid
                else:
                    hi = mid
        return 0.5 * (lo + hi)

    @staticmethod
    def _compute_underlying_targets(
        direction: str,
        spot: float,
        ctx: Dict[str, Any],
        summary: Dict[str, Any],
        market: str = "us",
        is_hedge: bool = False,
    ) -> Dict[str, float]:
        raw_atr = _finite_float(ctx.get("atr14"), 0.0)
        atr = min(spot * 0.045, max(raw_atr, spot * 0.012)) if raw_atr > 0 else spot * 0.02
        exp_pct_raw = _finite_float(summary.get("expected_move_pct"), 0.0) / 100.0
        exp_pct = max(0.03, min(0.14, exp_pct_raw)) if exp_pct_raw > 0 else max(0.035, (atr / spot) * 2.2)

        min_stop_pct = 0.012 if market == "us" else 0.018
        max_stop_pct = 0.035 if market == "us" else 0.045
        max_t1_pct = max(0.022, min(0.060, exp_pct * 0.65))
        max_t2_pct = max(0.042, min(0.105, exp_pct * 1.15))
        if is_hedge:
            max_t1_pct = max(0.018, max_t1_pct * 0.72)
            max_t2_pct = max(0.032, max_t2_pct * 0.72)

        call_wall = _finite_float(summary.get("call_wall"), 0.0)
        put_wall = _finite_float(summary.get("put_wall"), 0.0)

        asset_noun = "正股" if market == "us" else "现货"
        if direction == "CALL":
            raw_stops = [
                v
                for v in (ctx.get("sl"), ctx.get("s1"), put_wall, ctx.get("ema20"))
                if v is not None and 0 < _finite_float(v, 0.0) < spot * (1.0 - min_stop_pct * 0.7)
            ]
            cand_stop = max((_finite_float(v) for v in raw_stops), default=spot - max(atr * 1.0, spot * 0.022))
            spot_stop = min(spot * (1.0 - min_stop_pct), max(spot * (1.0 - max_stop_pct), cand_stop))
            risk_dist = max(spot - spot_stop, spot * min_stop_pct)
            eff_risk_dist = min(risk_dist, atr * 1.15)

            default_t1 = min(spot * (1.0 + max_t1_pct), spot + max(eff_risk_dist * 1.35, atr * 1.25))
            raw_res = [
                _finite_float(v)
                for v in (ctx.get("r1"), call_wall, ctx.get("r2"))
                if v is not None and spot * 1.012 < _finite_float(v, 0.0) <= spot * (1.0 + max_t1_pct)
            ]
            spot_t1 = min(raw_res) if raw_res else default_t1
            spot_t1 = max(spot * 1.015, min(spot * (1.0 + max_t1_pct), spot_t1))

            default_t2 = min(spot * (1.0 + max_t2_pct), max(spot_t1 * 1.02, spot + max(eff_risk_dist * 2.4, atr * 2.2)))
            raw_r2 = [
                _finite_float(v)
                for v in (ctx.get("r2"), call_wall)
                if v is not None and spot_t1 * 1.01 < _finite_float(v, 0.0) <= spot * (1.0 + max_t2_pct)
            ]
            spot_t2 = max(spot_t1 * 1.015, min(raw_r2) if raw_r2 else default_t2)
            spot_t2 = min(spot * (1.0 + max_t2_pct), spot_t2)
            if is_hedge:
                confirm_cands = [
                    _finite_float(v)
                    for v in (ctx.get("r1"), ctx.get("ema20"), call_wall)
                    if v is not None and spot * 1.002 < _finite_float(v, 0.0) <= spot * 1.025
                ]
                confirm_px = min(confirm_cands) if confirm_cands else spot * 1.008
                trigger_text = f"逆势博反弹：需{asset_noun}放量站稳 {_fmt_spot_comma(confirm_px, spot)} 上方再轻仓试探"
            else:
                trigger_text = f"{asset_noun}站稳 {_fmt_spot_comma(spot_stop * 1.005, spot)} 上方顺势跟进"
        else:
            raw_stops = [
                v
                for v in (ctx.get("r1"), call_wall, ctx.get("ema20"), ctx.get("sma50"))
                if v is not None and _finite_float(v, 0.0) > spot * (1.0 + min_stop_pct * 0.7)
            ]
            cand_stop = min((_finite_float(v) for v in raw_stops), default=spot + max(atr * 1.0, spot * 0.022))
            spot_stop = max(spot * (1.0 + min_stop_pct), min(spot * (1.0 + max_stop_pct), cand_stop))
            risk_dist = max(spot_stop - spot, spot * min_stop_pct)
            eff_risk_dist = min(risk_dist, atr * 1.15)

            default_t1 = max(spot * (1.0 - max_t1_pct), spot - max(eff_risk_dist * 1.35, atr * 1.25))
            raw_sup = [
                _finite_float(v)
                for v in (ctx.get("s1"), put_wall, ctx.get("s2"))
                if v is not None and spot * (1.0 - max_t1_pct) <= _finite_float(v, 0.0) < spot * 0.988
            ]
            spot_t1 = max(raw_sup) if raw_sup else default_t1
            spot_t1 = min(spot * 0.985, max(spot * (1.0 - max_t1_pct), spot_t1))

            default_t2 = max(spot * (1.0 - max_t2_pct), min(spot_t1 * 0.98, spot - max(eff_risk_dist * 2.4, atr * 2.2)))
            raw_s2 = [
                _finite_float(v)
                for v in (ctx.get("s2"), ctx.get("sl"), put_wall)
                if v is not None and spot * (1.0 - max_t2_pct) <= _finite_float(v, 0.0) < spot_t1 * 0.99
            ]
            spot_t2 = min(spot_t1 * 0.985, max(raw_s2) if raw_s2 else default_t2)
            spot_t2 = max(spot * (1.0 - max_t2_pct), spot_t2)
            if is_hedge:
                confirm_cands = [
                    _finite_float(v)
                    for v in (ctx.get("s1"), ctx.get("ema20"), put_wall)
                    if v is not None and spot * 0.975 <= _finite_float(v, 0.0) < spot * 0.998
                ]
                confirm_px = max(confirm_cands) if confirm_cands else spot * 0.992
                trigger_text = f"逆势防回撤：需{asset_noun}放量跌破 {_fmt_spot_comma(confirm_px, spot)} 下方再轻仓对冲"
            else:
                trigger_text = f"{asset_noun}承压于 {_fmt_spot_comma(spot_stop * 0.995, spot)} 下方顺势跟随"

        p_digits = _price_digits_for_spot(spot)
        return {
            "spot_stop": round(spot_stop, p_digits),
            "spot_t1": round(spot_t1, p_digits),
            "spot_t2": round(spot_t2, p_digits),
            "trigger_text": trigger_text,
        }

    def _evaluate_direction_plan(
        self,
        direction: str,
        hub_doc: Dict[str, Any],
        ctx: Dict[str, Any],
        is_hedge: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        symbol = str(hub_doc["symbol"])
        market = str(hub_doc.get("market") or "us")
        spot = _finite_float(hub_doc.get("spot"), 0.0)
        multiplier = _finite_float(hub_doc.get("contract_multiplier"), 100.0)
        quote_basis = str(hub_doc.get("price_quote_basis") or "per_unit")
        contracts = list(hub_doc.get("contracts") or [])
        summary = hub_doc.get("summary") or {}
        r = US_RISK_FREE_RATE if market == "us" else CRYPTO_RISK_FREE_RATE
        side_code = "C" if direction == "CALL" else "P"
        quote_scale = multiplier if quote_basis == "per_contract" else 1.0
        unit_cost_scale = multiplier if quote_basis == "per_unit" else 1.0
        p_digits = _price_digits_for_spot(spot)
        opt_digits = max(2, p_digits)

        # 1. 过滤目标方向 & 流动性 / Delta / 点差
        side_contracts = [c for c in contracts if c.get("side") == side_code]
        if not side_contracts:
            return None, "目标到期日缺少对应方向合约"

        liquid_candidates: List[Dict[str, Any]] = []
        for c in side_contracts:
            dte = _finite_float(c.get("dte"), 0.0)
            if dte < MIN_ALLOWED_DTE:
                continue
            abs_d = abs(_finite_float(c.get("delta"), 0.0))
            if not (MIN_ABS_DELTA <= abs_d <= MAX_ABS_DELTA):
                continue
            bid = _finite_float(c.get("bid"), 0.0)
            ask = _finite_float(c.get("ask"), 0.0)
            if bid <= 0 or ask <= 0 or ask < bid:
                continue
            mid = 0.5 * (bid + ask)
            spread_pct = (ask - bid) / mid if mid > 0 else 1.0
            if spread_pct > MAX_SPREAD_PCT:
                continue
            oi_contracts = _finite_float(c.get("oi"), 0.0)
            oi_underlying = _finite_float(c.get("oi_underlying"), oi_contracts * multiplier)
            if market == "us":
                if oi_contracts < MIN_US_OI_CONTRACTS:
                    continue
            else:
                notional_usd = oi_underlying * spot
                if oi_contracts < MIN_BINANCE_OI_CONTRACTS and notional_usd < MIN_BINANCE_NOTIONAL_USD:
                    continue
            liquid_candidates.append(
                {
                    "row": c,
                    "mid": mid,
                    "spread_pct": spread_pct,
                    "abs_delta": abs_d,
                    "dte": dte,
                }
            )

        if not liquid_candidates:
            return None, "10–35 DTE 无同时满足 |Delta|∈[0.40,0.65]、点差<=12% 且高流动性条件的合约"

        levels = self._compute_underlying_targets(direction, spot, ctx, summary, market=market, is_hedge=is_hedge)
        spot_stop = levels["spot_stop"]
        spot_t1 = levels["spot_t1"]
        spot_t2 = levels["spot_t2"]

        best_scored: Optional[Tuple[float, Dict[str, Any]]] = None
        best_t1_seen = 0.0
        best_blended_seen = 0.0
        asset_noun = "正股" if market == "us" else "现货"
        macro_defensive = self._is_macro_defensive()
        macro_warning = "⚠️ 大盘偏弱 · 轻仓试探" if (macro_defensive and direction == "CALL") else ""

        for item in liquid_candidates:
            c = item["row"]
            entry_mid = item["mid"]
            dte = item["dte"]
            strike = _finite_float(c["strike"], 0.0)
            iv = max(0.05, min(4.5, _finite_float(c.get("iv"), 0.35)))
            min_qty = _finite_float(c.get("min_qty"), 1.0 if market == "us" else 0.01)

            t1_hold = round(min(2.0, max(0.5, dte * 0.20)), 1)
            t2_hold = round(min(4.0, max(1.0, dte * 0.35)), 1)
            stop_hold = round(min(1.0, max(0.25, dte * 0.10)), 1)

            t1_t_yr = max(1.0 / (365.0 * 24.0), (dte - t1_hold) / 365.0)
            t2_t_yr = max(1.0 / (365.0 * 24.0), (dte - t2_hold) / 365.0)
            stop_t_yr = max(1.0 / (365.0 * 24.0), (dte - stop_hold) / 365.0)

            opt_t1 = bs_price_and_greeks(spot_t1, strike, t1_t_yr, iv, side_code, r=r)["price"] * quote_scale
            opt_t2 = bs_price_and_greeks(spot_t2, strike, t2_t_yr, iv, side_code, r=r)["price"] * quote_scale
            opt_stop_bs = bs_price_and_greeks(spot_stop, strike, stop_t_yr, iv, side_code, r=r)["price"] * quote_scale
            opt_hard_stop = max(opt_stop_bs, entry_mid * 0.65)
            eff_spot_stop = spot_stop
            eff_trigger_text = levels["trigger_text"]
            if opt_stop_bs < entry_mid * 0.65:
                solved_s = (
                    self._solve_spot_for_opt_price(opt_hard_stop, spot_stop, spot, strike, stop_t_yr, iv, side_code, r, quote_scale)
                    if side_code == "C"
                    else self._solve_spot_for_opt_price(opt_hard_stop, spot, spot_stop, strike, stop_t_yr, iv, side_code, r, quote_scale)
                )
                eff_spot_stop = round(solved_s, p_digits)
                if not is_hedge:
                    eff_trigger_text = (
                        f"{asset_noun}站稳 {_fmt_spot_comma(eff_spot_stop * 1.005, spot)} 上方顺势跟进"
                        if direction == "CALL"
                        else f"{asset_noun}承压于 {_fmt_spot_comma(eff_spot_stop * 0.995, spot)} 下方顺势跟随"
                    )
            risk_per_quote = max(entry_mid - opt_hard_stop, entry_mid * 0.15)

            rr_t1 = (opt_t1 - entry_mid) / risk_per_quote
            rr_t2 = (opt_t2 - entry_mid) / risk_per_quote
            rr_blended = 0.5 * (rr_t1 + rr_t2)
            if rr_blended > best_blended_seen or (rr_blended == best_blended_seen and rr_t1 > best_t1_seen):
                best_t1_seen = rr_t1
                best_blended_seen = rr_blended

            if opt_t1 <= entry_mid or rr_t1 < MIN_REWARD_RISK_T1 or rr_blended < MIN_REWARD_RISK_BLENDED:
                continue

            macro_weight = (6.0 if direction == "PUT" else -6.0) if (macro_defensive and not is_hedge) else 0.0
            score = min(4.5, rr_blended) * 20.0 - abs(item["abs_delta"] - 0.50) * 30.0 - item["spread_pct"] * 80.0 + macro_weight
            t1_roi = ((opt_t1 - entry_mid) / entry_mid) * 100.0
            t2_roi = ((opt_t2 - entry_mid) / entry_mid) * 100.0
            stop_drawdown_pct = ((opt_hard_stop - entry_mid) / entry_mid) * 100.0
            cost_1_contract_usd = entry_mid * unit_cost_scale

            entry_per_unit = (entry_mid / multiplier) if quote_basis == "per_contract" else entry_mid
            breakeven_spot = (strike + entry_per_unit) if side_code == "C" else max(0.0, strike - entry_per_unit)
            breakeven_dist_pct = ((breakeven_spot - spot) / spot * 100.0) if side_code == "C" else ((spot - breakeven_spot) / spot * 100.0)
            stop_dist_pct = abs(eff_spot_stop - spot) / spot * 100.0

            if breakeven_dist_pct > 0:
                be_move_text = f"需{'涨' if side_code == 'C' else '跌'} {breakeven_dist_pct:.1f}%"
            else:
                be_move_text = f"实值缓冲 {abs(breakeven_dist_pct):.1f}%"

            reasons = [
                f"趋势结构：{ctx['trend_label']}" if not is_hedge else "反向防守对冲视角（非主推顺势方向）",
                f"选约逻辑：到期 {round(dte, 1)}D 避开末日剧烈衰减，Delta {round(item['abs_delta'], 2)}、点差 {round(item['spread_pct'] * 100, 1)}% 流动性良好",
                f"盈亏平衡价：${_fmt_spot_comma(breakeven_spot, spot)}（{be_move_text}） · 距{asset_noun}失效位 {stop_dist_pct:.1f}%",
            ]

            plan_obj = {
                "symbol": symbol,
                "display_name": hub_doc.get("display_name") or symbol,
                "market": market,
                "asset_noun": asset_noun,
                "source": hub_doc.get("source"),
                "is_realtime": bool((hub_doc.get("meta") or {}).get("is_realtime", False)),
                "delay_badge": str((hub_doc.get("meta") or {}).get("delay_badge") or ""),
                "macro_warning": macro_warning,
                "direction": direction,
                "side": side_code,
                "is_hedge": is_hedge,
                "spot": spot,
                "contract_symbol": c["contract_symbol"],
                "expiry": c["expiry"],
                "dte": round(dte, 1),
                "strike": c["strike"],
                "contract_multiplier": int(round(multiplier)) if abs(multiplier - round(multiplier)) < 1e-6 else multiplier,
                "min_qty": min_qty,
                "price_quote_basis": quote_basis,
                "entry_price": _round_clean(entry_mid, opt_digits),
                "bid": _round_clean(c["bid"], opt_digits),
                "ask": _round_clean(c["ask"], opt_digits),
                "spread_pct": round(item["spread_pct"] * 100.0, 2),
                "cost_1_contract_usd": round(cost_1_contract_usd, 2),
                "delta": round(_finite_float(c["delta"]), 3),
                "iv_pct": round(iv * 100.0, 1),
                "oi": _round_clean(c["oi"], 2),
                "oi_underlying": _round_clean(c["oi_underlying"], 2),
                "trigger_text": eff_trigger_text,
                "spot_stop": eff_spot_stop,
                "spot_t1": spot_t1,
                "spot_t2": spot_t2,
                "breakeven_spot": _round_clean(breakeven_spot, p_digits),
                "breakeven_dist_pct": round(breakeven_dist_pct, 2),
                "stop_dist_pct": round(stop_dist_pct, 2),
                "opt_stop_price": _round_clean(opt_hard_stop, opt_digits),
                "opt_stop_pct": round(stop_drawdown_pct, 1),
                "opt_t1_price": _round_clean(opt_t1, opt_digits),
                "opt_t1_roi_pct": round(t1_roi, 1),
                "t1_theta_days": t1_hold,
                "opt_t2_price": _round_clean(opt_t2, opt_digits),
                "opt_t2_roi_pct": round(t2_roi, 1),
                "t2_theta_days": t2_hold,
                "rr_t1": round(rr_t1, 2),
                "rr_t2": round(rr_t2, 2),
                "rr_blended": round(rr_blended, 2),
                "score": round(score, 2),
                "reasons": reasons,
                "compliance_note": "白盒量化结构推演 · 非投资建议",
            }
            if best_scored is None or score > best_scored[0]:
                best_scored = (score, plan_obj)

        if best_scored is None:
            return None, (
                f"扣减持仓 Theta 后 T1 盈亏比 {round(best_t1_seen, 2)} / 综合盈亏比 {round(best_blended_seen, 2)}，"
                f"未同时满足 T1≥{MIN_REWARD_RISK_T1} 且综合≥{MIN_REWARD_RISK_BLENDED} 门槛"
            )
        return best_scored[1], None

    def build_single_plan(self, raw_symbol: str) -> Tuple[int, Dict[str, Any]]:
        now_ts = float(self._clock())
        canon_sym, adapter, err_code = resolve_options_symbol(raw_symbol)
        if not canon_sym or not adapter:
            return 400, {
                "ok": False,
                "error": err_code or "invalid_symbol",
                "message": "请输入合法的美股（如 SPY、NVDA）或币安期权代码（如 BTCUSDT、XAUUSDT）",
            }

        session_code, us_closed, us_badge = get_us_market_session(now_ts)
        # 1. 先查到期日（避免对全部 < 7 DTE 的标的再多余抓取）
        st_base, base_doc = self.hub.get_options_hub(canon_sym, mode="single")
        if st_base != 200 or not base_doc.get("has_options"):
            return st_base, {
                "ok": False,
                "symbol": canon_sym,
                "status": "watch",
                "reason": base_doc.get("message") or "暂未查询到有效期权链",
                "hub": base_doc,
            }

        expirations = list(base_doc.get("expirations") or [])
        picked_exp, exp_err = self._pick_target_expiry(expirations)
        earnings_warn = self._get_earnings_warning(canon_sym, now_ts) if adapter == "yahoo" else None
        market_status_badge = us_badge if (adapter == "yahoo" and us_closed) else ""

        if not picked_exp:
            return 200, {
                "ok": True,
                "symbol": canon_sym,
                "display_name": base_doc.get("display_name") or canon_sym,
                "market": base_doc.get("market"),
                "source": base_doc.get("source"),
                "is_realtime": bool((base_doc.get("meta") or {}).get("is_realtime")),
                "delay_badge": (base_doc.get("meta") or {}).get("delay_badge"),
                "market_status_badge": market_status_badge,
                "earnings_warning": earnings_warn,
                "status": "watch",
                "watch_reason": exp_err or "无满足 >= 7 DTE 门槛的合约",
                "primary_plan": None,
                "hedge_plan": None,
                "hub": base_doc,
                "updated_at_utc": _utc_iso(now_ts),
            }

        target_exp_str = str(picked_exp["expiry"])
        if target_exp_str == base_doc.get("chain_expiry"):
            plan_hub = base_doc
        else:
            st_exp, exp_doc = self.hub.get_options_hub(canon_sym, expiry=target_exp_str, mode="single")
            plan_hub = exp_doc if (st_exp == 200 and exp_doc.get("has_options")) else base_doc

        ctx = self._build_trend_and_sr(canon_sym, plan_hub)
        bias = ctx.get("bias") or "NEUTRAL"
        if bias == "NEUTRAL":
            return 200, {
                "ok": True,
                "symbol": canon_sym,
                "display_name": plan_hub.get("display_name") or canon_sym,
                "market": plan_hub.get("market"),
                "source": plan_hub.get("source"),
                "is_realtime": bool((plan_hub.get("meta") or {}).get("is_realtime")),
                "delay_badge": (plan_hub.get("meta") or {}).get("delay_badge"),
                "market_status_badge": market_status_badge,
                "earnings_warning": earnings_warn,
                "status": "watch",
                "watch_reason": f"趋势尚不明朗（{ctx.get('trend_label')}），按宁缺毋滥原则保持观望",
                "primary_plan": None,
                "hedge_plan": None,
                "hub": plan_hub,
                "updated_at_utc": _utc_iso(now_ts),
            }

        primary_plan, fail_reason = self._evaluate_direction_plan(bias, plan_hub, ctx, is_hedge=False)
        if primary_plan is not None:
            primary_plan["market_status_badge"] = market_status_badge
            primary_plan["earnings_warning"] = earnings_warn
            primary_plan["updated_at_utc"] = _utc_iso(now_ts)

        opp_dir = "PUT" if bias == "CALL" else "CALL"
        hedge_plan, _ = self._evaluate_direction_plan(opp_dir, plan_hub, ctx, is_hedge=True)
        if hedge_plan is not None:
            hedge_plan["market_status_badge"] = market_status_badge
            hedge_plan["earnings_warning"] = earnings_warn
            hedge_plan["updated_at_utc"] = _utc_iso(now_ts)

        return 200, {
            "ok": True,
            "symbol": canon_sym,
            "display_name": plan_hub.get("display_name") or canon_sym,
            "market": plan_hub.get("market"),
            "source": plan_hub.get("source"),
            "is_realtime": bool((plan_hub.get("meta") or {}).get("is_realtime")),
            "delay_badge": (plan_hub.get("meta") or {}).get("delay_badge"),
            "market_status_badge": market_status_badge,
            "earnings_warning": earnings_warn,
            "status": "plan" if primary_plan is not None else "watch",
            "watch_reason": None if primary_plan is not None else (fail_reason or "暂未达高盈亏比结构门槛"),
            "primary_plan": primary_plan,
            "hedge_plan": hedge_plan,
            "hub": plan_hub,
            "updated_at_utc": _utc_iso(now_ts),
        }

    # ------------------------------------------------------------------
    # 广场预扫与秒级读取
    # ------------------------------------------------------------------
    def _scan_pool_subset(self, symbols: Tuple[str, ...]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(4, len(symbols))) as pool:
            futs = {pool.submit(self.build_single_plan, sym): sym for sym in symbols}
            for fut, sym in futs.items():
                try:
                    st, res = fut.result(timeout=15.0)
                    if st == 200 and isinstance(res, dict):
                        out[sym] = res
                except Exception as exc:
                    out[sym] = {
                        "ok": True,
                        "symbol": sym,
                        "status": "watch",
                        "watch_reason": f"扫描异常暂跳过 ({type(exc).__name__})",
                        "primary_plan": None,
                    }
        return out

    def refresh_feed_cache(
        self, force_binance: bool = True, force_us: bool = True, only_if_empty: bool = False
    ) -> None:
        with self._scan_inflight_lock:
            if only_if_empty:
                with self._feed_lock:
                    if self._binance_plans:
                        force_binance = False
                    if self._us_plans:
                        force_us = False
            if force_binance:
                b_res = self._scan_pool_subset(FEED_BINANCE_POOL)
                with self._feed_lock:
                    self._binance_plans = b_res
                    self._last_binance_scan_ts = float(self._clock())
            if force_us:
                u_res = self._scan_pool_subset(FEED_US_POOL)
                with self._feed_lock:
                    self._us_plans = u_res
                    self._last_us_scan_ts = float(self._clock())

    def get_feed(self) -> Tuple[int, Dict[str, Any]]:
        now_ts = float(self._clock())
        with self._feed_lock:
            has_b = bool(self._binance_plans)
            has_u = bool(self._us_plans)
        if not has_b or not has_u:
            self.refresh_feed_cache(force_binance=not has_b, force_us=not has_u, only_if_empty=True)

        with self._feed_lock:
            combined = list(self._binance_plans.values()) + list(self._us_plans.values())
            last_scan = max(self._last_binance_scan_ts, self._last_us_scan_ts)

        session_code, us_closed, _ = get_us_market_session(now_ts)

        plans: List[Dict[str, Any]] = []
        watch_list: List[Dict[str, Any]] = []

        for entry in combined:
            sym = str(entry.get("symbol") or "")
            primary = entry.get("primary_plan")
            if entry.get("status") == "plan" and isinstance(primary, dict):
                plans.append(primary)
            else:
                watch_list.append(
                    {
                        "symbol": sym,
                        "display_name": entry.get("display_name") or sym,
                        "market": entry.get("market") or ("crypto" if sym in BINANCE_BY_SYMBOL else "us"),
                        "is_realtime": bool(entry.get("is_realtime", False)),
                        "delay_badge": entry.get("delay_badge") or "",
                        "market_status_badge": entry.get("market_status_badge") or "",
                        "earnings_warning": entry.get("earnings_warning"),
                        "reason": entry.get("watch_reason") or "暂未达高盈亏比结构门槛",
                    }
                )

        # 排序规则：美股休市期间币安 0 延迟强制置顶；同组按模型评分降序
        def _sort_key(p: Dict[str, Any]) -> Tuple[int, float]:
            is_rt = 1 if p.get("is_realtime") else 0
            if us_closed:
                return (0 if is_rt else 1, -_finite_float(p.get("score"), 0.0))
            return (0, -_finite_float(p.get("score"), 0.0))

        plans.sort(key=_sort_key)
        watch_list.sort(key=lambda w: (0 if (us_closed and w.get("is_realtime")) else 1, w["symbol"]))

        return 200, {
            "ok": True,
            "session_code": session_code,
            "us_market_closed": us_closed,
            "sort_note": (
                "当前为美股非盘中时段，已自动将币安 0 延迟实时推演置顶"
                if us_closed
                else "美股常规盘中：按量化结构评分与盈亏比综合排序"
            ),
            "pool_count": len(FEED_ALL_POOL),
            "plan_count": len(plans),
            "watch_count": len(watch_list),
            "plans": plans,
            "watch_list": watch_list,
            "updated_at_utc": _utc_iso(last_scan or now_ts),
            "compliance_notice": "以下全部推演由 ZenoView 量化引擎根据技术结构、GEX 墙与 Black-Scholes 自动测算生成，仅作白盒研究参考，不构成任何投资建议。",
        }

    def get_feed_bytes(self) -> Tuple[int, bytes]:
        st, doc = self.get_feed()
        return st, json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")

    def get_plan(self, raw_symbol: str) -> Tuple[int, Dict[str, Any]]:
        canon_sym, adapter, err_code = resolve_options_symbol(raw_symbol)
        if not canon_sym or not adapter:
            return 400, {
                "ok": False,
                "error": err_code or "invalid_symbol",
                "message": "请输入合法的美股（如 SPY、NVDA）或币安期权代码（如 BTCUSDT、XAUUSDT）",
            }
        # 若在预扫缓存中直接命中，先秒级返回
        with self._feed_lock:
            cached = self._binance_plans.get(canon_sym) or self._us_plans.get(canon_sym)
        if cached is not None:
            # 去掉完整 hub 中的冗余? 保留 hub 供单票切换时零额外请求秒渲染模拟器与折叠 GEX
            return 200, cached

        def _load() -> Tuple[int, Dict[str, Any]]:
            return self.build_single_plan(canon_sym)

        return self._cache.get_or_load(f"plan:custom:{canon_sym}", CUSTOM_PLAN_TTL_SEC, _load)

    def get_plan_bytes(self, symbol: str) -> Tuple[int, bytes]:
        st, doc = self.get_plan(symbol)
        return st, json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
