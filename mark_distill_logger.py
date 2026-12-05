# -*- coding: utf-8 -*-
"""
独立只读模块：Mark 点位蒸馏数据采集与美东收盘自动判卷 (mark_distill_logger.py)

设计红线：
1. 纯追加只读数据层：严禁覆盖历史记录，绝不触碰 V5.4 / V5.5.1 策略参数及三份生产账本；
2. 零未来函数：T0 特征快照严格只使用 `bar_date < trade_date_et` 的已完成历史日 K 与 T0 实时报价；
3. 严格时序判卷：美东收盘 16:15 ET 后拉取常规盘 09:30-16:00 ET 5m K 线，按时间顺序模拟成交、
   保守同 K 止损，落盘至 `data_cache/mark_distill_outcomes.jsonl`。
"""

import json
import math
import os
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
    KST_TZ = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover
    ET_TZ = timezone(timedelta(hours=-5))
    KST_TZ = timezone(timedelta(hours=9))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SAMPLES_PATH = os.path.join(BASE_DIR, "data_cache", "mark_distill_samples.jsonl")
DEFAULT_OUTCOMES_PATH = os.path.join(BASE_DIR, "data_cache", "mark_distill_outcomes.jsonl")

_FILE_LOCK = threading.Lock()
_DAILY_BARS_CACHE: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}
_DAILY_CACHE_TTL_SEC = 1800.0  # 30 分钟内同标的同交易日复用日 K，减少上游请求


def _sf(val: Any) -> Optional[float]:
    try:
        if val is None or val == "" or isinstance(val, bool):
            return None
        fv = float(val)
        return fv if math.isfinite(fv) else None
    except Exception:
        return None


def resolve_trade_date_et(now_ts: Optional[float] = None) -> str:
    """
    统一对齐美股 23/5 交易日归属函数 (`us_session_23x5.resolve_us_trade_date_et`)：
      - 21:00 ET 起正式切入下一个美股交易日（例如周日 21:00 ET 归属周一，周四 22:35 ET 归属周五）；
      - 交易日 00:00-20:59 ET 归属当日；周末/节假日未到 21:00 ET 前归属最近交易日。
    """
    dt = datetime.fromtimestamp(float(now_ts) if now_ts is not None else time.time(), tz=ET_TZ)
    try:
        import us_session_23x5 as _u235
        return _u235.resolve_us_trade_date_et(dt)
    except Exception:
        d = dt.date()
        wd = d.weekday()
        if wd <= 4 and dt.hour < 21:
            return d.strftime("%Y-%m-%d")
        if wd <= 3 and dt.hour >= 21:
            return (d + timedelta(days=1)).strftime("%Y-%m-%d")
        add_days = 7 - wd
        return (d + timedelta(days=add_days)).strftime("%Y-%m-%d")


def _append_jsonl_record(path: str, record: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _FILE_LOCK:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)


def load_jsonl_records(path: str) -> List[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                s = raw.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        rows.append(obj)
                except Exception:
                    continue
    except Exception:
        return []
    return rows


def fetch_yahoo_daily_bars(ticker: str, timeout: float = 8.0) -> List[Dict[str, Any]]:
    """
    拉取近 6 个月日线 OHLCV（Yahoo v8 chart API），用于计算零未来函数技术特征。
    返回按日期升序排列的 [{"date": "YYYY-MM-DD", "open":..., "high":..., "low":..., "close":..., "volume":...}]。
    """
    tk = str(ticker or "").strip().upper()
    if not tk:
        return []
    today_key = datetime.now(ET_TZ).strftime("%Y-%m-%d")
    ck = (tk, today_key)
    now_t = time.time()
    cached = _DAILY_BARS_CACHE.get(ck)
    if cached and (now_t - cached[0]) < _DAILY_CACHE_TTL_SEC:
        return list(cached[1])

    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}"
        "?range=6mo&interval=1d"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="ignore"))
        rlist = (raw.get("chart") or {}).get("result") or []
        if not rlist:
            return []
        r0 = rlist[0] or {}
        ts_list = r0.get("timestamp") or []
        q0 = ((r0.get("indicators") or {}).get("quote") or [{}])[0] or {}
        opens = q0.get("open") or []
        highs = q0.get("high") or []
        lows = q0.get("low") or []
        closes = q0.get("close") or []
        vols = q0.get("volume") or []

        bars_by_date: Dict[str, Dict[str, Any]] = {}
        for i, ts in enumerate(ts_list):
            if ts is None:
                continue
            o = _sf(opens[i]) if i < len(opens) else None
            h = _sf(highs[i]) if i < len(highs) else None
            l = _sf(lows[i]) if i < len(lows) else None
            c = _sf(closes[i]) if i < len(closes) else None
            v = _sf(vols[i]) if i < len(vols) else 0.0
            if None in (o, h, l, c) or c <= 0 or h < l:
                continue
            dt_et = datetime.fromtimestamp(float(ts), tz=ET_TZ)
            d_str = dt_et.strftime("%Y-%m-%d")
            bars_by_date[d_str] = {
                "date": d_str,
                "open": round(o, 4),
                "high": round(h, 4),
                "low": round(l, 4),
                "close": round(c, 4),
                "volume": float(v or 0.0),
            }
        out = [bars_by_date[d] for d in sorted(bars_by_date.keys())]
        _DAILY_BARS_CACHE[ck] = (now_t, out)
        return list(out)
    except Exception:
        return []


def fetch_yahoo_rth_5m_bars(ticker: str, trade_date_et: str, timeout: float = 8.0) -> List[Dict[str, Any]]:
    """
    拉取指定美东交易日 `trade_date_et` 常规盘 09:30-16:00 ET 的 5m OHLCV（按时间严格升序）。
    """
    tk = str(ticker or "").strip().upper()
    if not tk or not trade_date_et:
        return []
    try:
        import us_market_calendar as _umc
        d_obj = datetime.strptime(trade_date_et, "%Y-%m-%d").date()
        close_min = _umc.get_us_market_close_minutes(d_obj)
    except Exception:
        d_obj = datetime.strptime(trade_date_et, "%Y-%m-%d").date()
        close_min = 16 * 60
    try:
        start_dt = datetime(d_obj.year, d_obj.month, d_obj.day, 9, 30, tzinfo=ET_TZ)
        end_dt = datetime(d_obj.year, d_obj.month, d_obj.day, close_min // 60, close_min % 60, tzinfo=ET_TZ) + timedelta(minutes=5)
        p1 = int(start_dt.timestamp()) - 300
        p2 = int(end_dt.timestamp()) + 300
    except Exception:
        return []

    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}"
        f"?period1={p1}&period2={p2}&interval=5m&includePrePost=false"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="ignore"))
        rlist = (raw.get("chart") or {}).get("result") or []
        if not rlist:
            return []
        r0 = rlist[0] or {}
        ts_list = r0.get("timestamp") or []
        q0 = ((r0.get("indicators") or {}).get("quote") or [{}])[0] or {}
        opens = q0.get("open") or []
        highs = q0.get("high") or []
        lows = q0.get("low") or []
        closes = q0.get("close") or []
        vols = q0.get("volume") or []

        bars: List[Dict[str, Any]] = []
        for i, ts in enumerate(ts_list):
            if ts is None:
                continue
            dt_et = datetime.fromtimestamp(float(ts), tz=ET_TZ)
            if dt_et.strftime("%Y-%m-%d") != trade_date_et:
                continue
            hm = dt_et.hour * 60 + dt_et.minute
            if hm < 9 * 60 + 30 or hm >= close_min:
                continue
            o = _sf(opens[i]) if i < len(opens) else None
            h = _sf(highs[i]) if i < len(highs) else None
            l = _sf(lows[i]) if i < len(lows) else None
            c = _sf(closes[i]) if i < len(closes) else None
            v = _sf(vols[i]) if i < len(vols) else 0.0
            if None in (o, h, l, c) or c <= 0 or h < l:
                continue
            bars.append({
                "ts": int(ts),
                "time_et": dt_et.strftime("%H:%M"),
                "open": round(o, 4),
                "high": round(h, 4),
                "low": round(l, 4),
                "close": round(c, 4),
                "volume": float(v or 0.0),
            })
        bars.sort(key=lambda b: b["ts"])
        return bars
    except Exception:
        return []


def compute_daily_technical_features(
    daily_bars: List[Dict[str, Any]],
    trade_date_et: str,
) -> Dict[str, Optional[float]]:
    """
    严格使用 `date < trade_date_et` 的已完成历史日 K 计算零未来函数技术特征：
      prev_close, prev_high, prev_low, atr_14, atr_pct,
      ma5, ma10, ma20, ma50, poc, fib_382, fib_500, fib_618, rsi_14
    """
    completed = [
        b for b in (daily_bars or [])
        if isinstance(b, dict) and str(b.get("date") or "") < str(trade_date_et)
    ]
    completed.sort(key=lambda b: str(b.get("date") or ""))

    out: Dict[str, Optional[float]] = {
        "prev_close": None,
        "prev_high": None,
        "prev_low": None,
        "atr_14": None,
        "atr_pct": None,
        "ma5": None,
        "ma10": None,
        "ma20": None,
        "ma50": None,
        "poc": None,
        "fib_382": None,
        "fib_500": None,
        "fib_618": None,
        "rsi_14": None,
    }
    if not completed:
        return out

    last = completed[-1]
    prev_c = _sf(last.get("close"))
    prev_h = _sf(last.get("high"))
    prev_l = _sf(last.get("low"))
    out["prev_close"] = round(prev_c, 4) if prev_c else None
    out["prev_high"] = round(prev_h, 4) if prev_h else None
    out["prev_low"] = round(prev_l, 4) if prev_l else None

    closes = [_sf(b.get("close")) for b in completed]
    closes = [c for c in closes if c is not None and c > 0]

    for n, k in ((5, "ma5"), (10, "ma10"), (20, "ma20"), (50, "ma50")):
        if len(closes) >= n:
            out[k] = round(sum(closes[-n:]) / n, 4)

    # ATR_14 (True Range 均值)
    trs: List[float] = []
    for i in range(1, len(completed)):
        h = _sf(completed[i].get("high"))
        l = _sf(completed[i].get("low"))
        pc = _sf(completed[i - 1].get("close"))
        if None not in (h, l, pc) and h >= l and pc > 0:
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if trs:
        win = trs[-14:] if len(trs) >= 14 else trs
        atr_14 = sum(win) / len(win)
        if atr_14 > 0:
            out["atr_14"] = round(atr_14, 4)
            if prev_c and prev_c > 0:
                out["atr_pct"] = round(atr_14 / prev_c * 100.0, 2)

    # 60 日波段斐波那契回撤位（从高点向下回撤 38.2% / 50.0% / 61.8%）+ 60 日量价 POC
    win60 = completed[-60:]
    hi60_vals = [_sf(b.get("high")) for b in win60 if _sf(b.get("high")) is not None]
    lo60_vals = [_sf(b.get("low")) for b in win60 if _sf(b.get("low")) is not None]
    if hi60_vals and lo60_vals:
        h60 = max(hi60_vals)
        l60 = min(lo60_vals)
        span60 = h60 - l60
        if span60 > 1e-9:
            out["fib_382"] = round(h60 - span60 * 0.382, 4)
            out["fib_500"] = round(h60 - span60 * 0.500, 4)
            out["fib_618"] = round(h60 - span60 * 0.618, 4)

            n_bins = 40
            bins = [0.0] * n_bins
            for b in win60:
                bh = _sf(b.get("high"))
                bl = _sf(b.get("low"))
                bc = _sf(b.get("close"))
                bv = _sf(b.get("volume")) or 0.0
                if None in (bh, bl, bc) or bv <= 0:
                    continue
                tp = (bh + bl + bc) / 3.0
                idx = int((tp - l60) / span60 * n_bins)
                idx = max(0, min(n_bins - 1, idx))
                bins[idx] += bv
            max_vol = max(bins)
            if max_vol > 0:
                poc_idx = bins.index(max_vol)
                out["poc"] = round(l60 + (poc_idx + 0.5) * (span60 / n_bins), 4)

    # RSI_14 (Wilder)
    if len(closes) >= 15:
        gains: List[float] = []
        losses: List[float] = []
        for i in range(1, len(closes)):
            diff = closes[i] - closes[i - 1]
            gains.append(max(diff, 0.0))
            losses.append(max(-diff, 0.0))
        avg_g = sum(gains[:14]) / 14.0
        avg_l = sum(losses[:14]) / 14.0
        for i in range(14, len(gains)):
            avg_g = (avg_g * 13.0 + gains[i]) / 14.0
            avg_l = (avg_l * 13.0 + losses[i]) / 14.0
        if avg_l <= 1e-12:
            out["rsi_14"] = 100.0
        else:
            rs = avg_g / avg_l
            out["rsi_14"] = round(100.0 - (100.0 / (1.0 + rs)), 1)

    return out


def compute_anchor_geometry(
    buy_px: Optional[float],
    sell_px: Optional[float],
    stop_px: Optional[float],
    features: Dict[str, Any],
) -> Dict[str, Any]:
    """
    自动锚点撞库（Geometry）：
      计算 buy_px 距 {S1, S2, PDL, POC, MA5, MA10, MA20, MA50, Fib_382, Fib_500, Fib_618}
      最近锚点名称、锚点价、有符号误差 % 与绝对误差 %，以及止损/止盈的 ATR 倍数。
    """
    candidates = {
        "S1": _sf(features.get("s1")),
        "S2": _sf(features.get("s2")),
        "PDL": _sf(features.get("prev_low")),
        "POC": _sf(features.get("poc")),
        "MA5": _sf(features.get("ma5")),
        "MA10": _sf(features.get("ma10")),
        "MA20": _sf(features.get("ma20")),
        "MA50": _sf(features.get("ma50")),
        "Fib_382": _sf(features.get("fib_382")),
        "Fib_500": _sf(features.get("fib_500")),
        "Fib_618": _sf(features.get("fib_618")),
    }

    nearest_name: Optional[str] = None
    nearest_px: Optional[float] = None
    nearest_err_pct: Optional[float] = None
    nearest_abs_err: Optional[float] = None

    b = _sf(buy_px)
    if b is not None and b > 0:
        best_abs = float("inf")
        for name, apx in candidates.items():
            if apx is None or apx <= 0:
                continue
            signed_err = (b - apx) / apx * 100.0
            abs_err = abs(signed_err)
            if abs_err < best_abs:
                best_abs = abs_err
                nearest_name = name
                nearest_px = round(apx, 4)
                nearest_err_pct = round(signed_err, 2)
                nearest_abs_err = round(abs_err, 2)

    atr_14 = _sf(features.get("atr_14"))
    s = _sf(sell_px)
    sl = _sf(stop_px)
    sl_in_atr = round((b - sl) / atr_14, 3) if (b and sl and atr_14 and atr_14 > 0) else None
    tp_in_atr = round((s - b) / atr_14, 3) if (b and s and atr_14 and atr_14 > 0) else None

    return {
        "nearest_buy_anchor": nearest_name,
        "nearest_buy_anchor_px": nearest_px,
        "nearest_buy_err_pct": nearest_err_pct,
        "nearest_buy_abs_err_pct": nearest_abs_err,
        "sl_in_atr": sl_in_atr,
        "tp_in_atr": tp_in_atr,
    }


def log_t0_samples(
    parsed_items: List[Dict[str, Any]],
    live_quotes: Dict[str, Any],
    snapshot: Dict[str, Any],
    price_snapshots: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
    samples_path: str = DEFAULT_SAMPLES_PATH,
    now_ts: Optional[float] = None,
    daily_bars_fetcher: Callable[[str], List[Dict[str, Any]]] = fetch_yahoo_daily_bars,
    existing_watch_tickers: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """
    在粘贴瞬间冻结每只标的的 T0 完整案发现场，严格追加写入 `mark_distill_samples.jsonl`。
    盘中改价自动识别并标记 `is_revision=True` 且递增 `version`。
    """
    if not parsed_items:
        return []
    now_t = float(now_ts if now_ts is not None else time.time())
    trade_date_et = resolve_trade_date_et(now_t)
    logged_at_utc = datetime.fromtimestamp(now_t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 读取已有记录以计算当日各标的版本号（只读，绝不覆盖）
    existing_rows = load_jsonl_records(samples_path)
    ver_map: Dict[Tuple[str, str], int] = {}
    for row in existing_rows:
        td = str(row.get("trade_date_et") or "")
        tk = str(row.get("ticker") or "").upper()
        v = int(row.get("version") or 1)
        if td and tk:
            ver_map[(td, tk)] = max(ver_map.get((td, tk), 0), v)

    snap_tickers = (snapshot.get("tickers") or {}) if isinstance(snapshot, dict) else {}
    lq_map = (live_quotes.get("q") or live_quotes.get("quotes") or {}) if isinstance(live_quotes, dict) else {}
    session_type = str(
        (live_quotes.get("session") if isinstance(live_quotes, dict) else None)
        or (snapshot.get("session_code") if isinstance(snapshot, dict) else None)
        or "REGULAR"
    ).upper()
    vix_spot = _sf(((snapshot.get("vix_regime") or {}).get("vix_spot")) if isinstance(snapshot, dict) else None)
    market_regime = str((snapshot.get("market_regime") or "") if isinstance(snapshot, dict) else "")
    market_regime_cn = str((snapshot.get("market_regime_cn") or "") if isinstance(snapshot, dict) else "")

    written: List[Dict[str, Any]] = []
    for item in parsed_items:
        tk = str(item.get("ticker") or "").upper()
        if not tk:
            continue
        prev_ver = ver_map.get((trade_date_et, tk), 0)
        version = prev_ver + 1
        is_revision = bool(prev_ver > 0 or (existing_watch_tickers and tk in existing_watch_tickers))
        ver_map[(trade_date_et, tk)] = version

        buy_px = _sf(item.get("buy"))
        sell_px = _sf(item.get("sell"))
        stop_px = _sf(item.get("stop"))

        tp_pct = round((sell_px - buy_px) / buy_px * 100.0, 2) if (buy_px and sell_px and buy_px > 0) else None
        sl_pct = round((buy_px - stop_px) / buy_px * 100.0, 2) if (buy_px and stop_px and buy_px > 0) else None
        rr_ratio = (
            round((sell_px - buy_px) / (buy_px - stop_px), 2)
            if (buy_px and sell_px and stop_px and buy_px > stop_px and sell_px > buy_px)
            else None
        )

        # T0 实时价
        pinfo = (price_snapshots or {}).get(tk) if isinstance(price_snapshots, dict) else None
        curr_px = _sf(pinfo.get("price")) if isinstance(pinfo, dict) else None
        if curr_px is None:
            lq_it = lq_map.get(tk) if isinstance(lq_map, dict) else None
            if isinstance(lq_it, dict):
                curr_px = _sf(lq_it.get("p")) if session_type == "REGULAR" else (_sf(lq_it.get("ep")) or _sf(lq_it.get("p")))

        snap_it = snap_tickers.get(tk) if isinstance(snap_tickers, dict) else None
        in_pool = isinstance(snap_it, dict)

        # 严格零未来函数日线特征
        daily_bars = daily_bars_fetcher(tk) if callable(daily_bars_fetcher) else []
        tech = compute_daily_technical_features(daily_bars, trade_date_et=trade_date_et)

        s1 = _sf(snap_it.get("s1")) if in_pool else None
        s2 = _sf(snap_it.get("s2")) if in_pool else None
        r1 = _sf(snap_it.get("r1")) if in_pool else None
        r2 = _sf(snap_it.get("r2")) if in_pool else None
        rsi_14 = _sf(snap_it.get("rsi_14")) if (in_pool and _sf(snap_it.get("rsi_14")) is not None) else tech["rsi_14"]
        ma50 = tech["ma50"] if tech["ma50"] is not None else (_sf(snap_it.get("ma50")) if in_pool else None)

        features = {
            "curr_px": round(curr_px, 4) if curr_px else None,
            "session_type": session_type,
            "in_pool": in_pool,
            "prev_close": tech["prev_close"],
            "prev_high": tech["prev_high"],
            "prev_low": tech["prev_low"],
            "atr_14": tech["atr_14"],
            "atr_pct": tech["atr_pct"],
            "s1": s1,
            "s2": s2,
            "r1": r1,
            "r2": r2,
            "poc": tech["poc"],
            "ma5": tech["ma5"],
            "ma10": tech["ma10"],
            "ma20": tech["ma20"],
            "ma50": ma50,
            "fib_382": tech["fib_382"],
            "fib_500": tech["fib_500"],
            "fib_618": tech["fib_618"],
            "rsi_14": rsi_14,
            "vix": vix_spot,
            "market_regime": market_regime,
            "market_regime_cn": market_regime_cn,
        }
        geom = compute_anchor_geometry(buy_px, sell_px, stop_px, features)

        record = {
            "sample_id": f"{trade_date_et}:{tk}:v{version}",
            "trade_date_et": trade_date_et,
            "logged_at_utc": logged_at_utc,
            "ticker": tk,
            "version": version,
            "is_revision": is_revision,
            "buy_px": buy_px,
            "sell_px": sell_px,
            "stop_px": stop_px,
            "tp_pct": tp_pct,
            "sl_pct": sl_pct,
            "rr_ratio": rr_ratio,
            "raw_line": str(item.get("raw_line") or "").strip(),
            **features,
            **geom,
        }
        _append_jsonl_record(samples_path, record)
        written.append(record)

    return written


def grade_sample_on_5m_bars(
    sample: Dict[str, Any],
    bars_5m: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """
    严格按美东常规盘 09:30-16:00 ET 的 5m OHLCV 顺序模拟单条样本判卷：
      - 全天最低价从未 <= buy_px -> MISSED；
      - 触及 buy_px 后按后续 K 线先后顺序判定 TP_WIN vs SL_LOSS；
      - 同根 K 线同时触及 sell_px 与 stop_px 按保守原则判 SL_LOSS；
      - 收盘均未触及则按 16:00 最后一根 5m 收盘价判 EOD_CLOSE 并计算实得收益率；
      - 同步计算入场后 MFE_pct（最大浮盈）与 MAE_pct（最大浮亏）。
    """
    buy_px = _sf(sample.get("buy_px"))
    sell_px = _sf(sample.get("sell_px"))
    stop_px = _sf(sample.get("stop_px"))
    if buy_px is None or buy_px <= 0 or not bars_5m:
        return None

    # 强制隔离常规盘：若 bar 携带 time_et，严格仅保留 09:30 <= time_et < close_min（常规 16:00 / 半日市 13:00 ET）
    close_min_g = 16 * 60
    td_g = str(sample.get("trade_date_et") or "")
    if td_g:
        try:
            import us_market_calendar as _umc_g
            close_min_g = _umc_g.get_us_market_close_minutes(datetime.strptime(td_g, "%Y-%m-%d").date())
        except Exception:
            close_min_g = 16 * 60

    filtered_bars: List[Dict[str, Any]] = []
    for b in bars_5m:
        if not isinstance(b, dict):
            continue
        bt_str = str(b.get("time_et") or "").strip()
        if bt_str and ":" in bt_str:
            try:
                hh, mm = bt_str.split(":", 1)
                hm_b = int(hh) * 60 + int(mm)
                if hm_b < 9 * 60 + 30 or hm_b >= close_min_g:
                    continue
            except Exception:
                pass
        filtered_bars.append(b)
    if not filtered_bars:
        return None

    ordered = sorted(filtered_bars, key=lambda b: int(b.get("ts") or 0))
    day_lows = [_sf(b.get("low")) for b in ordered if _sf(b.get("low")) is not None]
    day_highs = [_sf(b.get("high")) for b in ordered if _sf(b.get("high")) is not None]
    if not day_lows or not day_highs:
        return None
    day_low = min(day_lows)
    day_high = max(day_highs)
    eod_close = _sf(ordered[-1].get("close"))

    base = {
        "sample_id": sample.get("sample_id"),
        "trade_date_et": sample.get("trade_date_et"),
        "ticker": sample.get("ticker"),
        "version": sample.get("version", 1),
        "is_revision": bool(sample.get("is_revision", False)),
        "buy_px": buy_px,
        "sell_px": sell_px,
        "stop_px": stop_px,
        "bars_count": len(ordered),
        "day_low": round(day_low, 4),
        "day_high": round(day_high, 4),
        "eod_close": round(eod_close, 4) if eod_close else None,
        "graded_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    # 1) 全天未触及买点 -> MISSED
    if day_low > buy_px:
        return {
            **base,
            "outcome": "MISSED",
            "filled": False,
            "entry_time_et": None,
            "exit_time_et": None,
            "exit_px": None,
            "realized_ret_pct": None,
            "mfe_pct": None,
            "mae_pct": None,
            "miss_gap_pct": round((day_low - buy_px) / buy_px * 100.0, 2),
        }

    # 2) 按时间顺序模拟成交与后续出场
    entered = False
    entry_time_et: Optional[str] = None
    max_high = buy_px
    min_low = buy_px
    outcome: Optional[str] = None
    exit_px: Optional[float] = None
    exit_time_et: Optional[str] = None

    for b in ordered:
        bh = _sf(b.get("high"))
        bl = _sf(b.get("low"))
        bc = _sf(b.get("close"))
        bt = str(b.get("time_et") or "")
        if None in (bh, bl, bc):
            continue

        if not entered:
            if bl <= buy_px:
                entered = True
                entry_time_et = bt
                # 入场当根 K 线：先更新极端回撤并保守判止损；若未止损且收盘站上卖点才判当根止盈
                min_low = min(min_low, bl)
                max_high = max(max_high, bc)
                if stop_px is not None and bl <= stop_px:
                    outcome = "SL_LOSS"
                    exit_px = stop_px
                    exit_time_et = bt
                    break
                if sell_px is not None and bc >= sell_px:
                    max_high = max(max_high, bh)
                    outcome = "TP_WIN"
                    exit_px = sell_px
                    exit_time_et = bt
                    break
            continue

        # 入场后后续 K 线：先更新 MFE/MAE，再严格保守判卷（同 K 同触判 SL_LOSS）
        max_high = max(max_high, bh)
        min_low = min(min_low, bl)
        hit_stop = (stop_px is not None and bl <= stop_px)
        hit_tp = (sell_px is not None and bh >= sell_px)

        if hit_stop:
            outcome = "SL_LOSS"
            exit_px = stop_px
            exit_time_et = bt
            break
        if hit_tp:
            outcome = "TP_WIN"
            exit_px = sell_px
            exit_time_et = bt
            break

    if outcome is None:
        outcome = "EOD_CLOSE"
        exit_px = eod_close
        exit_time_et = str(ordered[-1].get("time_et") or "16:00")

    realized_ret_pct = (
        round((exit_px - buy_px) / buy_px * 100.0, 2)
        if (exit_px is not None and buy_px > 0)
        else None
    )
    mfe_pct = round(max(0.0, (max_high - buy_px) / buy_px * 100.0), 2)
    mae_pct = round(min(0.0, (min_low - buy_px) / buy_px * 100.0), 2)

    return {
        **base,
        "outcome": outcome,
        "filled": True,
        "entry_time_et": entry_time_et,
        "exit_time_et": exit_time_et,
        "exit_px": round(exit_px, 4) if exit_px is not None else None,
        "realized_ret_pct": realized_ret_pct,
        "mfe_pct": mfe_pct,
        "mae_pct": mae_pct,
        "miss_gap_pct": 0.0,
    }


def grade_due_samples(
    samples_path: str = DEFAULT_SAMPLES_PATH,
    outcomes_path: str = DEFAULT_OUTCOMES_PATH,
    now_ts: Optional[float] = None,
    bars_5m_fetcher: Callable[[str, str], List[Dict[str, Any]]] = fetch_yahoo_rth_5m_bars,
) -> List[Dict[str, Any]]:
    """
    自动判卷到期样本：
      - 仅当 `trade_date_et < today_et` 或 (`trade_date_et == today_et` 且 `now_et >= 16:15 ET`) 才判卷；
      - 已写入 `outcomes_path` 的 `sample_id` 严格跳过（幂等去重、绝不重复写）。
    """
    now_et = datetime.fromtimestamp(float(now_ts) if now_ts is not None else time.time(), tz=ET_TZ)
    today_et = now_et.strftime("%Y-%m-%d")
    try:
        import us_market_calendar as _umc_due
        today_close_min = _umc_due.get_us_market_close_minutes(now_et.date())
    except Exception:
        today_close_min = 16 * 60
    after_close_gate = (now_et.hour * 60 + now_et.minute) >= (today_close_min + 15)

    samples = load_jsonl_records(samples_path)
    if not samples:
        return []
    existing_outcomes = load_jsonl_records(outcomes_path)
    graded_ids = {str(o.get("sample_id") or "") for o in existing_outcomes if o.get("sample_id")}

    # 同日同标的缓存 5m bars，避免同一标的多版本重复请求 Yahoo
    bars_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    newly_graded: List[Dict[str, Any]] = []

    for s in samples:
        sid = str(s.get("sample_id") or "")
        td = str(s.get("trade_date_et") or "")
        tk = str(s.get("ticker") or "").upper()
        if not sid or not td or not tk or sid in graded_ids:
            continue
        is_due = (td < today_et) or (td == today_et and after_close_gate)
        if not is_due:
            continue

        ck = (tk, td)
        if ck not in bars_cache:
            bars_cache[ck] = bars_5m_fetcher(tk, td) if callable(bars_5m_fetcher) else []
        bars = bars_cache[ck]
        if not bars:
            continue

        res = grade_sample_on_5m_bars(s, bars)
        if res is not None:
            _append_jsonl_record(outcomes_path, res)
            graded_ids.add(sid)
            newly_graded.append(res)

    return newly_graded


def compute_distill_statistics(
    samples_path: str = DEFAULT_SAMPLES_PATH,
    outcomes_path: str = DEFAULT_OUTCOMES_PATH,
) -> Dict[str, Any]:
    """
    汇总蒸馏统计指标（供 `#mark提示` 的 `复盘` / `蒸馏统计` 指令展示）：
      - 累计样本数（总记录数 / 独立交易数 / 改价条数 / 已判卷数）
      - 接单率、真实胜率、平均盈亏比、实得均收益、平均 MFE / MAE
      - Mark 买点命中率最高的前 3 大技术锚点（附平均误差 %）
      - 止盈/止损的平均 ATR 倍数分布
    """
    samples = load_jsonl_records(samples_path)
    outcomes = load_jsonl_records(outcomes_path)
    out_by_id = {str(o.get("sample_id") or ""): o for o in outcomes if o.get("sample_id")}

    total_samples = len(samples)
    revisions_count = sum(1 for s in samples if s.get("is_revision"))

    # 按 (trade_date_et, ticker) 取最终版本作为独立交易口径，防改价重复计票
    latest_by_trade: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for s in samples:
        td = str(s.get("trade_date_et") or "")
        tk = str(s.get("ticker") or "").upper()
        if not td or not tk:
            continue
        key = (td, tk)
        prev = latest_by_trade.get(key)
        if prev is None or int(s.get("version") or 1) >= int(prev.get("version") or 1):
            latest_by_trade[key] = s

    unique_samples = list(latest_by_trade.values())
    unique_count = len(unique_samples)

    graded_pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for s in unique_samples:
        sid = str(s.get("sample_id") or "")
        if sid in out_by_id:
            graded_pairs.append((s, out_by_id[sid]))

    graded_count = len(graded_pairs)
    cnt_tp = sum(1 for _, o in graded_pairs if o.get("outcome") == "TP_WIN")
    cnt_sl = sum(1 for _, o in graded_pairs if o.get("outcome") == "SL_LOSS")
    cnt_eod = sum(1 for _, o in graded_pairs if o.get("outcome") == "EOD_CLOSE")
    cnt_missed = sum(1 for _, o in graded_pairs if o.get("outcome") == "MISSED")
    filled_count = cnt_tp + cnt_sl + cnt_eod

    fill_rate_pct = round(filled_count / graded_count * 100.0, 1) if graded_count > 0 else None
    decided_wins = sum(1 for _, o in graded_pairs if o.get("filled") and (_sf(o.get("realized_ret_pct")) or 0.0) > 0)
    win_rate_pct = round(decided_wins / filled_count * 100.0, 1) if filled_count > 0 else None
    tp_vs_sl_rate_pct = round(cnt_tp / (cnt_tp + cnt_sl) * 100.0, 1) if (cnt_tp + cnt_sl) > 0 else None

    rets = [_sf(o.get("realized_ret_pct")) for _, o in graded_pairs if o.get("filled") and _sf(o.get("realized_ret_pct")) is not None]
    pos_rets = [r for r in rets if r > 0]
    neg_rets = [abs(r) for r in rets if r < 0]
    avg_ret_pct = round(sum(rets) / len(rets), 2) if rets else None
    realized_rr = (
        round((sum(pos_rets) / len(pos_rets)) / (sum(neg_rets) / len(neg_rets)), 2)
        if (pos_rets and neg_rets)
        else None
    )
    mfes = [_sf(o.get("mfe_pct")) for _, o in graded_pairs if o.get("filled") and _sf(o.get("mfe_pct")) is not None]
    maes = [_sf(o.get("mae_pct")) for _, o in graded_pairs if o.get("filled") and _sf(o.get("mae_pct")) is not None]
    avg_mfe_pct = round(sum(mfes) / len(mfes), 2) if mfes else None
    avg_mae_pct = round(sum(maes) / len(maes), 2) if maes else None

    # 计划 RR 与 ATR 倍数分布（覆盖全部独立样本，即便尚未收盘判卷也可立即可见！）
    plan_rrs = [_sf(s.get("rr_ratio")) for s in unique_samples if _sf(s.get("rr_ratio")) is not None]
    sl_atrs = [_sf(s.get("sl_in_atr")) for s in unique_samples if _sf(s.get("sl_in_atr")) is not None]
    tp_atrs = [_sf(s.get("tp_in_atr")) for s in unique_samples if _sf(s.get("tp_in_atr")) is not None]

    avg_plan_rr = round(sum(plan_rrs) / len(plan_rrs), 2) if plan_rrs else None
    avg_sl_atr = round(sum(sl_atrs) / len(sl_atrs), 2) if sl_atrs else None
    avg_tp_atr = round(sum(tp_atrs) / len(tp_atrs), 2) if tp_atrs else None
    sl_atr_range = (round(min(sl_atrs), 2), round(max(sl_atrs), 2)) if sl_atrs else None
    tp_atr_range = (round(min(tp_atrs), 2), round(max(tp_atrs), 2)) if tp_atrs else None

    # 买点技术锚点撞库 Top 3（统计命中次数、占比、平均绝对误差）
    anchor_counter: Counter = Counter()
    anchor_errs: Dict[str, List[float]] = {}
    anchor_valid_total = 0
    for s in unique_samples:
        anc = s.get("nearest_buy_anchor")
        abse = _sf(s.get("nearest_buy_abs_err_pct"))
        if anc:
            anchor_counter[anc] += 1
            anchor_valid_total += 1
            if abse is not None:
                anchor_errs.setdefault(anc, []).append(abse)

    top_anchors: List[Dict[str, Any]] = []
    for anc, cnt in anchor_counter.most_common(3):
        errs = anchor_errs.get(anc) or []
        top_anchors.append({
            "anchor": anc,
            "count": cnt,
            "share_pct": round(cnt / anchor_valid_total * 100.0, 1) if anchor_valid_total > 0 else 0.0,
            "avg_abs_err_pct": round(sum(errs) / len(errs), 2) if errs else None,
        })

    return {
        "total_samples": total_samples,
        "unique_samples": unique_count,
        "revisions_count": revisions_count,
        "graded_count": graded_count,
        "filled_count": filled_count,
        "cnt_tp": cnt_tp,
        "cnt_sl": cnt_sl,
        "cnt_eod": cnt_eod,
        "cnt_missed": cnt_missed,
        "fill_rate_pct": fill_rate_pct,
        "win_rate_pct": win_rate_pct,
        "tp_vs_sl_rate_pct": tp_vs_sl_rate_pct,
        "realized_rr": realized_rr,
        "avg_plan_rr": avg_plan_rr,
        "avg_ret_pct": avg_ret_pct,
        "avg_mfe_pct": avg_mfe_pct,
        "avg_mae_pct": avg_mae_pct,
        "top_anchors": top_anchors,
        "avg_sl_atr": avg_sl_atr,
        "avg_tp_atr": avg_tp_atr,
        "sl_atr_range": sl_atr_range,
        "tp_atr_range": tp_atr_range,
    }


def build_distill_stats_embed(stats: Dict[str, Any]) -> Dict[str, Any]:
    """构建 `#mark提示` 的 `复盘` / `蒸馏统计` Discord Embed 卡片。"""
    now_kst = datetime.now(KST_TZ).strftime("%m-%d %H:%M KST")
    if not stats or stats.get("total_samples", 0) == 0:
        return {
            "title": "🧪 Mark 点位蒸馏统计（暂无样本）",
            "description": "尚未采集到任何 T0 样本。往 `#mark提示` 粘贴 Mark 点位后将自动冻结 T0 特征并在每交易日 16:15 ET 自动判卷。",
            "color": 0x64748B,
            "footer": {"text": f"Mark 蒸馏采集器 · {now_kst}"},
        }

    lines: List[str] = [
        f"**📦 样本累计**：总记录 `{stats['total_samples']}` 条（独立交易 `{stats['unique_samples']}` 笔 · 盘中改价 `{stats['revisions_count']}` 条 · 已判卷 `{stats['graded_count']}` 笔）"
    ]

    if stats["graded_count"] > 0:
        fill_s = f"{stats['fill_rate_pct']}%" if stats["fill_rate_pct"] is not None else "--"
        wr_s = f"{stats['win_rate_pct']}%" if stats["win_rate_pct"] is not None else "--"
        rr_s = f"{stats['realized_rr']}x" if stats["realized_rr"] is not None else "--"
        ret_s = f"{stats['avg_ret_pct']:+.2f}%" if stats["avg_ret_pct"] is not None else "--"
        mfe_s = f"+{stats['avg_mfe_pct']:.2f}%" if stats["avg_mfe_pct"] is not None else "--"
        mae_s = f"{stats['avg_mae_pct']:.2f}%" if stats["avg_mae_pct"] is not None else "--"
        lines.append(
            f"**📊 实盘判卷**：接单率 `{fill_s}`（接单 `{stats['filled_count']}` / 踏空 `{stats['cnt_missed']}`）\n"
            f"└ 胜率 `{wr_s}`（止盈 `{stats['cnt_tp']}` · 止损 `{stats['cnt_sl']}` · 收盘平 `{stats['cnt_eod']}`）｜实得盈亏比 `{rr_s}`｜均收益 `{ret_s}`\n"
            f"└ 入场后均最大浮盈 MFE `{mfe_s}` ｜均最大浮亏 MAE `{mae_s}`"
        )
    else:
        lines.append("**📊 实盘判卷**：`0` 笔已判卷（将在每个美东交易日 `16:15 ET` 收盘后自动拉取 5m K 线判卷）")

    # Top 3 技术锚点撞库
    top_anc = stats.get("top_anchors") or []
    if top_anc:
        anc_lines = []
        for idx, a in enumerate(top_anc, 1):
            err_s = f"均误差 `{a['avg_abs_err_pct']:.2f}%`" if a.get("avg_abs_err_pct") is not None else ""
            anc_lines.append(f"{idx}. **{a['anchor']}** — `{a['count']}` 次 (`{a['share_pct']}%`) {err_s}")
        lines.append("**🎯 Mark 买点最常贴近 Top 3 技术锚点**\n" + "\n".join(anc_lines))

    # ATR 倍数分布与计划盈亏比
    atr_bits = []
    if stats.get("avg_tp_atr") is not None:
        r_tp = stats.get("tp_atr_range")
        rng = f" ({r_tp[0]}~{r_tp[1]}x)" if r_tp else ""
        atr_bits.append(f"止盈均 `{stats['avg_tp_atr']}x ATR14`{rng}")
    if stats.get("avg_sl_atr") is not None:
        r_sl = stats.get("sl_atr_range")
        rng = f" ({r_sl[0]}~{r_sl[1]}x)" if r_sl else ""
        atr_bits.append(f"止损均 `{stats['avg_sl_atr']}x ATR14`{rng}")
    if stats.get("avg_plan_rr") is not None:
        atr_bits.append(f"计划均盈亏比 `{stats['avg_plan_rr']}x`")
    if atr_bits:
        lines.append("**📐 波动率几何分布**\n" + " ｜ ".join(atr_bits))

    return {
        "title": "🧪 Mark 点位蒸馏复盘与统计面板",
        "description": "\n\n".join(lines),
        "color": 0x8B5CF6,
        "footer": {"text": f"零未来函数 T0 冻结 + 16:15 ET 5m 保守判卷 · {now_kst}"},
    }
