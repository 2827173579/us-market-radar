#!/usr/bin/env python3
"""
discord_sentinel.py - US Market Multi-Tier Quantitative Sentinel & Sector Inspection
Standalone CLI & Daemon Service with Discord Webhook Rich-Text Integration.

M0 Stub Interface Contracts defined per PROJECT.md and TEST_INFRA.md.
Detailed implementations to be completed in:
- M1: 5 Core Engineering Corrections & Data Pipeline
- M2: 5 Tiers Quantitative Engine & Resonance
- M3: Discord Embed Formatting, CLI & Radar Linkage
"""

import os
import sys
import time
import math
import json
from datetime import datetime, timedelta
import threading
from typing import Dict, Any, List, Optional, Tuple, Union
import pandas as pd
import numpy as np

# Ensure UTF-8 output on Windows terminal
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

def load_env_file(env_path: Optional[str] = None) -> None:
    """安全加载本地 .env 文件至 os.environ"""
    if env_path is None:
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        from dotenv import load_dotenv
        if os.path.exists(env_path):
            load_dotenv(env_path, override=False)
            return
    except ImportError:
        pass
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip("'\"")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except Exception:
            pass

load_env_file()
try:
    import shared_alert_state
except Exception:
    shared_alert_state = None
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_SENTINEL_WEBHOOK_URL = os.environ.get("DISCORD_SENTINEL_WEBHOOK_URL", "").strip()


def get_sentinel_webhook_url():
    """每日四次策略唯一来源：SENTINEL 优先，旧主变量次之；绝不借用 Claw/防御频道。"""
    return os.environ.get("DISCORD_SENTINEL_WEBHOOK_URL", "").strip() or os.environ.get("DISCORD_WEBHOOK_URL", DISCORD_WEBHOOK_URL).strip()

# 与主雷达 77 只对齐。另保留哨兵策略自己要用的 TQQQ、BTC-USD、SCHD（因子 Y）。
# MARA 已从主池删除，这里不再巡检。
SENTINEL_UNIVERSE_TIERS: Dict[str, List[str]] = {
    "TIER_1_3X": ["SOXL", "SOXS", "TQQQ", "SQQQ", "KORU"],
    "TIER_2_CORE": [
        "SPY", "MRVL", "LITE", "FN", "GLW", "BE", "PLTR", "MSFT", "NOW", "COHR", "CRDO", "NBIS", "APLD", "MRNA",
        "AAOI", "AXTI", "ASTS", "RKLB", "FLY", "LUNR", "NASA", "SPCX",
    ],
    "TIER_3_CHIPS": [
        "SOXX", "SMH", "NVDA", "AVGO", "TSM", "ASML", "AMD", "INTC", "MU", "STX", "WDC", "SNDK",
        "QCOM", "AMAT", "SKHY",
    ],
    "TIER_4_TECH": [
        "QQQ", "BTC-USD", "MSTR", "COIN", "AAPL", "GOOGL", "AMZN", "META", "TSLA", "ORCL", "DELL", "CRWV",
        "VRT", "HPE", "CRWD",
    ],
    "TIER_5_DEFENSE": [
        "SCHD", "KO", "GLD", "VST", "CEG", "TLT", "VIXY",
        "DIA", "IWM", "IGV", "MCD", "PEP", "LLY", "NKE", "AXP", "OKLO", "FPS",
        "JPM", "XOM", "WMT", "CAT",
    ],
}

ALL_SENTINEL_TICKERS: List[str] = [
    sym for tier_syms in SENTINEL_UNIVERSE_TIERS.values() for sym in tier_syms
]

TIER_METADATA = {
    "TIER_1_3X": {"title": "👑 【置顶】3X多空杠杆决战台", "color": 15844367},
    "TIER_2_CORE": {"title": "⚡ 【第二梯队】核心高弹性与重点池", "color": 10181046},
    "TIER_3_CHIPS": {"title": "🖥️ 【第三梯队】芯片半导体与存储硬件", "color": 3447003},
    "TIER_4_TECH": {"title": "🌐 【第四梯队】科技巨头、AI云与加密", "color": 5793266},
    "TIER_5_DEFENSE": {"title": "🛡️ 【第五梯队】神秘因子Y与宏观防御", "color": 3066993},
}


# ==============================================================================
# Tier 1: 5 Core Engineering Corrections (Implemented in M1)
# ==============================================================================

# In-memory market data cache with TTL
_SENTINEL_MARKET_CACHE: Dict[str, Any] = {
    "timestamp": 0.0,
    "data": None,
    "tickers": []
}

def clear_sentinel_market_cache() -> None:
    """清空本地内存行情缓存"""
    global _SENTINEL_MARKET_CACHE
    _SENTINEL_MARKET_CACHE = {
        "timestamp": 0.0,
        "data": None,
        "tickers": []
    }


def aggregate_1h_to_4h_df(df_1h: pd.DataFrame, ticker: str = "") -> pd.DataFrame:
    """
    4H K线聚合引擎 (严禁跨日拼接):
    - 美股 RTH (09:30~16:00 ET): 每日固定 2 根 Bar (Bar 1: 09:30..12:30; Bar 2: 13:30..15:30)
    - 加密货币 (BTC-USD 24/7): 每日固定按 4 小时分片，严禁跨 UTC 日期拼接
    """
    if df_1h is None or df_1h.empty:
        return pd.DataFrame()

    df = df_1h.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    ticker_upper = (ticker or "").upper()
    is_crypto = ticker_upper in ("BTC", "BTC-USD") or "BTC" in ticker_upper

    if is_crypto:
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        else:
            df.index = df.index.tz_convert("UTC")

        records = []
        for dt, day_df in df.groupby(df.index.date, sort=False):
            day_sorted = day_df.sort_index()
            for i in range(0, len(day_sorted), 4):
                chunk = day_sorted.iloc[i : i + 4]
                if chunk.empty:
                    continue
                records.append({
                    "Datetime": chunk.index[0],
                    "Open": float(chunk["Open"].iloc[0]),
                    "High": float(chunk["High"].max()),
                    "Low": float(chunk["Low"].min()),
                    "Close": float(chunk["Close"].iloc[-1]),
                    "Volume": float(chunk["Volume"].sum()) if "Volume" in chunk else 0.0,
                })
        if not records:
            return pd.DataFrame()
        res_df = pd.DataFrame(records).set_index("Datetime")
        return res_df
    else:
        # 美股标的：统一转换至 America/New_York 时区
        if df.index.tz is None:
            df.index = df.index.tz_localize("America/New_York")
        else:
            df.index = df.index.tz_convert("America/New_York")

        records = []
        for dt, day_df in df.groupby(df.index.date, sort=False):
            day_sorted = day_df.sort_index()
            # 过滤仅保留 RTH 时段 (09:30 ~ 16:00 ET)
            ny_hr = day_sorted.index.hour + day_sorted.index.minute / 60.0
            rth_df = day_sorted[(ny_hr >= 9.5) & (ny_hr < 16.0)]
            if rth_df.empty:
                continue

            bar1_mask = (rth_df.index.hour < 13) | ((rth_df.index.hour == 13) & (rth_df.index.minute < 30))
            bar1_df = rth_df[bar1_mask]
            bar2_df = rth_df[~bar1_mask]

            for chunk in [bar1_df, bar2_df]:
                if chunk.empty:
                    continue
                records.append({
                    "Datetime": chunk.index[0],
                    "Open": float(chunk["Open"].iloc[0]),
                    "High": float(chunk["High"].max()),
                    "Low": float(chunk["Low"].min()),
                    "Close": float(chunk["Close"].iloc[-1]),
                    "Volume": float(chunk["Volume"].sum()) if "Volume" in chunk else 0.0,
                })

        if not records:
            return pd.DataFrame()
        res_df = pd.DataFrame(records).set_index("Datetime")
        return res_df


def append_realtime_snapshot_bar(df_bars: pd.DataFrame, realtime_price: float, current_session: str) -> pd.DataFrame:
    """
    盘前/盘后实时价防篡改历史 K 线:
    在盘前(<09:30 ET)或盘后(>16:00 ET)时，严禁覆盖历史收盘 Bar;
    在末尾临时 append 快照 Bar 用于参与实时 RSI 计算，保持历史 K 线纯净。
    """
    if df_bars is None or df_bars.empty:
        return df_bars
    if realtime_price is None or realtime_price <= 0:
        return df_bars

    df_calc = df_bars.copy()
    last_close = float(df_calc["Close"].iloc[-1])

    ext_sessions = ("PRE_MARKET", "POST_MARKET", "OVERNIGHT", "WEEKEND")
    if current_session in ext_sessions:
        if abs(realtime_price - last_close) > 1e-4:
            if df_calc.index.tz is not None:
                now_idx = pd.Timestamp.now(tz=df_calc.index.tz)
            else:
                now_idx = pd.Timestamp.now()

            if len(df_calc) > 0 and now_idx <= df_calc.index[-1]:
                now_idx = df_calc.index[-1] + pd.Timedelta(minutes=5)

            snapshot_bar = pd.DataFrame([{
                "Open": last_close,
                "High": max(last_close, float(realtime_price)),
                "Low": min(last_close, float(realtime_price)),
                "Close": float(realtime_price),
                "Volume": 0.0
            }], index=[now_idx])
            snapshot_bar.index.name = df_calc.index.name
            df_calc = pd.concat([df_calc, snapshot_bar])

    return df_calc


def compute_and_protect_1h_sr(df_1h: pd.DataFrame, active_price: float, poc: Optional[float] = None) -> Tuple[float, float, float]:
    """
    计算近 20 根 1H K 线支撑与阻力，并强制执行边界保护 invariant:
    1H撑 < active_price < 1H压
    破位: min(POC, active_price - 1.5 * ATR_1H)
    突破: active_price + 1.5 * ATR_1H
    """
    active_price = float(active_price)
    if df_1h is None or df_1h.empty or len(df_1h) < 2:
        eff_atr = max(round(active_price * 0.02, 2), 0.01)
        s = round(active_price - 1.5 * eff_atr, 2)
        r = round(active_price + 1.5 * eff_atr, 2)
        if s >= active_price:
            s = round(active_price * 0.98, 2)
        if r <= active_price:
            r = round(active_price * 1.02, 2)
        return s, r, eff_atr

    sub20 = df_1h.tail(20)
    low_20h = float(sub20["Low"].min())
    high_20h = float(sub20["High"].max())

    prev_close = sub20["Close"].shift(1)
    tr = pd.concat([
        sub20["High"] - sub20["Low"],
        (sub20["High"] - prev_close).abs(),
        (sub20["Low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    atr_1h = float(tr.ewm(alpha=1/14, adjust=False).mean().iloc[-1])
    eff_atr = max(atr_1h, active_price * 0.01, 0.01)

    s1 = low_20h
    r1 = high_20h

    # 破位: low_20h >= active_price
    if s1 >= active_price:
        if poc is not None and not (isinstance(poc, float) and math.isnan(poc)) and poc < active_price:
            s1 = min(poc, active_price - 1.5 * eff_atr)
        else:
            s1 = active_price - 1.5 * eff_atr

    # 突破: high_20h <= active_price
    if r1 <= active_price:
        r1 = active_price + 1.5 * eff_atr

    s1 = round(float(s1), 2)
    r1 = round(float(r1), 2)
    eff_atr = round(float(eff_atr), 2)

    # 严格不变式终极防线 (1H撑 < active_price < 1H压)
    if s1 >= active_price:
        s1 = round(active_price - max(eff_atr, 0.01), 2)
        if s1 >= active_price:
            s1 = round(active_price - 0.01, 2)
    if r1 <= active_price:
        r1 = round(active_price + max(eff_atr, 0.01), 2)
        if r1 <= active_price:
            r1 = round(active_price + 0.01, 2)

    return s1, r1, eff_atr


def fetch_sentinel_market_data(tickers: List[str], use_cache: bool = True, cache_ttl: float = 60.0) -> Dict[str, Any]:
    """
    单次批量并发抓取 51 只标的 1H 与 1D 数据，BTC-USD 原生直取，0 Finnhub 429 风险。
    支持内存缓存 (TTL 默认 60s)。
    """
    global _SENTINEL_MARKET_CACHE
    import yfinance as yf

    now = time.time()
    # Check cache if valid
    if (use_cache and _SENTINEL_MARKET_CACHE["data"] is not None and 
            (now - _SENTINEL_MARKET_CACHE["timestamp"] < cache_ttl) and
            set(tickers).issubset(set(_SENTINEL_MARKET_CACHE["tickers"]))):
        return _SENTINEL_MARKET_CACHE["data"]

    tickers_clean = [t.strip().upper() for t in tickers if t and t.strip()]
    if not tickers_clean:
        return {"dl_1h": pd.DataFrame(), "dl_1d": pd.DataFrame(), "tickers": []}

    ticker_str = " ".join(tickers_clean)

    # Batch download 1H and 1D data via yfinance (multi-threaded)
    dl_1h = yf.download(
        tickers=ticker_str,
        period="30d",
        interval="1h",
        group_by="ticker",
        threads=True,
        progress=False
    )
    dl_1d = yf.download(
        tickers=ticker_str,
        period="60d",
        interval="1d",
        group_by="ticker",
        threads=True,
        progress=False
    )

    # 扩展时段实时价：盘前/盘后/夜盘复用 integrated_market_radar 的 Yahoo prepost 逻辑
    ext_map = {}
    try:
        _et_now = get_current_et_datetime()
        _hm = _et_now.hour * 60 + _et_now.minute
        _is_ext = (_hm < 4 * 60) or (4 * 60 <= _hm < 9 * 60 + 30) or (16 * 60 <= _hm < 20 * 60) or (_hm >= 20 * 60)
        if _is_ext:
            from integrated_market_radar import fetch_intraday_5m_and_ext_data
            ext_map = fetch_intraday_5m_and_ext_data(tickers_clean) or {}
    except Exception as _ext_err:
        print(f"[!] [Discord Sentinel] 扩展时段价格补抓异常: {_ext_err}")
        ext_map = {}

    result = {
        "dl_1h": dl_1h,
        "dl_1d": dl_1d,
        "ext_map": ext_map,
        "tickers": tickers_clean,
        "timestamp": now
    }

    _SENTINEL_MARKET_CACHE = {
        "timestamp": now,
        "data": result,
        "tickers": tickers_clean
    }
    return result


# ==============================================================================
# Tier 2: Quantitative Engine & State Machine (Implemented in M2)
# ==============================================================================

def _sentinel_is_extended_session() -> bool:
    try:
        now = get_current_et_datetime()
        hm = now.hour * 60 + now.minute
        return (hm < 4 * 60) or (4 * 60 <= hm < 9 * 60 + 30) or (16 * 60 <= hm < 20 * 60) or (hm >= 20 * 60)
    except Exception:
        return False


def _sentinel_sanitize_sr(active_price: float, support: float, resistance: float, atr: float = 0.0):
    """硬约束: stop/support < active < resistance；旧箱体破位时用现价±ATR重算。"""
    try:
        active = float(active_price)
    except Exception:
        return 0.0, 0.0
    if not math.isfinite(active) or active <= 0:
        return 0.0, 0.0
    try:
        s = float(support)
        r = float(resistance)
    except Exception:
        s = r = 0.0
    try:
        a = float(atr)
        if not math.isfinite(a) or a <= 0:
            a = max(active * 0.018, 0.01)
    except Exception:
        a = max(active * 0.018, 0.01)
    a = max(a, 0.01)
    if not math.isfinite(s) or s <= 0 or s >= active:
        s = active - 1.5 * a
    if not math.isfinite(r) or r <= 0 or r <= active:
        r = active + 1.5 * a
    if s >= active:
        s = active - max(a, 0.01)
    if r <= active:
        r = active + max(a, 0.01)
    return round(float(s), 2), round(float(r), 2)


def _sentinel_effective_poc(active_price: float, raw_poc: float, df_1d=None, df_1h=None) -> float:
    """POC 无效或等于现价时，回退 MA20 / VWAP20；仍无效返回 0，绝不把 poc 设为 price。"""
    try:
        active = float(active_price)
        poc = float(raw_poc)
    except Exception:
        return 0.0
    if not math.isfinite(active) or active <= 0:
        return 0.0
    if math.isfinite(poc) and poc > 0 and abs(poc - active) > max(active * 0.0005, 0.01):
        return round(poc, 2)
    candidates = []
    try:
        if df_1d is not None and not df_1d.empty and "Close" in df_1d.columns:
            closes_d = pd.to_numeric(df_1d["Close"], errors="coerce").dropna().tail(20)
            if len(closes_d) >= 10:
                candidates.append(float(closes_d.mean()))
    except Exception:
        pass
    try:
        if df_1h is not None and not df_1h.empty and all(c in df_1h.columns for c in ("High", "Low", "Close", "Volume")):
            sub = df_1h.tail(140).copy()
            tp = (pd.to_numeric(sub["High"], errors="coerce") + pd.to_numeric(sub["Low"], errors="coerce") + pd.to_numeric(sub["Close"], errors="coerce")) / 3.0
            vol = pd.to_numeric(sub["Volume"], errors="coerce").fillna(0.0)
            if float(vol.sum()) > 0:
                candidates.append(float((tp * vol).sum() / vol.sum()))
    except Exception:
        pass
    for cand in candidates:
        if math.isfinite(cand) and cand > 0 and abs(cand - active) > max(active * 0.0005, 0.01):
            return round(cand, 2)
    return 0.0


def compute_series_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """
    计算 Wilder 平滑 RSI (14 周期)。
    """
    if series is None or len(series) < period:
        return pd.Series(index=series.index if series is not None else None, dtype=float)
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    # When avg_loss is 0.0 (all positive bars), replace by 1e-10 so rsi evaluates to 100.0 instead of NaN
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    # If both avg_gain and avg_loss are 0 (completely flat series), RSI is neutrally 50.0
    rsi.loc[(avg_gain == 0) & (avg_loss == 0)] = 50.0
    return rsi


def compute_volume_profile_poc(df_1h: pd.DataFrame) -> float:
    """
    Volume Profile POC:
    - 窗口: 最近 140 根 1H K线 (~20 个交易日)
    - 箱体: 25 个等宽价格区间 (min(Low) ~ max(High))
    - Typical Price: (High + Low + Close) / 3，归入对应箱体累加 Volume
    - 取累积成交量最大箱体的中心值作为 POC
    - 边界保护: 零成交量回退均匀时间分布 (time-at-price)；价格无波动/扁平回退最新价
    """
    if df_1h is None or df_1h.empty:
        return 0.0

    df = df_1h.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    sub = df.tail(140)
    if sub.empty:
        return 0.0

    high_arr = pd.to_numeric(sub["High"], errors="coerce").values
    low_arr = pd.to_numeric(sub["Low"], errors="coerce").values
    close_arr = pd.to_numeric(sub["Close"], errors="coerce").values
    vol_arr = pd.to_numeric(sub["Volume"], errors="coerce").fillna(0.0).values

    valid_mask = (~np.isnan(high_arr)) & (~np.isnan(low_arr)) & (~np.isnan(close_arr))
    if not np.any(valid_mask):
        return 0.0

    high_arr = high_arr[valid_mask]
    low_arr = low_arr[valid_mask]
    close_arr = close_arr[valid_mask]
    vol_arr = vol_arr[valid_mask]

    min_p = float(np.min(low_arr))
    max_p = float(np.max(high_arr))
    current_close = float(close_arr[-1])

    # 扁平区间防除以零
    if max_p <= min_p:
        return round(current_close, 2)

    num_bins = 25
    bw = (max_p - min_p) / float(num_bins)
    if bw <= 0:
        return round(current_close, 2)

    # Typical Price
    tp_arr = (high_arr + low_arr + close_arr) / 3.0

    # 零成交量回退 (均匀分布)
    if np.sum(vol_arr) <= 0.0:
        vol_arr = np.ones_like(tp_arr)

    bin_volumes = np.zeros(num_bins, dtype=float)
    for p_val, v_val in zip(tp_arr, vol_arr):
        idx = int((p_val - min_p) / bw)
        idx = min(num_bins - 1, max(0, idx))
        bin_volumes[idx] += v_val

    max_v = np.max(bin_volumes)
    winning_indices = np.where(bin_volumes == max_v)[0]
    if len(winning_indices) == 1:
        best_idx = winning_indices[0]
    else:
        # 平局时取中点距离当前价最近的箱体
        midpoints = min_p + (winning_indices + 0.5) * bw
        diffs = np.abs(midpoints - current_close)
        best_idx = winning_indices[np.argmin(diffs)]

    poc = min_p + (best_idx + 0.5) * bw
    return round(float(poc), 2)


def evaluate_rsi_state(
    rsi_4h: float,
    rsi_1d: float,
    price: float,
    poc: float,
    is_cooling: bool = False,
    price_gt_vwap: bool = False,
    prev_is_right_turn: bool = False,
    prev_20_high: float = 0.0,
    crossed_up_poc: bool = False,
    intraday_gain: float = 0.0
) -> str:
    """
    6 级真话状态机 (彻底废除笼统误导的 [安全持股]):
    1. 🛑【双周期触顶·分批止盈】: rsi_4h >= 68.0 and rsi_1d >= 65.0
    2. 🔥【双周期见底·重点低吸】:
       (rsi_4h <= 32.0 and rsi_1d <= 40.0) or (poc_close and rsi_4h <= 35.0)
       - 若处于 3日暴跌冷却期:
         * price_gt_vwap or prev_is_right_turn -> 🔥【双周期见底·✅右侧企稳】
         * 否则 -> 🔥【双周期见底·⚠️暴跌冷却中·等企稳】
       - 若非冷却:
         * price >= poc -> 🔥【双周期见底·黄金低吸区】
         * price < poc -> 🔥【双周期见底·超跌博反弹】
    3. 🚀【突破成功·右侧走强】:
       (prev_20_high > 0 and price > prev_20_high) or (crossed_up_poc and 50.0 <= rsi_4h <= 68.0 and intraday_gain > 0.012)
    4. 🎯【回踩主力成本·盯紧企稳】:
       poc > 0 and (poc <= price <= poc * 1.018)
    5. 📈【站稳主力上方·多头顺风】:
       poc > 0 and price > poc * 1.018
    6. ⚠️【跌破主力成本·水下弱势】:
       poc > 0 and price < poc
    """
    try:
        rsi_4h = float(rsi_4h)
        rsi_1d = float(rsi_1d)
        price = float(price)
        poc = float(poc) if poc is not None else 0.0
    except (TypeError, ValueError):
        return "📈【站稳主力上方·多头顺风】" if price >= poc else "⚠️【跌破主力成本·水下弱势】"

    if math.isnan(rsi_4h) or math.isnan(rsi_1d):
        return "⚪【成本待补·仅技术观察】"

    # 1. 🛑【双周期触顶·分批止盈】 (高优预警)
    if rsi_4h >= 68.0 and rsi_1d >= 65.0:
        return "🛑【双周期触顶·分批止盈】"

    # 2. 🔥【双周期见底·重点低吸】 (最高优重点)
    poc_close = False
    if poc > 0 and price > 0:
        poc_close = (abs(price - poc) / poc) <= 0.015

    is_bottom = (rsi_4h <= 32.0 and rsi_1d <= 40.0) or (poc_close and rsi_4h <= 35.0)
    if is_bottom:
        if poc <= 0:
            return "🔥【双周期超卖见底·右侧企稳低吸】"
        if is_cooling:
            if price_gt_vwap or prev_is_right_turn:
                return "🔥【双周期见底·✅右侧企稳】"
            else:
                return "🔥【双周期见底·⚠️暴跌冷却中·等企稳】"
        else:
            if price >= poc:
                return "🔥【双周期见底·黄金低吸区】"
            else:
                return "🔥【双周期见底·超跌博反弹】"

    # 3. 🚀【突破成功·右侧走强】 (最高优重点)
    is_breakout = (prev_20_high > 0 and price > prev_20_high) or (
        crossed_up_poc and 50.0 <= rsi_4h <= 68.0 and intraday_gain > 0.012
    )
    if is_breakout:
        return "🚀【突破成功·右侧走强】"

    if not math.isfinite(poc) or poc <= 0:
        return "⚪【成本待补·仅技术观察】"

    # 4. 🎯【回踩主力成本·盯紧企稳】 (收紧门槛: 0%~0.8% 且 4H_RSI <= 48)
    if poc > 0 and (poc < price <= (poc * 1.008)) and rsi_4h <= 48.0:
        return "🎯【回踩主力成本·盯紧企稳】"

    # 5. 📈【站稳主力上方·多头顺风】 (真正的多头安全持仓)
    # 现价与成本完全相等时不得标为“上方顺风”
    if poc > 0 and abs(price - poc) <= max(abs(poc) * 0.0005, 0.01):
        return "⚪【成本区观察·等待方向】"
    if poc > 0 and price >= poc:
        return "📈【站稳主力上方·多头顺风】"

    # 6. ⚠️【跌破主力成本·水下弱势】 (筹码峰下方受压)
    if poc > 0 and price < poc:
        return "⚠️【跌破主力成本·水下弱势】"

    return "📈【站稳主力上方·多头顺风】"


def compute_factor_y(components_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    宏观防御因子 Y:
    - 由 SCHD, KO, GLD 三大防御支柱均值合成
    - 缺数容错: 若 1 或 2 只缺失，取可用标的均值；若全缺，回退中性基准 50.0
    - 合成价格、POC、1H撑压及状态判定
    - 严格满足 1H撑 < 现价 < 1H压 边界保护
    """
    res: Dict[str, Any] = {
        "price": 0.0,
        "rsi_4h": 50.0,
        "rsi_1d": 50.0,
        "poc": 0.0,
        "support": 0.0,
        "resistance": 0.0,
        "status": "📈【站稳主力上方·多头顺风】",
        "display_name": "Y"
    }
    if not components_data or not isinstance(components_data, dict):
        return res

    targets = ("SCHD", "KO", "GLD")
    metrics = ["rsi_4h", "rsi_1d", "price", "poc", "support", "resistance"]

    for m in metrics:
        vals = []
        for sym in targets:
            if sym in components_data and isinstance(components_data[sym], dict):
                v = components_data[sym].get(m)
                if v is not None and not (isinstance(v, float) and math.isnan(v)):
                    try:
                        vals.append(float(v))
                    except (ValueError, TypeError):
                        pass
        if vals:
            res[m] = round(float(np.mean(vals)), 2)

    # 边界保护: support < price < resistance
    p = res["price"]
    s = res["support"]
    r = res["resistance"]
    if p > 0:
        if s >= p:
            s = round(p * 0.985, 2)
        if r <= p:
            r = round(p * 1.015, 2)
        res["support"] = s
        res["resistance"] = r

    # 状态判定；空成分/无价格时保留中性默认，避免空数据污染
    if float(res.get("price", 0.0) or 0.0) > 0:
        res["status"] = evaluate_rsi_state(
            rsi_4h=res.get("rsi_4h", 50.0),
            rsi_1d=res.get("rsi_1d", 50.0),
            price=res.get("price", 0.0),
            poc=res.get("poc", 0.0)
        )

    return res


def evaluate_cross_asset_resonance(market_analysis: Dict[str, Any]) -> Dict[str, Any]:
    """
    跨资产共振与高低切判定:
    1. 3X 镜像多空共振:
       - 半导体对: SOXL (见底/超卖) + SOXS (触顶/超买) -> ⚡【SOXL×SOXS 底部共振】
       - 半导体对: SOXL (触顶/超买) + SOXS (见底/超卖) -> 🛑【SOXL×SOXS 顶部共振】
       - 纳指对: TQQQ (见底/超卖) + SQQQ (触顶/超买) -> ⚡【TQQQ×SQQQ 底部共振】
       - 纳指对: TQQQ (触顶/超买) + SQQQ (见底/超卖) -> 🛑【TQQQ×SQQQ 顶部共振】
    2. 宏观防御因子 Y x 芯片 (SOXX) 背离 (左侧抄底警报):
       - Factor Y 4H_RSI - SOXX 4H_RSI >= 25.0 且 SOXX 4H_RSI <= 32.0
       - -> 🎯【因子Y×芯片·左侧背离】
    3. 1D+4H 双周期极值标的归集:
       - 收集所有处于 [🔥 双周期见底] 或 [🛑 双周期触顶] 的标的
    """
    tickers = market_analysis.get("tickers", {})
    factor_y = market_analysis.get("factor_y")
    if factor_y is None or not isinstance(factor_y, dict):
        factor_y = compute_factor_y(tickers)
        market_analysis["factor_y"] = factor_y

    resonance_alerts: List[str] = []
    divergence_alerts: List[str] = []
    dual_extremes: List[str] = []

    # Helper to check bottom/oversold
    def is_oversold_or_bottom(t_data: dict) -> bool:
        st = t_data.get("status", "")
        r4 = float(t_data.get("rsi_4h", 50.0))
        return ("见底" in st) or ("超卖" in st) or (r4 <= 35.0)

    # Helper to check top/overbought
    def is_overbought_or_top(t_data: dict) -> bool:
        st = t_data.get("status", "")
        r4 = float(t_data.get("rsi_4h", 50.0))
        return ("触顶" in st) or (r4 >= 65.0)

    # 1. 3X 镜像: SOXL x SOXS
    soxl = tickers.get("SOXL")
    soxs = tickers.get("SOXS")
    if soxl and soxs:
        if is_oversold_or_bottom(soxl) and is_overbought_or_top(soxs):
            poc_val = soxl.get("poc")
            poc_text = f"(技术性成交密集区:${poc_val:.2f})" if poc_val else ""
            resonance_alerts.append(f"🔥 【SOXL×SOXS 底部共振】SOXL超卖{poc_text} + SOXS触顶！")
        elif is_overbought_or_top(soxl) and is_oversold_or_bottom(soxs):
            resonance_alerts.append("🛑 【SOXL×SOXS 顶部共振】SOXL触顶超买 + SOXS见底超卖，防范半导体高位回撤！")

    # 1. 3X 镜像: TQQQ x SQQQ
    tqqq = tickers.get("TQQQ")
    sqqq = tickers.get("SQQQ")
    if tqqq and sqqq:
        if is_oversold_or_bottom(tqqq) and is_overbought_or_top(sqqq):
            poc_val = tqqq.get("poc")
            poc_text = f"(技术性成交密集区:${poc_val:.2f})" if poc_val else ""
            resonance_alerts.append(f"🔥 【TQQQ×SQQQ 底部共振】TQQQ超卖{poc_text} + SQQQ触顶！")
        elif is_overbought_or_top(tqqq) and is_oversold_or_bottom(sqqq):
            resonance_alerts.append("🛑 【TQQQ×SQQQ 顶部共振】TQQQ触顶超买 + SQQQ见底超卖，防范纳指高位回撤！")

    # 2. 宏观因子 Y x 芯片 (SOXX) 背离
    soxx = tickers.get("SOXX")
    if soxx:
        soxx_rsi = float(soxx.get("rsi_4h", 50.0))
        fy_rsi = float(factor_y.get("rsi_4h", 50.0))
        if (fy_rsi - soxx_rsi >= 25.0) and (soxx_rsi <= 32.0):
            divergence_alerts.append(
                f"🟡 【因子Y×芯片·左侧背离】因子Y高位拥挤，芯片超卖见底，留意高低切反抽！\n"
                f"📊 芯片 4H_RSI:{soxx_rsi:.1f} vs 因子Y 4H_RSI:{fy_rsi:.1f}"
            )

    # 3. 1D+4H 双周期极值标的归集
    for sym, t_data in tickers.items():
        st = t_data.get("status", "")
        disp = t_data.get("display_name", "BTC" if sym == "BTC-USD" else sym)
        if "见底" in st:
            dual_extremes.append(f"{disp}(见底)")
        elif "触顶" in st:
            dual_extremes.append(f"{disp}(触顶)")

    market_analysis["resonance_alerts"] = resonance_alerts
    market_analysis["divergence_alerts"] = divergence_alerts
    market_analysis["dual_extremes"] = dual_extremes

    return market_analysis


# ==============================================================================
# Tier 3: Discord Embed Formatting, Dispatcher & Linkage (Implemented in M3)
# ==============================================================================

def fmt_price(val: Any, is_btc: bool = False) -> str:
    """价格 >= $100 保留 1 位小数，< $100 保留 2 位小数；BTC 无小数"""
    try:
        v = float(val)
    except (ValueError, TypeError):
        return "$0.00"
    if is_btc:
        return f"${int(round(v)):,}"
    if abs(v) >= 100.0:
        return f"${v:.1f}"
    else:
        return f"${v:.2f}"


def resolve_3x_pair_conflicts(tickers: Dict[str, Any]) -> None:
    """
    修复 3X 正反杠杆 ETF (SOXL/SOXS, TQQQ/SQQQ) 穿帮 Bug:
    严格反向 ETF 绝不允许两只同时显示 📈上方顺风。
    若同时处于各自 POC 上方，依据 4H_RSI 对比，将弱势/反向损耗方标记为回避/对冲观察。
    """
    pairs = [("SOXL", "SOXS"), ("TQQQ", "SQQQ")]
    for bull, bear in pairs:
        b_data = tickers.get(bull)
        s_data = tickers.get(bear)
        if not b_data or not s_data:
            continue
        b_st = str(b_data.get("status", "") or "")
        s_st = str(s_data.get("status", "") or "")
        
        b_is_bullish = ("顺风" in b_st or "多头" in b_st or "突破" in b_st)
        s_is_bullish = ("顺风" in s_st or "多头" in s_st or "突破" in s_st)
        
        if b_is_bullish and s_is_bullish:
            b_rsi = float(b_data.get("rsi_4h", 50.0) or 50.0)
            s_rsi = float(s_data.get("rsi_4h", 50.0) or 50.0)
            if b_rsi >= s_rsi:
                s_data["status"] = "⚠️【反向损耗回避·震荡偏弱】"
                s_data["is_decay_warning"] = True
            else:
                b_data["status"] = "⚠️【反向损耗回避·震荡偏弱】"
                b_data["is_decay_warning"] = True


def is_focus_ticker(t_data: Dict[str, Any]) -> bool:
    """判定是否为重点异动标的 (触发见底、突破、回踩成本、触顶)"""
    st = str(t_data.get("status", "") or "")
    if "反向损耗" in st:
        return False
    return any(k in st for k in ("见底", "突破成功", "放量突破", "回踩主力成本", "触顶", "超卖"))


def format_focus_ticker_block(ticker: str, t_data: Dict[str, Any]) -> str:
    """重点股严格压缩为 2 行干货格式 (彻底删除人话解读与操作参考长句)"""
    sym = t_data.get("display_name")
    if not sym:
        sym = "BTC" if ticker in ("BTC", "BTC-USD") else ticker

    is_btc = (ticker in ("BTC", "BTC-USD") or sym == "BTC")
    price = float(t_data.get("price", 0.0) or 0.0)
    poc = float(t_data.get("poc", 0.0) or 0.0)
    sup = float(t_data.get("support", 0.0) or 0.0)
    res = float(t_data.get("resistance", 0.0) or 0.0)
    st = str(t_data.get("status", "") or "").strip()
    is_cooling = bool(t_data.get("is_cooling", False))

    price_str = fmt_price(price, is_btc)
    poc_str = fmt_price(poc, is_btc)
    sup_str = fmt_price(sup, is_btc)
    res_str = fmt_price(res, is_btc)

    if "见底" in st or "超卖" in st:
        if poc <= 0:
            line1 = f"🔥 **{sym}** {price_str} ｜ **【双周期超卖见底 · 右侧企稳低吸】**"
            line2 = f"└ 支撑位:{sup_str} ｜ 压力:{res_str}"
        elif is_cooling:
            line1 = f"🔥 **{sym}** {price_str} ｜ **【双周期见底 · ⚠️暴跌冷却中】**"
            line2 = f"└ 主力底:{poc_str} ｜ 止损:{sup_str} ➔ 观望等企稳"
        elif price >= poc:
            line1 = f"🔥 **{sym}** {price_str} ｜ **【双周期见底 · 踩稳主力底低吸】**"
            line2 = f"└ 主力底:{poc_str} ｜ 止损:{sup_str} ➔ 目标:{res_str}"
        else:
            line1 = f"🔥 **{sym}** {price_str} ｜ **【双周期见底 · 水下超跌博反弹】**"
            line2 = f"└ 套牢压:{poc_str} ｜ 止损:{sup_str} ➔ 目标:{res_str}"
    elif "突破" in st:
        line1 = f"🚀 **{sym}** {price_str} ｜ **【放量突破 · 右侧顺风跟进】**"
        line2 = f"└ 突破位:{poc_str} ｜ 防守:{sup_str} ➔ 目标:{res_str}"
    elif "回踩主力成本" in st:
        line1 = f"🎯 **{sym}** {price_str} ｜ **【回踩主力成本 · 盯紧企稳】**"
        line2 = f"└ 主力底:{poc_str} ｜ 跌破{sup_str}止损 ➔ 反弹看{res_str}"
    elif "触顶" in st:
        line1 = f"🛑 **{sym}** {price_str} ｜ **【双周期触顶 · 逢高分批止盈】**"
        line2 = f"└ 强压位:{res_str} ｜ 跌破{sup_str}离场 (勿追高)"
    else:
        line1 = f"⚡ **{sym}** {price_str} ｜ **【{st}】**"
        line2 = f"└ 主力底:{poc_str} ｜ 撑:{sup_str} ➔ 压:{res_str}"

    return f"{line1}\n{line2}"


def format_regular_ticker_block(ticker: str, t_data: Dict[str, Any]) -> str:
    """普通股严格控制单行字符数 (手机端绝不折行)"""
    sym = t_data.get("display_name")
    if not sym:
        sym = "BTC" if ticker in ("BTC", "BTC-USD") else ticker

    is_btc = (ticker in ("BTC", "BTC-USD") or sym == "BTC")
    price = float(t_data.get("price", 0.0) or 0.0)
    poc = float(t_data.get("poc", 0.0) or 0.0)
    sup = float(t_data.get("support", 0.0) or 0.0)
    res = float(t_data.get("resistance", 0.0) or 0.0)
    st = str(t_data.get("status", "") or "").strip()

    price_str = fmt_price(price, is_btc)
    poc_str = fmt_price(poc, is_btc)
    sup_str = fmt_price(sup, is_btc)
    res_str = fmt_price(res, is_btc)

    is_decay = t_data.get("is_decay_warning", False) or "反向损耗" in st
    if is_decay:
        return f"⚠️ **{sym}** {price_str} ｜ 成本{poc_str} 反向损耗回避 ｜ 撑{sup_str} / 压{res_str}"
    # 状态标签直接复用 evaluate_rsi_state 的结果，禁止仅凭 price>=poc 判顺风
    if poc <= 0:
        return f"⚪ **{sym}** {price_str} ｜ 成本待补 ｜ 撑{sup_str} / 压{res_str}"
    if any(k in st for k in ("下方", "破位", "弱势", "水下", "超买", "触顶")):
        return f"⚠️ **{sym}** {price_str} ｜ 成本{poc_str} {st} ｜ 撑{sup_str} / 压{res_str}"
    if "回踩主力成本" in st:
        return f"🎯 **{sym}** {price_str} ｜ 成本{poc_str} 回踩主力成本 ｜ 撑{sup_str} / 压{res_str}"
    if price > poc * 1.008 and ("顺风" in st or "多头" in st or "突破" in st):
        return f"📈 **{sym}** {price_str} ｜ 成本{poc_str} 上方顺风 ｜ 撑{sup_str} / 压{res_str}"
    return f"⚪ **{sym}** {price_str} ｜ 成本{poc_str} 成本区观察 ｜ 撑{sup_str} / 压{res_str}"


def format_tier_embed_description(symbols: List[str], tickers: Dict[str, Any]) -> str:
    """梯队 Embed 卡片排版: 手机端极简瘦身，无异动时隐藏废话区块"""
    focus_blocks = []
    regular_blocks = []

    for sym in symbols:
        t_data = tickers.get(sym, {}) if sym != "Y" else tickers.get("Y", compute_factor_y(tickers))
        if is_focus_ticker(t_data):
            focus_blocks.append(format_focus_ticker_block(sym, t_data))
        else:
            regular_blocks.append(format_regular_ticker_block(sym, t_data))

    sections = []
    if focus_blocks:
        sections.append("🌟 **【重点异动】**")
        sections.append("\n".join(focus_blocks))
        if regular_blocks:
            sections.append("-------------------------")
            sections.append("📋 **【常规走势】**")
            sections.append("\n".join(regular_blocks))
    else:
        # 隐藏“暂无极值异动”废话，直接展示股票列表
        sections.append("📋 **【标的走势】**")
        sections.append("\n".join(regular_blocks))

    return "\n".join(sections)


def format_ticker_block(ticker: str, t_data: Dict[str, Any]) -> str:
    """兼容旧单标的格式化入口"""
    if is_focus_ticker(t_data):
        return format_focus_ticker_block(ticker, t_data) + "\n-------------------------\n"
    else:
        return format_regular_ticker_block(ticker, t_data) + "\n"


def _resolve_vix_regime_for_sentinel(weather_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """零阻塞获取全局 VIX/VXN 恐慌中枢快照（优先 weather_info，次读本地缓存，绝不阻塞推送）。"""
    if isinstance(weather_info, dict):
        vr = weather_info.get("vix_regime")
        if isinstance(vr, dict) and vr.get("vix_spot") is not None:
            return vr
    try:
        import vix_regime_engine
        vr_cache = vix_regime_engine.get_vix_regime_snapshot(allow_network=False)
        if isinstance(vr_cache, dict) and vr_cache.get("vix_spot") is not None:
            return vr_cache
    except Exception:
        pass
    try:
        cache_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_cache", "latest_ai_predictions.json")
        if os.path.exists(cache_file):
            with open(cache_file, "r", encoding="utf-8") as f:
                doc = json.load(f)
            vr_json = doc.get("vix_regime") if isinstance(doc, dict) else None
            if isinstance(vr_json, dict) and vr_json.get("vix_spot") is not None:
                return vr_json
    except Exception:
        pass
    return {}


def format_vix_hub_summary_line(vix_regime: Optional[Dict[str, Any]]) -> str:
    """将 VIX/VXN 恐慌中枢格式化为 1 行紧凑体温摘要，嵌入总台 Embed 顶部（绝不使用灰块代码）。"""
    if not isinstance(vix_regime, dict) or vix_regime.get("vix_spot") is None:
        return ""
    try:
        vix_val = float(vix_regime.get("vix_spot"))
        if not math.isfinite(vix_val):
            return ""
    except Exception:
        return ""

    parts = [f"VIX {vix_val:.1f}"]

    try:
        raw_vxn = vix_regime.get("vxn_spot")
        if raw_vxn is not None and math.isfinite(float(raw_vxn)):
            vxn_val = float(raw_vxn)
            raw_sp = vix_regime.get("vxn_vix_spread")
            sp_val = float(raw_sp) if (raw_sp is not None and math.isfinite(float(raw_sp))) else (vxn_val - vix_val)
            parts.append(f"VXN {vxn_val:.1f} ({sp_val:+.1f})")
    except Exception:
        pass

    try:
        raw_ratio = vix_regime.get("vix_term_ratio")
        if raw_ratio is not None and math.isfinite(float(raw_ratio)):
            ratio_val = float(raw_ratio)
            if ratio_val >= 1.00:
                state_tag = "倒挂"
            elif ratio_val >= 0.95:
                state_tag = "警戒"
            else:
                state_tag = "升水"
            parts.append(f"期限比 {ratio_val:.2f} ({state_tag})")
    except Exception:
        pass

    try:
        raw_vvix = vix_regime.get("vvix_spot")
        if raw_vvix is not None and math.isfinite(float(raw_vvix)):
            parts.append(f"VVIX {float(raw_vvix):.1f}")
    except Exception:
        pass

    try:
        raw_tnx = vix_regime.get("tnx_yield")
        if raw_tnx is not None and math.isfinite(float(raw_tnx)):
            parts.append(f"10Y {float(raw_tnx):.2f}%")
    except Exception:
        pass

    if bool(vix_regime.get("vix_bottom_signal", False)):
        parts.append("🟢 恐慌出清抄底窗")

    return "🌡️ **恐慌中枢**：" + " | ".join(parts)


CORE_BATTLE_TICKERS: Tuple[str, ...] = (
    "SOXL", "SOXS", "SOXX", "QQQ", "NVDA", "TQQQ", "SQQQ"
)
ANOMALY_MIN_TARGET_SPACE_PCT: float = 1.5
ANOMALY_MIN_RR_RATIO: float = 1.0
ANOMALY_MAX_TOP_N: int = 5


def _short_status_parts(status: str, is_decay: bool = False, is_cooling: bool = False) -> Tuple[str, str]:
    """将详细状态压缩为 (图标, 短标签)，避免对多码点 Emoji 做字符串切片"""
    st = str(status or "").strip()
    if is_decay or "反向损耗" in st:
        return "⚠️", "反向损耗"
    if "见底" in st or "超卖" in st:
        return "🔥", ("双周期见底·冷却" if is_cooling else "双周期见底")
    if "触顶" in st:
        return "🛑", "双周期触顶"
    if "突破" in st:
        return "🚀", "放量突破"
    if "回踩主力成本" in st or "回踩" in st:
        return "🎯", "回踩成本"
    if "下方" in st or "破位" in st or "弱势" in st or "水下" in st:
        return "⚠️", "下方偏弱"
    if "顺风" in st or "多头" in st or "安全持股" in st:
        return "📈", "上方顺风"
    if "成本待补" in st:
        return "⚪", "成本待补"
    return "⚪", "成本观察"


def _short_status_tag(status: str, is_decay: bool = False, is_cooling: bool = False) -> str:
    """将详细状态压缩为手机单行短标签"""
    icon, label = _short_status_parts(status, is_decay=is_decay, is_cooling=is_cooling)
    return f"{icon}{label}"


def _format_core_battle_line(sym: str, td: Dict[str, Any]) -> str:
    """核心作战池单行：现价 | 状态 | 主力成本/日内强弱（不显示远期宽幅撑压）"""
    disp = td.get("display_name") or ("BTC" if sym in ("BTC", "BTC-USD") else sym)
    is_btc = (sym in ("BTC", "BTC-USD") or disp == "BTC")
    price = float(td.get("price", 0.0) or 0.0)
    poc = float(td.get("poc", 0.0) or 0.0)
    rsi_4h = float(td.get("rsi_4h", 50.0) or 50.0)
    st = str(td.get("status", "") or "")
    is_decay = bool(td.get("is_decay_warning", False) or "反向损耗" in st)
    is_cooling = bool(td.get("is_cooling", False))

    p_str = fmt_price(price, is_btc)
    tag = _short_status_tag(st, is_decay=is_decay, is_cooling=is_cooling)
    poc_part = f"成本 {fmt_price(poc, is_btc)}" if poc > 0 else "成本待补"

    # 日内强弱：优先真实日内涨跌幅 / VWAP位置，无日内字段时回退成本偏离 + 4H RSI
    pct_val = td.get("pct_change")
    vwap_diff = td.get("vwap_diff_pct")
    strength_parts = []
    if pct_val is not None:
        try:
            pv = float(pct_val)
            if math.isfinite(pv):
                strength_parts.append(f"日内 {pv:+.1f}%")
        except (ValueError, TypeError):
            pass
    if vwap_diff is not None:
        try:
            vd = float(vwap_diff)
            if math.isfinite(vd):
                strength_parts.append("VWAP上" if vd >= 0 else "VWAP下")
        except (ValueError, TypeError):
            pass
    elif td.get("price_gt_vwap") is not None and not strength_parts:
        strength_parts.append("VWAP上" if bool(td.get("price_gt_vwap")) else "VWAP下")

    if not strength_parts:
        if poc > 0 and price > 0:
            dev_pct = (price - poc) / poc * 100.0
            strength_parts.append(f"偏离 {dev_pct:+.1f}%")
        strength_parts.append(f"4H RSI {rsi_4h:.0f}")
    elif len(strength_parts) == 1:
        strength_parts.append(f"4H RSI {rsi_4h:.0f}")

    strength_str = " · ".join(strength_parts)
    return f"• **{disp}** {p_str} ｜ {tag} ｜ {poc_part} · {strength_str}"


def screen_compact_focus_anomalies(
    tickers: Dict[str, Any],
    core_symbols: Tuple[str, ...] = CORE_BATTLE_TICKERS,
    min_target_space_pct: float = ANOMALY_MIN_TARGET_SPACE_PCT,
    min_rr: float = ANOMALY_MIN_RR_RATIO,
    top_n: int = ANOMALY_MAX_TOP_N,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    合并第二~五梯队（及非核心标的）重点异动并做质量过滤：
    - 剔除核心作战池标的（避免重复）和合成因子 Y
    - 过滤距目标空间 < 1.5% 或潜在盈亏比 < 1.0 的失衡标的
    - 按信号强度降序返回 (top_anomalies, regular_folded_count, filtered_anomaly_count)
    """
    core_set = set(core_symbols)
    # 合并二~五梯队及不在核心池中的其余巡检标的
    ordered_syms: List[str] = []
    seen = set()
    for tier_key in ("TIER_2_CORE", "TIER_3_CHIPS", "TIER_4_TECH", "TIER_5_DEFENSE", "TIER_1_3X"):
        for s in SENTINEL_UNIVERSE_TIERS.get(tier_key, []):
            if s not in seen and s not in core_set and s != "Y":
                seen.add(s)
                ordered_syms.append(s)
    for s in tickers.keys():
        if s not in seen and s not in core_set and s != "Y":
            seen.add(s)
            ordered_syms.append(s)

    passed: List[Dict[str, Any]] = []
    regular_count = 0
    filtered_out_count = 0

    for sym in ordered_syms:
        td = tickers.get(sym)
        if not isinstance(td, dict):
            continue
        price = float(td.get("price", 0.0) or 0.0)
        if not math.isfinite(price) or price <= 0:
            continue

        if not is_focus_ticker(td):
            regular_count += 1
            continue

        st = str(td.get("status", "") or "").strip()
        sup = float(td.get("support", 0.0) or 0.0)
        res = float(td.get("resistance", 0.0) or 0.0)
        poc = float(td.get("poc", 0.0) or 0.0)
        rsi_4h = float(td.get("rsi_4h", 50.0) or 50.0)
        is_cooling = bool(td.get("is_cooling", False))
        is_top_warn = ("触顶" in st)

        if is_top_warn:
            target_space_pct = ((price - sup) / price * 100.0) if (sup > 0 and price > sup) else 0.0
            risk_pct = ((res - price) / price * 100.0) if (res > price) else 0.0
        else:
            target_space_pct = ((res - price) / price * 100.0) if (res > price) else 0.0
            risk_pct = ((price - sup) / price * 100.0) if (sup > 0 and price > sup) else 0.0

        rr_ratio = (target_space_pct / risk_pct) if (risk_pct > 1e-6) else 0.0

        # 过滤规则：距目标空间 < 1.5% 或潜在盈亏比失衡 (< 1.0)
        if target_space_pct < min_target_space_pct or risk_pct <= 0.0 or rr_ratio < min_rr:
            filtered_out_count += 1
            continue

        # 综合信号强度评分
        if "见底" in st or "超卖" in st:
            if is_cooling:
                base_score = 60.0
            elif poc > 0 and price >= poc:
                base_score = 100.0
            else:
                base_score = 86.0
            rsi_bonus = max(0.0, 35.0 - rsi_4h) * 0.5
        elif "突破" in st:
            base_score = 92.0
            rsi_bonus = max(0.0, min(rsi_4h - 50.0, 18.0)) * 0.25
        elif is_top_warn:
            base_score = 80.0
            rsi_bonus = max(0.0, rsi_4h - 65.0) * 0.5
        elif "回踩主力成本" in st:
            base_score = 72.0
            rsi_bonus = max(0.0, 48.0 - rsi_4h) * 0.3
        else:
            base_score = 65.0
            rsi_bonus = 0.0

        strength_score = base_score + min(rr_ratio, 4.0) * 5.0 + min(target_space_pct, 15.0) * 0.6 + rsi_bonus

        passed.append({
            "sym": sym,
            "data": td,
            "is_top_warn": is_top_warn,
            "target_space_pct": target_space_pct,
            "risk_pct": risk_pct,
            "rr_ratio": rr_ratio,
            "score": strength_score,
        })

    passed.sort(key=lambda x: (-x["score"], -x["rr_ratio"], x["sym"]))
    if len(passed) > top_n:
        filtered_out_count += len(passed) - top_n
        passed = passed[:top_n]

    return passed, regular_count, filtered_out_count


def _format_compact_anomaly_line(rank: int, item: Dict[str, Any]) -> str:
    """单行极简异动输出"""
    sym = item["sym"]
    td = item["data"]
    disp = td.get("display_name") or ("BTC" if sym in ("BTC", "BTC-USD") else sym)
    is_btc = (sym in ("BTC", "BTC-USD") or disp == "BTC")
    price = float(td.get("price", 0.0) or 0.0)
    poc = float(td.get("poc", 0.0) or 0.0)
    st = str(td.get("status", "") or "")
    is_cooling = bool(td.get("is_cooling", False))

    p_str = fmt_price(price, is_btc)
    icon, label = _short_status_parts(st, is_cooling=is_cooling)
    poc_part = f"成本 {fmt_price(poc, is_btc)}" if poc > 0 else "成本待补"
    sp = item["target_space_pct"]
    rr = item["rr_ratio"]
    if item["is_top_warn"]:
        metric_str = f"回撤 -{sp:.1f}% · 盈亏比 {rr:.1f}"
    else:
        metric_str = f"空间 +{sp:.1f}% · 盈亏比 {rr:.1f}"

    return f"{rank}. {icon} **{disp}** {p_str} ｜ {label} ｜ {poc_part} · {metric_str}"


def build_message_1_embed(market_analysis: Dict[str, Any]) -> dict:
    """
    小豆泥·板块巡检 极简单卡作战台 (严格控制在 20~25 行以内，手机一屏看完):
    1. 顶栏气象：时段 + VIX/VXN/期限比 + 芯片(SOXX) vs 防御(Y) 资金风向 + 一句话核心结论
    2. 核心作战池：固定 SOXL/SOXS/SOXX/QQQ/NVDA (+ TQQQ/SQQQ)，现价 | 状态 | 主力成本/日内强弱（去远期撑压）
    3. 全场重点异动 Top 5：合并二~五梯队异动，过滤空间<1.5%或盈亏比<1.0，单行输出 + 末尾折叠统计
    """
    tickers = market_analysis.get("tickers", {})
    factor_y = market_analysis.get("factor_y")
    if not factor_y or not isinstance(factor_y, dict):
        factor_y = compute_factor_y(tickers)

    # 1. 顶栏气象
    et_now = get_current_et_datetime()
    et_str = et_now.strftime("%H:%M ET")
    hm = et_now.hour * 60 + et_now.minute
    if 4 * 60 <= hm < 9 * 60 + 30:
        session_title = f"🌅 盘前预热 ({et_str})"
    elif 9 * 60 + 30 <= hm < 12 * 60:
        session_title = f"⚔️ 早盘冲锋 ({et_str})"
    elif 12 * 60 <= hm < 15 * 60:
        session_title = f"🍲 盘中巡检 ({et_str})"
    elif 15 * 60 <= hm < 16 * 60:
        session_title = f"⚡ 尾盘决战 ({et_str})"
    elif 16 * 60 <= hm < 20 * 60:
        session_title = f"🏁 收盘复盘 ({et_str})"
    else:
        session_title = f"🌌 夜盘巡检 ({et_str})"

    soxx_rsi = float(tickers.get("SOXX", {}).get("rsi_4h", 50.0) or 50.0)
    fy_rsi = float(factor_y.get("rsi_4h", 50.0) or 50.0)
    diff = round(fy_rsi - soxx_rsi, 1)

    res_alerts = market_analysis.get("resonance_alerts", []) or []
    soxl_rsi = float(tickers.get("SOXL", {}).get("rsi_4h", 50.0) or 50.0)
    soxs_rsi = float(tickers.get("SOXS", {}).get("rsi_4h", 50.0) or 50.0)
    if res_alerts:
        core_verdict = str(res_alerts[0]).splitlines()[0].strip()
    elif diff >= 25.0 and soxx_rsi <= 32.0:
        core_verdict = "高低切警报触发：防御极度拥挤、芯片触及冰点，盯紧反抽机会。"
    elif soxx_rsi - fy_rsi >= 15.0:
        core_verdict = "资金全力进攻芯片成长，多头顺风为主，严禁盲目摸顶。"
    elif soxl_rsi >= soxs_rsi:
        core_verdict = "SOXL 相对占优、SOXS 面临损耗，芯片与防御均衡，按关键位操作。"
    else:
        core_verdict = "SOXS 相对占优、做多 SOXL 提防探底，未出企稳信号前严控仓位。"

    lines: List[str] = []
    lines.append(f"📡 **时段气象**：{session_title}")
    vix_line = format_vix_hub_summary_line(market_analysis.get("vix_regime"))
    if vix_line:
        lines.append(vix_line)
    lines.append(f"🧭 **资金风向**：芯片(SOXX) 4H_RSI **{soxx_rsi:.1f}** vs 防御(Y) **{fy_rsi:.1f}** ｜ 利差 **{diff:+.1f}**")
    lines.append(f"💬 **核心结论**：{core_verdict}")
    lines.append("-------------------------")

    # 2. 核心作战池
    lines.append("🎯 **【核心作战池】**（现价 ｜ 状态 ｜ 主力成本/日内强弱）")
    core_drawn = 0
    for sym in CORE_BATTLE_TICKERS:
        td = tickers.get(sym)
        if isinstance(td, dict) and float(td.get("price", 0.0) or 0.0) > 0:
            lines.append(_format_core_battle_line(sym, td))
            core_drawn += 1
    if core_drawn == 0:
        lines.append("• 核心作战池行情暂缺，等待下一轮刷新")
    lines.append("-------------------------")

    # 3. 全场重点异动 Top 5（合并二~五梯队，去常规走势，过滤空间<1.5%及盈亏比失衡）
    top_anomalies, regular_folded, filtered_anomalies = screen_compact_focus_anomalies(tickers)
    lines.append("🔥 **【全场重点异动 · Top 5】**（已过滤空间<1.5%及盈亏比失衡）")
    if top_anomalies:
        for idx, item in enumerate(top_anomalies, 1):
            lines.append(_format_compact_anomaly_line(idx, item))
    else:
        lines.append("• 当前无满足空间≥1.5%且盈亏比达标的重点异动")

    if filtered_anomalies > 0:
        lines.append(f"📦 *其余 {regular_folded} 只常规走势已折叠（另过滤 {filtered_anomalies} 只非优异动）*")
    else:
        lines.append(f"📦 *其余 {regular_folded} 只常规走势已折叠*")

    description = "\n".join(lines)
    embed = {
        "title": "📡 【美股极简作战台】小豆泥·板块巡检",
        "color": 15158332,  # Red #E74C3C
        "description": description,
        "footer": {
            "text": "小豆泥·板块巡检 · 单卡极简版 · 手机一屏速览"
        }
    }
    return embed


def build_discord_payloads(market_analysis: Dict[str, Any]) -> Tuple[Optional[dict], dict, dict]:
    """
    构建极简合并单卡 Discord 推送（彻底取消重复 3X 决战台、点名榜与常规走势刷屏）:
    - 保持 3 元组返回契约 (payload_1, payload_2a, payload_2b) 兼容所有上游与测试调用方
    - payload_1: 唯一的「小豆泥·板块巡检」单张卡片 (20~25 行，< 2,000 字符)
    - payload_2a / payload_2b: 空 embeds 占位字典（dispatch_discord_messages 自动跳过，不发多余消息）
    """
    tickers = market_analysis.get("tickers", {})
    factor_y = market_analysis.get("factor_y")
    if not factor_y or not isinstance(factor_y, dict):
        factor_y = compute_factor_y(tickers)

    # 仲裁 3X 杠杆 ETF 冲突
    resolve_3x_pair_conflicts(tickers)

    embed_compact = build_message_1_embed(market_analysis)
    payload_1 = {
        "username": "小豆泥·板块巡检",
        "embeds": [embed_compact]
    }
    payload_2a = {
        "username": "小豆泥·板块巡检",
        "embeds": []
    }
    payload_2b = {
        "username": "小豆泥·板块巡检",
        "embeds": []
    }

    return payload_1, payload_2a, payload_2b

def _post_with_retry(webhook_url: str, payload: dict, max_retries: int = 2) -> bool:
    """
    发送 Discord Webhook 请求，内置 HTTP 429 速率限制退避与重试机制。
    """
    import requests
    if not webhook_url:
        print("[!] ⚠️ Discord Webhook URL not provided.")
        return False

    headers = {"Content-Type": "application/json"}
    for attempt in range(max_retries):
        try:
            resp = requests.post(webhook_url, json=payload, headers=headers, timeout=10)
            if resp.status_code == 429:
                retry_after = 2.0
                try:
                    retry_after = float(resp.json().get("retry_after", 2.0))
                except Exception:
                    pass
                print(f"[!] ⚠️ Discord 429 Rate Limited. Sleeping {retry_after:.2f}s before retry...")
                time.sleep(retry_after)
                continue
            elif resp.status_code in (200, 204):
                return True
            else:
                print(f"[!] ⚠️ Discord webhook HTTP {resp.status_code}: {resp.text}")
                return False
        except requests.exceptions.RequestException as e:
            print(f"[!] ⚠️ Discord request exception (attempt {attempt + 1}/{max_retries}): {e}")
            if attempt < max_retries - 1:
                time.sleep(0.5)
            else:
                return False
        except Exception as e:
            print(f"[!] ⚠️ Unexpected exception during Discord post: {e}")
            return False
    return False


def dispatch_discord_messages(
    webhook_url: str,
    payload_1: Optional[dict] = None,
    payload_2a: Optional[Union[dict, List[dict]]] = None,
    payload_2b: Optional[Union[dict, List[dict]]] = None
) -> bool:
    """
    分发 Discord 消息:
    - 消息 1: 量化哨兵共振强警报 (若存在) -> 休眠 1.0s 防 429
    - 消息 2 Part A: 板块巡检 (梯队 1~3, 5 embeds) -> 休眠 1.0s 防 429
    - 消息 2 Part B: 板块巡检 (梯队 4~5, 4 embeds)
    """
    _guard_val = str(os.environ.get("RADAR_DISABLE_EXTERNAL_ALERTS", "")).strip().lower()
    if _guard_val in ("1", "true", "yes", "on") or ("--no-alerts" in sys.argv):
        print("  [*] [Dry-Run Guard] 已屏蔽 Discord Sentinel 定时战报推送")
        return False

    if not webhook_url:
        print("[!] ⚠️ DISCORD_WEBHOOK_URL is empty, skipping dispatch.")
        return False

    def _normalize_payload(raw_payload: Optional[Union[dict, List[dict]]], default_name: str) -> Optional[dict]:
        if not raw_payload:
            return None
        if isinstance(raw_payload, list):
            p_dict = {"username": default_name, "embeds": raw_payload}
        elif isinstance(raw_payload, dict):
            p_dict = dict(raw_payload)
            p_dict.setdefault("username", default_name)
        else:
            return None
        return p_dict if p_dict.get("embeds") else None

    queue = [
        p for p in (
            _normalize_payload(payload_1, "小豆泥·板块巡检"),
            _normalize_payload(payload_2a, "小豆泥·板块巡检"),
            _normalize_payload(payload_2b, "小豆泥·板块巡检"),
        )
        if p is not None
    ]

    success = True
    for idx, p_dict in enumerate(queue):
        sent = _post_with_retry(webhook_url, p_dict)
        success = success and sent
        if idx < len(queue) - 1:
            time.sleep(1.0)

    return success


def run_sentinel_scan(
    dry_run: bool = False,
    push_discord: bool = True,
    market_data: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    完整哨兵巡检与推送流程:
    1. 抓取 / 获取 51 只标的 1H 与 1D 行情数据
    2. 计算 4H K线、POC密集区、1H撑压边界保护、4H/1D RSI 与状态机
    3. 合成神秘因子 Y 与跨资产镜像共振 / 背离判定
    4. 构建 Discord 原生 Markdown 富文本卡片 (Payload 1, Payload 2A, Payload 2B)
    5. 若 push_discord 且非 dry_run，分发至 Discord Webhook 频道
    6. 返回 market_analysis 汇总字典
    """
    webhook_url = get_sentinel_webhook_url()

    if market_data is None:
        try:
            market_data = fetch_sentinel_market_data(ALL_SENTINEL_TICKERS)
        except Exception as e:
            print(f"[!] ⚠️ Error fetching market data: {e}")
            market_data = {}

    dl_1h = market_data.get("dl_1h") if isinstance(market_data, dict) else None
    dl_1d = market_data.get("dl_1d") if isinstance(market_data, dict) else None

    tickers_res: Dict[str, Any] = {}
    for sym in ALL_SENTINEL_TICKERS:
        df_1h = pd.DataFrame()
        df_1d = pd.DataFrame()

        if dl_1h is not None and not dl_1h.empty:
            try:
                if isinstance(dl_1h.columns, pd.MultiIndex):
                    if sym in dl_1h.columns.levels[0]:
                        df_1h = dl_1h[sym].dropna(how="all")
                elif "Close" in dl_1h.columns:
                    df_1h = dl_1h.dropna(how="all")
            except Exception:
                df_1h = pd.DataFrame()

        if dl_1d is not None and not dl_1d.empty:
            try:
                if isinstance(dl_1d.columns, pd.MultiIndex):
                    if sym in dl_1d.columns.levels[0]:
                        df_1d = dl_1d[sym].dropna(how="all")
                elif "Close" in dl_1d.columns:
                    df_1d = dl_1d.dropna(how="all")
            except Exception:
                df_1d = pd.DataFrame()

        if df_1h.empty or len(df_1h) < 2 or "Close" not in df_1h.columns:
            continue
        try:
            _close_valid = df_1h["Close"].dropna()
            active_price = float(_close_valid.iloc[-1]) if not _close_valid.empty else float("nan")
        except Exception:
            continue
        if not math.isfinite(active_price) or active_price <= 0:
            continue
        price_source = "1h"
        # 盘前/盘后/夜盘优先使用扩展时段真实成交价
        try:
            _ext = (market_data.get("ext_map") or {}).get(sym, {}) if isinstance(market_data, dict) else {}
            _ep = float(_ext.get("ext_price", 0) or 0) if isinstance(_ext, dict) else 0.0
            if _sentinel_is_extended_session() and math.isfinite(_ep) and _ep > 0:
                active_price = _ep
                price_source = "extended"
        except Exception:
            pass
        df_4h = aggregate_1h_to_4h_df(df_1h, ticker=sym)
        poc = _sentinel_effective_poc(active_price, compute_volume_profile_poc(df_1h), df_1d, df_1h)
        _sup0, _res0, atr = compute_and_protect_1h_sr(df_1h, active_price, poc)
        sup, res = _sentinel_sanitize_sr(active_price, _sup0, _res0, atr)

        if not df_4h.empty and len(df_4h) >= 14:
            rsi_4h_s = compute_series_rsi(df_4h["Close"], 14)
            rsi_4h = float(rsi_4h_s.dropna().iloc[-1]) if not rsi_4h_s.dropna().empty else 50.0
        else:
            rsi_4h = 50.0

        if not df_1d.empty and len(df_1d) >= 14:
            rsi_1d_s = compute_series_rsi(df_1d["Close"], 14)
            rsi_1d = float(rsi_1d_s.dropna().iloc[-1]) if not rsi_1d_s.dropna().empty else 50.0
        else:
            rsi_1d = 50.0

        # 提取 20H 前高与放量穿越状态
        prev_20_high = float(df_1h["High"].iloc[:-1].tail(20).max()) if len(df_1h) > 1 else active_price
        recent_lows = df_1h["Low"].iloc[-3:-1] if len(df_1h) >= 3 else (df_1h["Low"].iloc[:-1] if len(df_1h) > 1 else df_1h["Low"])
        crossed_up_poc = bool((recent_lows < poc).any() and (active_price >= poc)) if not recent_lows.empty else False

        intraday_gain = 0.0
        is_cooling = False
        if not df_1d.empty and len(df_1d) >= 2:
            p_close = float(df_1d["Close"].iloc[-2])
            intraday_gain = (active_price - p_close) / p_close if p_close > 0 else 0.0
        if not df_1d.empty and len(df_1d) >= 4:
            c_3d = float(df_1d["Close"].iloc[-4])
            drop_3d = (active_price - c_3d) / c_3d if c_3d > 0 else 0.0
            is_cooling = bool(drop_3d <= -0.15)

        price_gt_vwap = True
        vwap_diff_pct = None
        if not df_1h.empty:
            try:
                last_dt = df_1h.index[-1]
                day_bars = df_1h[df_1h.index.date == last_dt.date()]
                vol_sum = day_bars["Volume"].sum()
                if vol_sum > 0:
                    vwap = (day_bars["Close"] * day_bars["Volume"]).sum() / vol_sum
                    price_gt_vwap = bool(active_price >= vwap)
                    if vwap > 0:
                        vwap_diff_pct = round((active_price - vwap) / vwap * 100.0, 2)
            except Exception:
                price_gt_vwap = True

        status = evaluate_rsi_state(
            rsi_4h=rsi_4h,
            rsi_1d=rsi_1d,
            price=active_price,
            poc=poc,
            is_cooling=is_cooling,
            price_gt_vwap=price_gt_vwap,
            prev_is_right_turn=False,
            prev_20_high=prev_20_high,
            crossed_up_poc=crossed_up_poc,
            intraday_gain=intraday_gain
        )
        disp = "BTC" if sym in ("BTC", "BTC-USD") else sym

        tickers_res[sym] = {
            "price": active_price,
            "rsi_4h": rsi_4h,
            "rsi_1d": rsi_1d,
            "poc": poc,
            "support": sup,
            "resistance": res,
            "status": status,
            "display_name": disp,
            "price_source": price_source,
            "is_cooling": is_cooling,
            "pct_change": round(intraday_gain * 100.0, 2),
            "price_gt_vwap": price_gt_vwap,
            "vwap_diff_pct": vwap_diff_pct,
            "is_focus": is_focus_ticker({"status": status})
        }

    factor_y = compute_factor_y(tickers_res)

    market_analysis = {
        "timestamp": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
        "session": "REGULAR",
        "tickers": tickers_res,
        "factor_y": factor_y,
        "vix_regime": _resolve_vix_regime_for_sentinel(None),
        "resonance_alerts": [],
        "divergence_alerts": [],
        "dual_extremes": []
    }
    market_analysis = evaluate_cross_asset_resonance(market_analysis)

    payload_1, payload_2a, payload_2b = build_discord_payloads(market_analysis)

    if dry_run:
        print("\n" + "=" * 60)
        print(" [DRY RUN] Discord Sentinel Payloads Generated")
        print("=" * 60)
        p1_chars = sum(len(e.get("description", "")) for e in payload_1.get("embeds", [])) if payload_1 else 0
        p2a_chars = sum(len(e.get("description", "")) for e in payload_2a.get("embeds", []))
        p2b_chars = sum(len(e.get("description", "")) for e in payload_2b.get("embeds", []))
        print(f"  -> Payload 1 (Strong Alert): {'Present' if payload_1 else 'None'} ({p1_chars} chars)")
        print(f"  -> Payload 2A (Tiers 1-3):   {len(payload_2a.get('embeds', []))} embeds ({p2a_chars} chars)")
        print(f"  -> Payload 2B (Tiers 4-5):   {len(payload_2b.get('embeds', []))} embeds ({p2b_chars} chars)")
        print("=" * 60 + "\n")
    elif push_discord:
        if webhook_url:
            print(f"[Discord Sentinel] Dispatching payloads to webhook...")
            dispatch_discord_messages(webhook_url, payload_1, payload_2a, payload_2b)
            print(f"✅ [Discord Sentinel] Webhook dispatch completed successfully.")
        else:
            print("[!] ⚠️ DISCORD_WEBHOOK_URL is not configured. Skipped dispatch.")

    return market_analysis


# -----------------------------------------------------------------------------
# 每日 6 个推送窗口。失败不锁；窗口结束后 12 小时内未推送则补发一次。
# -----------------------------------------------------------------------------
_SENTINEL_SEND_LOCK = threading.Lock()
SENTINEL_CATCHUP_MINUTES = 12 * 60

SENTINEL_SCHEDULE_SLOTS = [
    {
        "id": "pre_market",
        "name": "🌅 【美股开盘前·3秒抄作业战报】",
        "start_time": "09:20",
        "end_time": "09:30",
        "desc": "开盘前 10 分钟：排查隔夜结构与 3X 多空关键防守位，3秒锁定今日低吸与突破标的"
    },
    {
        "id": "morning_settle",
        "name": "⚔️ 【美股早盘·半小时洗盘分流】",
        "start_time": "10:15",
        "end_time": "10:45",
        "desc": "开盘半小时后：早盘多空拔河分流分晓，确认真实放量突破与回踩企稳标的"
    },
    {
        "id": "midday",
        "name": "🍲 【美股午盘·欧股收盘中场总巡】",
        "start_time": "12:30",
        "end_time": "13:30",
        "desc": "午盘中场决战：欧股收盘资金切换，排查芯片 vs 防御高低切与 3X 底部共振"
    },
    {
        "id": "afternoon",
        "name": "⚡ 【美股尾盘前·关键变盘窗口巡检】",
        "start_time": "14:45",
        "end_time": "15:30",
        "desc": "尾盘前最后一小时：机构主力展开收线布局，锁定高胜率尾盘作战点位"
    },
    {
        "id": "post_close",
        "name": "🏁 【美股收盘·全天多空收线大决战】",
        "start_time": "16:05",
        "end_time": "16:45",
        "desc": "收盘后决战复盘：锁定全天日线与 4H 收盘形态，核算最新主力 POC 与极值榜"
    },
    {
        "id": "overnight",
        "name": "🌌 【美股夜盘·隔夜流动性与跨资产巡检】",
        "start_time": "20:30",
        "end_time": "21:30",
        "desc": "夜盘开启后：监控加密货币、大宗黄金与美股夜盘跨时区流动性异动"
    }
]


def get_current_et_datetime() -> datetime:
    """获取当前准确的美东时间 (America/New_York)"""
    try:
        import zoneinfo
        ny_tz = zoneinfo.ZoneInfo("America/New_York")
    except Exception:
        from datetime import timezone, timedelta
        ny_tz = timezone(timedelta(hours=-5))
    return datetime.now(ny_tz)


def _hm_to_minutes(hm: str) -> int:
    hour, minute = hm.split(":")
    return int(hour) * 60 + int(minute)


def _sentinel_state_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), ".discord_sentinel_state.json")


def _load_sentinel_state() -> dict:
    path = _sentinel_state_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _slot_is_tradable(slot_dt: datetime) -> bool:
    """周五 20:00 后、周六、周日 20:00 前不发夜盘以外的休市窗口。"""
    weekday = slot_dt.weekday()
    hm = slot_dt.strftime("%H:%M")
    if weekday == 5 or (weekday == 6 and hm < "20:00"):
        return False
    if weekday == 4 and hm >= "20:00":
        return False
    return True


def _slot_already_pushed(state: dict, date_str: str, slot_id: str) -> bool:
    pushed = (state.get("last_pushed_slots") or {}).get(date_str, [])
    return slot_id in pushed


def check_sentinel_schedule_window(now_dt: Optional[datetime] = None, force: bool = False):
    """
    返回 (should_push, slot_id, slot_name, slot_date)。
    当前落在窗口内且当日未成功推送过，则推送。
    窗口已结束但 12 小时内仍未成功推送，按从早到晚补发最近漏掉的一档。
    只有 Discord 确认成功才允许记锁。
    """
    if force:
        return True, "manual_force", "⚡ 【手动即时量化巡检】", None

    now_et = now_dt or get_current_et_datetime()
    weekday = now_et.weekday()
    hm = now_et.strftime("%H:%M")
    if weekday == 5 or (weekday == 6 and hm < "20:00"):
        return False, None, None, None

    now_min = now_et.hour * 60 + now_et.minute
    state = _load_sentinel_state()
    today = now_et.strftime("%Y-%m-%d")

    for slot in SENTINEL_SCHEDULE_SLOTS:
        if not (slot["start_time"] <= hm < slot["end_time"]):
            continue
        slot_dt = now_et.replace(
            hour=_hm_to_minutes(slot["start_time"]) // 60,
            minute=_hm_to_minutes(slot["start_time"]) % 60,
            second=0, microsecond=0,
        )
        if not _slot_is_tradable(slot_dt):
            return False, None, None, None
        if _slot_already_pushed(state, today, slot["id"]):
            return False, slot["id"], slot["name"], today
        return True, slot["id"], slot["name"], today

    pending = []
    for day_offset in (0, 1):
        day = now_et - timedelta(days=day_offset)
        date_str = day.strftime("%Y-%m-%d")
        for slot in SENTINEL_SCHEDULE_SLOTS:
            end_min = _hm_to_minutes(slot["end_time"])
            start_min = _hm_to_minutes(slot["start_time"])
            if day_offset == 0:
                if end_min > now_min:
                    continue
                age = now_min - end_min
            else:
                age = now_min + 1440 - end_min
            if age < 0 or age > SENTINEL_CATCHUP_MINUTES:
                continue
            slot_dt = day.replace(hour=start_min // 60, minute=start_min % 60, second=0, microsecond=0)
            if not _slot_is_tradable(slot_dt):
                continue
            if _slot_already_pushed(state, date_str, slot["id"]):
                continue
            pending.append((age, date_str, slot))

    if not pending:
        return False, None, None, None
    pending.sort(key=lambda item: -item[0])
    _age, date_str, slot = pending[0]
    return True, slot["id"], slot["name"] + "（补发）", date_str


def mark_sentinel_slot_pushed(slot_id: str, slot_name: str, now_dt: Optional[datetime] = None, date_str: Optional[str] = None):
    """只在 Discord 返回成功之后调用。date_str 用窗口所属的美东日期，避免跨日补发记错天。"""
    now_et = now_dt or get_current_et_datetime()
    if not date_str:
        date_str = now_et.strftime("%Y-%m-%d")
    time_str = now_et.strftime("%Y-%m-%d %H:%M:%S")

    state_file = _sentinel_state_path()
    state = _load_sentinel_state()
    state.setdefault("last_pushed_slots", {})
    state["last_pushed_slots"].setdefault(date_str, [])
    if slot_id not in state["last_pushed_slots"][date_str]:
        state["last_pushed_slots"][date_str].append(slot_id)
    state.setdefault("history", [])
    state["history"].append({
        "slot_id": slot_id,
        "slot_name": slot_name,
        "et_time": time_str,
        "slot_date": date_str,
    })
    state["history"] = state["history"][-100:]
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[!] Failed to write sentinel state: {e}")


def _sentinel_valid_price(item):
    """只接受快照里真实存在且 >0 的有限价格；扩展时段优先 ext_price/active_price。"""
    if not isinstance(item, dict):
        return None
    keys = ("ext_price", "active_price", "last") if _sentinel_is_extended_session() else ("active_price", "ext_price", "last")
    for key in keys:
        try:
            v = float(item.get(key))
            if math.isfinite(v) and v > 0:
                return v
        except Exception:
            continue
    return None


def _sentinel_snapshot_item(items_map, sym):
    aliases = [sym]
    if sym == "BTC-USD":
        aliases.insert(0, "BTC")
    elif sym == "BTC":
        aliases.insert(0, "BTC-USD")
    for key in aliases:
        item = items_map.get(key)
        if _sentinel_valid_price(item) is not None:
            return item, key
    return None, None


def run_sentinel_cycle_safe(macro_data=None, stocks_sorted=None, weather_info=None, now_str=None, scheduled_only: bool = False, force: bool = False):
    """
    每日 6 个美东窗口各成功推送一次。
    Discord 失败或进程当时没在跑，都不记锁；结束后 12 小时内补发，从最早漏掉的一档开始。
    同一时刻只允许一个线程发送，避免 15 秒一轮把 webhook 打到 429 后被误锁。
    """
    if not _SENTINEL_SEND_LOCK.acquire(blocking=False):
        return
    try:
        slot_id = "manual"
        slot_name = "⚡ 【即时量化哨兵巡检】"
        slot_date = None

        if scheduled_only and not force:
            should_push, s_id, s_name, slot_date = check_sentinel_schedule_window()
            if not should_push:
                return
            slot_id = s_id
            slot_name = s_name

        webhook_url = get_sentinel_webhook_url()
        if not webhook_url:
            print("[Discord Sentinel] DISCORD_WEBHOOK_URL not configured, 本轮不锁，下轮重试。")
            return
        _shared_key = f"{shared_alert_state.et_day()}:{slot_id}" if shared_alert_state else ""
        if _shared_key and shared_alert_state.is_sent(_shared_key):
            print(f"[Discord Sentinel] 跨设备去重：{slot_id} 已由另一设备发送，本轮跳过")
            return

        print(f"[*] 🚀 [Discord Sentinel] 触发推送: {slot_name}...")
        ok = False
        if macro_data is not None and stocks_sorted is not None:
            items_map: Dict[str, Any] = {}
            if isinstance(macro_data, dict):
                for k, v in macro_data.items():
                    if isinstance(v, dict):
                        items_map[k] = v
            if isinstance(stocks_sorted, (list, tuple)):
                for s in stocks_sorted:
                    if isinstance(s, dict) and "ticker" in s:
                        items_map[s["ticker"]] = s

            tickers_res: Dict[str, Any] = {}
            missing_syms = []
            for sym in ALL_SENTINEL_TICKERS:
                item, matched_key = _sentinel_snapshot_item(items_map, sym)
                active_p = _sentinel_valid_price(item)
                if active_p is None:
                    missing_syms.append(sym)
                    continue
                _raw_poc = item.get("fib_poc") or item.get("poc") or item.get("ma20") or item.get("vwap_20d") or 0.0
                poc = _sentinel_effective_poc(active_p, _raw_poc)
                # 快照若无 POC/MA20，必须补抓 1H 数据，不能用 0 输出“成本待补”
                if poc <= 0:
                    missing_syms.append(sym)
                    continue
                _atr = float(item.get("atr") or 0.0)
                _s0 = float(item.get("support") or item.get("fib_low") or active_p - max(_atr, active_p * 0.018))
                _r0 = float(item.get("resistance") or item.get("fib_high") or active_p + max(_atr, active_p * 0.018))
                s, r = _sentinel_sanitize_sr(active_p, _s0, _r0, _atr)
                r4 = float(item.get("rsi_4h") or item.get("rsi") or 50.0)
                r1d = float(item.get("rsi") or 50.0)
                st = item.get("status") or evaluate_rsi_state(r4, r1d, active_p, poc)
                disp = "BTC" if sym in ("BTC", "BTC-USD") else sym
                _pct_raw = item.get("pct_change") if item.get("pct_change") is not None else item.get("pct_chg")
                _vwap_diff_raw = item.get("vwap_diff_pct")
                if _vwap_diff_raw is None:
                    try:
                        _vw_val = float(item.get("vwap") or item.get("vwap_rth") or 0.0)
                        if _vw_val > 0:
                            _vwap_diff_raw = round((active_p - _vw_val) / _vw_val * 100.0, 2)
                    except Exception:
                        _vwap_diff_raw = None
                tickers_res[sym] = {
                    "price": active_p,
                    "rsi_4h": r4,
                    "rsi_1d": r1d,
                    "poc": poc,
                    "support": s,
                    "resistance": r,
                    "status": st,
                    "display_name": disp,
                    "price_source": "snapshot",
                    "pct_change": _pct_raw,
                    "vwap_diff_pct": _vwap_diff_raw,
                    "is_cooling": bool(item.get("is_cooling", False) or item.get("is_cooling_halt", False)),
                }

            # 仅对快照中真正缺失的代码补抓真实 1H/1D 数据，复用 run_sentinel_scan 指标计算
            if missing_syms:
                try:
                    fetched = fetch_sentinel_market_data(missing_syms)
                    fetched_analysis = run_sentinel_scan(dry_run=True, push_discord=False, market_data=fetched)
                    for sym in missing_syms:
                        if sym in fetched_analysis.get("tickers", {}):
                            tickers_res[sym] = fetched_analysis["tickers"][sym]
                except Exception as e:
                    print(f"[!] [Discord Sentinel] 缺失代码补抓失败: {e}")

            factor_y = compute_factor_y(tickers_res)
            analysis = {
                "timestamp": now_str or pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
                "session": "REGULAR",
                "slot_title": slot_name,
                "tickers": tickers_res,
                "factor_y": factor_y,
                "vix_regime": _resolve_vix_regime_for_sentinel(weather_info),
                "resonance_alerts": [],
                "divergence_alerts": [],
                "dual_extremes": []
            }
            analysis = evaluate_cross_asset_resonance(analysis)
            payload_1, payload_2a, payload_2b = build_discord_payloads(analysis)
            ok = bool(dispatch_discord_messages(webhook_url, payload_1, payload_2a, payload_2b))
        else:
            run_sentinel_scan(dry_run=False, push_discord=True)
            ok = True

        if not ok:
            print(f"[!] ⚠️ [Discord Sentinel] {slot_name} 推送失败，不写锁，下一轮重试。")
            return
        if scheduled_only and slot_id and slot_id not in ("manual", "manual_force"):
            mark_sentinel_slot_pushed(slot_id, slot_name, date_str=slot_date)
            print(f"[+] ✅ [Discord Sentinel] {slot_name} 成功推送完毕并记录状态锁。")
        if _shared_key and shared_alert_state:
            shared_alert_state.mark(_shared_key, "ANDROID" if ("--android" in sys.argv or os.environ.get("TERMUX_VERSION")) else "PC")
    except Exception as e:
        print(f"[!] ⚠️ Discord Sentinel cycle isolated exception: {e}")
    finally:
        _SENTINEL_SEND_LOCK.release()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="US Market Radar - Discord Sentinel Engine")
    parser.add_argument("--once", action="store_true", help="Execute single-pass scan and dispatch to Discord Webhook immediately")
    parser.add_argument("--schedule", action="store_true", help="Run in continuous schedule mode aligned with US market hours (4 times a day)")
    parser.add_argument("--interval", type=int, default=30, help="Poll interval in seconds when in schedule daemon mode (default: 30s)")
    parser.add_argument("--dry-run", action="store_true", help="Build embeds and print character counts without dispatching")
    parser.add_argument("--force", action="store_true", help="Force dispatch ignoring daily 4-times schedule window")
    args = parser.parse_args()

    if args.dry_run:
        run_sentinel_scan(dry_run=True, push_discord=False)
    elif args.schedule:
        print("🚀 [Discord Sentinel] 启动每日 4 次美东定时巡检守护引擎...")
        print("   1. 🌅 开盘前十分钟: 09:20 ~ 09:30 ET")
        print("   2. ⚔️ 开盘后 / 盘中: 10:30 ~ 11:30 ET")
        print("   3. 🏁 尾盘后复盘:   16:05 ~ 16:30 ET")
        print("   4. 🌌 美股夜盘巡检: 20:30 ~ 21:30 ET")
        while True:
            try:
                run_sentinel_cycle_safe(scheduled_only=True, force=args.force)
                time.sleep(args.interval)
            except KeyboardInterrupt:
                print("\n[Discord Sentinel] Schedule loop interrupted by user. Exiting.")
                break
            except Exception as e:
                print(f"[!] ⚠️ Error in sentinel schedule cycle: {e}")
                time.sleep(10)
    else:
        # Default to single pass scan (--once)
        run_sentinel_scan(dry_run=False, push_discord=True)


if __name__ == "__main__":
    main()
